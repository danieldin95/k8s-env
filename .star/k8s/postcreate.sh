#!/usr/bin/env bash
# k8s-env bootstrap 入口：两成员共用同一脚本，按 hostname 分 master / worker。
#
# 调用方式：project.postCreate = "bash .star/k8s/postcreate.sh"
# 平台（cloud-init）在克隆后的仓库目录以模板登录用户（ubuntu，sudo NOPASSWD）执行：
#   su - ubuntu -c 'set -e; cd <repo>; bash .star/k8s/postcreate.sh'
# 退出 0 = 集群就绪（master 在两个节点 Ready 后才返回）并输出唯一一行 automation_RESULT rc=0；
# 退出非 0 = bootstrap failed，诊断落在 ~/k8s-env-logs/（root-only 的 kubeadm 日志另有脱敏副本）。
#
# 流程（docs/k8s-env.md §5）：
#   公共主机准备 → 等 overlay IP →
#     master: kubeadm init → 登录用户 kubeconfig → 清理 init 默认 token → Flannel →
#             token create + CA hash → overlay HTTP rendezvous(<env>/join.json) →
#             等两节点 Ready → 停服务/删 token → 结果
#     worker: 等/扫描 join.json → 渲染 kubeadm-join.yaml(0600) → kubeadm join →
#             检查 kubelet/证书/node-ip → 失败 reset 后重试一次 → 结果
#
# 约定：所有长命令/等待都有 timeout 或 deadline；不依赖 jq；join token 不写日志/终端。
set -Eeuo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
cd "$REPO"

PY="$HERE/k8s_env.py"
for _f in "$HERE/config.env" "$HERE/lib.sh" "$HERE/host-prep.sh" "$PY" \
  "$HERE/kubeadm-init.yaml.tmpl" "$HERE/kubeadm-join.yaml.tmpl"; do
  if [[ ! -f $_f ]]; then
    printf '== k8s-env: ERROR: missing required file: %s\n' "$_f" >&2
    exit 1
  fi
done

# shellcheck source=config.env
source "$HERE/config.env"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
# shellcheck source=host-prep.sh
source "$HERE/host-prep.sh"

# 全局状态（供 trap / 函数使用；先初始化，避免 set -u 下未定义）
ROLE=""
ENV_NAME=""
HOST_NAME=""
NODE_IP_ACTUAL=""
K8S_EFFECTIVE=""
PAUSE_IMAGE=""
KUBELET_RESOLV_CONF_EFFECTIVE=""
CA_HASH=""
MASTER_TOKEN=""
RDV_ROOT=""
RDV_PID=""
JOIN_FILE=""
FLANNEL_MANIFEST_EFFECTIVE=""
LAST_NODES_SUMMARY=""
TOKEN_CREATED_AT=0
MASTER_INIT_BY_US=0
MASTER_DEFAULT_TOKENS_CLEARED=0
RESULT_EMITTED=0
DEADLINE_GLOBAL=0
DEADLINE_JOIN=0
START_SECONDS=0

if [[ -z ${HOME:-} || $HOME != /* || $HOME == / ]]; then
  printf '== k8s-env: ERROR: HOME must be a non-root absolute path (got %s)\n' "${HOME:-<unset>}" >&2
  exit 1
fi
DIAG_DIR="$HOME/k8s-env-logs"
WORK_DIR="$HOME/k8s-env-run"
RUN_LOG="$DIAG_DIR/run.log"
APT_LOG="$DIAG_DIR/apt.log"

# 清理上次运行残留的临时目录（可能含 join.yaml/join.json），再创建日志目录。
if [[ -e $WORK_DIR ]]; then
  rm -rf -- "$WORK_DIR"
fi
mkdir -p -- "$WORK_DIR" "$DIAG_DIR" || {
  printf '== k8s-env: ERROR: cannot create %s or %s\n' "$WORK_DIR" "$DIAG_DIR" >&2
  exit 1
}
chmod 700 "$WORK_DIR" "$DIAG_DIR" 2>/dev/null || true
: >"$RUN_LOG" 2>/dev/null || true
: >"$APT_LOG" 2>/dev/null || true

# ---------------------------------------------------------------------------
# 配置校验
# ---------------------------------------------------------------------------

require_config_value() {
  local name=$1 value
  value=${!name}
  [[ -n $value ]] || die "config.env: $name must not be empty"
}

require_config_int() {
  local name=$1 min=$2 max=$3 value
  value=${!name}
  [[ $value =~ ^[0-9]+$ ]] || die "config.env: $name must be an integer (got '$value')"
  (( value >= min && value <= max )) || die "config.env: $name=$value is outside the supported range [$min, $max]"
}

validate_config() {
  local name value
  need_cmd python3
  [[ -f $PY ]] || die "python helper not found: $PY"
  [[ -f $REPO/$FLANNEL_MANIFEST ]] || die "flannel manifest not found: ${FLANNEL_MANIFEST:-<empty>} (repo $REPO)"

  for name in KUBE_APT IMAGE_REPO POD_CIDR SERVICE_CIDR OVERLAY_SUBNET OVERLAY_MTU \
    MASTER_MEMBER WORKER_MEMBER JOIN_PORT JOIN_TOKEN_TTL WAIT_READY_SECONDS WAIT_JOIN_SECONDS \
    WAIT_NETWORK_SECONDS EXPECTED_NODES KUBELET_CHECK_SECONDS GLOBAL_BUDGET_SECONDS \
    JOIN_POLL_SECONDS READY_POLL_SECONDS SCAN_ENABLED SCAN_AFTER_SECONDS SCAN_INTERVAL_SECONDS \
    SCAN_CONNECT_TIMEOUT SCAN_CONCURRENCY SCAN_MAX_HOSTS TIMEOUT_APT_UPDATE TIMEOUT_APT_INSTALL \
    TIMEOUT_KUBEADM_INIT TIMEOUT_KUBEADM_JOIN TIMEOUT_KUBECTL TIMEOUT_CNI_APPLY \
    WAIT_APISERVER_SECONDS; do
    require_config_value "$name"
  done

  [[ $CNI == flannel ]] || die "config.env: CNI='$CNI' is not supported; only flannel is implemented"
  [[ $KUBE_APT =~ ^https?://[^[:space:]]+$ ]] || die "config.env: KUBE_APT must be an http(s) URL (got '$KUBE_APT')"
  while [[ $KUBE_APT == */ ]]; do KUBE_APT=${KUBE_APT%/}; done
  KUBE_APT="${KUBE_APT}/"

  [[ $IMAGE_REPO =~ ^[A-Za-z0-9._/-]+$ && $IMAGE_REPO != /* ]] || die "config.env: IMAGE_REPO must be a registry/repository path without scheme (got '$IMAGE_REPO')"
  while [[ $IMAGE_REPO == */ ]]; do IMAGE_REPO=${IMAGE_REPO%/}; done
  [[ -n $IMAGE_REPO ]] || die "config.env: IMAGE_REPO must not be empty"

  if [[ -n ${KUBE_APT_KEY:-} ]]; then
    [[ $KUBE_APT_KEY =~ ^(https?://|file://|/)[^[:space:]]+$ ]] || die "config.env: KUBE_APT_KEY must be an http(s) URL, file:// URL or absolute path"
  fi

  [[ $MASTER_MEMBER =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "config.env: MASTER_MEMBER must be a DNS-1123 label (got '$MASTER_MEMBER')"
  [[ $WORKER_MEMBER =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "config.env: WORKER_MEMBER must be a DNS-1123 label (got '$WORKER_MEMBER')"
  [[ $MASTER_MEMBER != "$WORKER_MEMBER" ]] || die "config.env: MASTER_MEMBER and WORKER_MEMBER must differ"

  if [[ -n ${K8S_VERSION:-} && $K8S_VERSION != auto ]]; then
    [[ $K8S_VERSION =~ ^v[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$ ]] || die "config.env: K8S_VERSION must look like v1.38.0 (or be empty/auto)"
    [[ -n ${K8S_PKG_SUFFIX:-} ]] || die "config.env: K8S_PKG_SUFFIX is required when K8S_VERSION is pinned"
    [[ $K8S_PKG_SUFFIX =~ ^[0-9A-Za-z.+~-]+$ ]] || die "config.env: K8S_PKG_SUFFIX has unexpected characters"
  fi
  if [[ -n ${FLANNEL_IMAGE_REPO:-} ]]; then
    [[ $FLANNEL_IMAGE_REPO =~ ^[A-Za-z0-9._/-]+$ && $FLANNEL_IMAGE_REPO != /* ]] || die "config.env: FLANNEL_IMAGE_REPO must be a registry/repository path without scheme (got '$FLANNEL_IMAGE_REPO')"
    while [[ $FLANNEL_IMAGE_REPO == */ ]]; do FLANNEL_IMAGE_REPO=${FLANNEL_IMAGE_REPO%/}; done
  fi

  [[ $JOIN_TOKEN_TTL =~ ^[0-9]+(\.[0-9]+)?(s|m|h)([0-9]+(\.[0-9]+)?(s|m|h))*$ ]] || die "config.env: JOIN_TOKEN_TTL must be a duration such as 60m or 1h (got '$JOIN_TOKEN_TTL')"

  require_config_int JOIN_PORT 1 65535
  [[ $JOIN_PORT != 6443 ]] || die "config.env: JOIN_PORT must not be 6443 (kube-apiserver)"
  require_config_int OVERLAY_MTU 576 65535
  require_config_int EXPECTED_NODES 2 16
  require_config_int GLOBAL_BUDGET_SECONDS 300 86400
  require_config_int WAIT_READY_SECONDS 10 86400
  require_config_int WAIT_JOIN_SECONDS 10 86400
  require_config_int WAIT_NETWORK_SECONDS 1 3600
  require_config_int WAIT_APISERVER_SECONDS 5 3600
  require_config_int KUBELET_CHECK_SECONDS 1 600
  require_config_int JOIN_POLL_SECONDS 1 60
  require_config_int READY_POLL_SECONDS 1 60
  require_config_int TIMEOUT_APT_UPDATE 10 3600
  require_config_int TIMEOUT_APT_INSTALL 30 7200
  require_config_int TIMEOUT_KUBEADM_INIT 30 7200
  require_config_int TIMEOUT_KUBEADM_JOIN 30 7200
  require_config_int TIMEOUT_KUBECTL 5 600
  require_config_int TIMEOUT_CNI_APPLY 10 1800
  require_config_int SCAN_ENABLED 0 1
  require_config_int SCAN_AFTER_SECONDS 0 3600
  require_config_int SCAN_INTERVAL_SECONDS 1 3600
  require_config_int SCAN_CONCURRENCY 1 512
  require_config_int SCAN_MAX_HOSTS 2 65534
  [[ $SCAN_CONNECT_TIMEOUT =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "config.env: SCAN_CONNECT_TIMEOUT must be a number (got '$SCAN_CONNECT_TIMEOUT')"

  if [[ -n ${NODE_IP:-} ]]; then
    python3 "$PY" validate-ip --ip "$NODE_IP" --subnet "$OVERLAY_SUBNET" >/dev/null 2>>"$RUN_LOG" \
      || die "config.env: NODE_IP=$NODE_IP is not a valid IPv4 address in OVERLAY_SUBNET=$OVERLAY_SUBNET"
  fi
  if [[ -n ${MASTER_IP:-} ]]; then
    python3 "$PY" validate-ip --ip "$MASTER_IP" --subnet "$OVERLAY_SUBNET" >/dev/null 2>>"$RUN_LOG" \
      || die "config.env: MASTER_IP=$MASTER_IP is not a valid IPv4 address in OVERLAY_SUBNET=$OVERLAY_SUBNET"
  else
    python3 "$PY" default-master --subnet "$OVERLAY_SUBNET" >/dev/null 2>>"$RUN_LOG" \
      || die "cannot derive default master IP from OVERLAY_SUBNET=$OVERLAY_SUBNET; set MASTER_IP"
  fi

  if [[ -n ${KUBELET_RESOLV_CONF:-} && $KUBELET_RESOLV_CONF != none && $KUBELET_RESOLV_CONF != /* ]]; then
    die "config.env: KUBELET_RESOLV_CONF must be empty, 'none' or an absolute path (got '$KUBELET_RESOLV_CONF')"
  fi

  python3 "$PY" validate-cidrs --overlay "$OVERLAY_SUBNET" --pod "$POD_CIDR" --service "$SERVICE_CIDR" \
    >/dev/null 2>>"$RUN_LOG" \
    || die "invalid or overlapping CIDRs: OVERLAY_SUBNET=$OVERLAY_SUBNET POD_CIDR=$POD_CIDR SERVICE_CIDR=$SERVICE_CIDR"
}

validate_role_hostname() {
  local host=$1 env=$2
  [[ $host =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "hostname '$host' must be a lowercase DNS-1123 label"
  (( ${#host} <= 63 )) || die "hostname '$host' is longer than 63 characters"
  [[ $env =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "environment name '$env' derived from hostname is not a DNS-1123 label"
  return 0
}

check_runtime_prereqs() {
  need_cmd python3
  need_cmd timeout
  need_cmd hostname
  need_cmd systemctl
  need_cmd stat
  need_cmd modprobe
  need_cmd sed
  need_cmd awk
  need_cmd grep
  need_cmd install
  [[ -f $PY ]] || die "python helper not found: $PY"
  [[ -f $HERE/kubeadm-init.yaml.tmpl ]] || die "missing template: kubeadm-init.yaml.tmpl"
  [[ -f $HERE/kubeadm-join.yaml.tmpl ]] || die "missing template: kubeadm-join.yaml.tmpl"
  if (( EUID != 0 )); then
    sudo -n true 2>/dev/null || die "sudo -n failed for $(id -un); passwordless sudo is required"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# 通用小函数
# ---------------------------------------------------------------------------

emit_result_ok() {
  if [[ ${RESULT_EMITTED:-0} == 1 ]]; then
    die "internal error: result line already emitted"
  fi
  RESULT_EMITTED=1
  # 供扩展 profile（如 .star/k8s-ovs-ovn/）复用：基础 k8s 引导成功但先不输出
  # 结果行，由外层 profile 在 OVS/OVN 步骤也成功后只输出一次。
  if [[ ${K8S_BOOTSTRAP_DEFER_RESULT:-0} == 1 ]]; then
    return 0
  fi
  result_ok
}

api_health_admin() {
  as_root timeout -k 5 15 kubectl --kubeconfig /etc/kubernetes/admin.conf --request-timeout=8s get --raw=/healthz >/dev/null 2>&1
}

api_health_user() {
  timeout --foreground -k 10 15 kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s get --raw=/healthz >/dev/null 2>&1
}

kctl() {
  timeout --foreground -k 10 "${TIMEOUT_KUBECTL:-60}" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=15s "$@"
}

# Flannel 清单位于 REPO 内；只做可选镜像前缀重写，vendored 文件本身不修改。
prepare_flannel_manifest() {
  local src="$REPO/$FLANNEL_MANIFEST"
  [[ -f $src ]] || die "flannel manifest not found: $src"
  if [[ -n ${FLANNEL_IMAGE_REPO:-} ]]; then
    local repo=${FLANNEL_IMAGE_REPO%/}
    [[ $repo =~ ^[A-Za-z0-9._/-]+$ && $repo != /* ]] || die "invalid FLANNEL_IMAGE_REPO: $FLANNEL_IMAGE_REPO"
    sed "s#ghcr\.io/flannel-io#${repo}#g" "$src" >"$WORK_DIR/flannel.yaml" || die "failed to rewrite flannel manifest"
    FLANNEL_MANIFEST_EFFECTIVE="$WORK_DIR/flannel.yaml"
    log "flannel images rewritten: ghcr.io/flannel-io -> $repo"
  else
    FLANNEL_MANIFEST_EFFECTIVE=$src
  fi
  grep -q 'name: FLANNELD_IFACE' "$FLANNEL_MANIFEST_EFFECTIVE" || die "flannel manifest is missing FLANNELD_IFACE injection"
  # 清单用 downward API 注入：valueFrom.fieldRef.fieldPath: status.hostIP。
  grep -q 'fieldPath: status.hostIP' "$FLANNEL_MANIFEST_EFFECTIVE" || die "flannel manifest is missing FLANNELD_IFACE=status.hostIP (fieldPath)"
  if ! grep -Eq "\"MTU\"[[:space:]]*:[[:space:]]*${OVERLAY_MTU}([^0-9]|$)" "$FLANNEL_MANIFEST_EFFECTIVE"; then
    log "WARN: flannel manifest Backend.MTU does not match OVERLAY_MTU=$OVERLAY_MTU"
  fi
  if ! grep -Eq "\"Network\"[[:space:]]*:[[:space:]]*\"${POD_CIDR}\"" "$FLANNEL_MANIFEST_EFFECTIVE"; then
    log "WARN: flannel manifest Network does not match POD_CIDR=$POD_CIDR"
  fi
}

# ---------------------------------------------------------------------------
# master：init、kubeconfig、token、rendezvous、等待 Ready
# ---------------------------------------------------------------------------

install_user_kubeconfig() {
  local user group
  user=$(id -un)
  group=$(id -gn)
  as_root timeout -k 5 20 install -d -m 700 -o "$user" -g "$group" "$HOME/.kube" || die "cannot create $HOME/.kube"
  as_root timeout -k 5 20 install -m 600 -o "$user" -g "$group" /etc/kubernetes/admin.conf "$HOME/.kube/config" \
    || die "cannot install kubeconfig to $HOME/.kube/config"
  log "kubeconfig: $HOME/.kube/config"
}

# 删除当前所有 bootstrap token；只输出数量，不输出/记录完整 token。
delete_all_bootstrap_tokens() {
  local attempt=0 json="" ids="" id count=0 rc=0
  for attempt in 1 2 3; do
    if json=$(as_root timeout -k 5 30 kubeadm token list -o json --kubeconfig /etc/kubernetes/admin.conf 2>>"$RUN_LOG"); then
      break
    fi
    json=""
    sleep 2
  done
  if [[ -z $json ]]; then
    log "ERROR: kubeadm token list failed"
    return 1
  fi
  if ! ids=$(printf '%s' "$json" | python3 "$PY" token-ids 2>>"$RUN_LOG"); then
    log "ERROR: cannot parse kubeadm token list output"
    return 1
  fi
  if [[ -z $ids ]]; then
    log "bootstrap tokens: none to remove"
    return 0
  fi
  while IFS= read -r id; do
    [[ -n $id ]] || continue
    if as_root timeout -k 5 30 kubeadm token delete "$id" --kubeconfig /etc/kubernetes/admin.conf >>"$RUN_LOG" 2>&1; then
      count=$((count + 1))
    else
      rc=1
    fi
  done <<<"$ids"
  log "bootstrap tokens removed: $count"
  return "$rc"
}

# 创建短 TTL join token；值只存内存/0600 join.json，不打印。
create_master_token() {
  local token="" rc=0
  token=$(as_root timeout -k 5 60 kubeadm token create --ttl "$JOIN_TOKEN_TTL" --kubeconfig /etc/kubernetes/admin.conf 2>>"$RUN_LOG") || rc=$?
  if (( rc != 0 )); then
    die "kubeadm token create --ttl $JOIN_TOKEN_TTL failed (rc=$rc); see $RUN_LOG"
  fi
  MASTER_TOKEN=$token
  is_bootstrap_token "$MASTER_TOKEN" || die "kubeadm token create returned an unexpected value"
  TOKEN_CREATED_AT=$SECONDS
  log "join token created (ttl $JOIN_TOKEN_TTL; value not logged)"
}

compute_ca_hash() {
  local hash=""
  hash=$(as_root timeout -k 5 30 sh -c 'openssl x509 -pubkey -in /etc/kubernetes/pki/ca.crt | openssl pkey -pubin -outform der 2>/dev/null | openssl dgst -sha256 -hex | sed "s/^.* //"') \
    || die "failed to compute CA certificate key hash"
  hash=$(printf '%s' "$hash" | tr -d '[:space:]')
  is_ca_key_hash "$hash" || die "unexpected CA certificate key hash format"
  CA_HASH=$hash
  log "CA certificate key hash computed"
}

delete_master_token() {
  local token=${MASTER_TOKEN:-} token_id attempt rc=0
  if [[ -z $token ]]; then
    return 0
  fi
  # kubeadm token delete 接受 6 位 token id；只把 id 放进命令行，完整 token 不离开内存/0600 文件。
  token_id=${token%%.*}
  for attempt in 1 2 3; do
    if as_root timeout -k 5 30 kubeadm token delete "$token_id" --kubeconfig /etc/kubernetes/admin.conf >>"$RUN_LOG" 2>&1; then
      MASTER_TOKEN=""
      log "join token deleted"
      return 0
    else
      rc=$?
      sleep 1
    fi
  done
  log "WARN: failed to delete join token (rc=$rc); it expires after JOIN_TOKEN_TTL=$JOIN_TOKEN_TTL"
  return 1
}

# 发布 <env>/join.json（0600，位于 /dev/shm 或 /tmp 的 0700 临时目录）。
publish_join_info() {
  local base=/tmp file issued
  if [[ -d /dev/shm && -w /dev/shm ]]; then
    base=/dev/shm
  fi
  RDV_ROOT=$(mktemp -d "$base/k8s-env-rdv.XXXXXX") || die "mktemp failed for rendezvous directory"
  chmod 700 "$RDV_ROOT" 2>/dev/null || true
  mkdir -p -- "$RDV_ROOT/$ENV_NAME" || die "cannot create rendezvous dir $RDV_ROOT/$ENV_NAME"
  chmod 700 "$RDV_ROOT/$ENV_NAME" 2>/dev/null || true
  file="$RDV_ROOT/$ENV_NAME/join.json"
  issued=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  if ! (
    umask 077
    cat >"$file" <<EOF
{
  "schema": 1,
  "environment": "$ENV_NAME",
  "apiServerEndpoint": "$NODE_IP_ACTUAL:6443",
  "token": "$MASTER_TOKEN",
  "caCertHashes": ["sha256:$CA_HASH"],
  "masterHostname": "$HOST_NAME",
  "tokenTTL": "$JOIN_TOKEN_TTL",
  "issuedAt": "$issued"
}
EOF
  ); then
    die "cannot write join.json"
  fi
  chmod 600 "$file" 2>/dev/null || true
  log "join info published: $file (0600, dir $RDV_ROOT)"
}

start_rendezvous() {
  local logfile="$DIAG_DIR/rendezvous.log" deadline stat
  need_cmd curl
  ( umask 077; : >>"$logfile" ) 2>/dev/null || true
  python3 -m http.server "$JOIN_PORT" --bind "$NODE_IP_ACTUAL" --directory "$RDV_ROOT" \
    </dev/null >>"$logfile" 2>&1 &
  RDV_PID=$!
  deadline=$((SECONDS + 15))
  while :; do
    stat=$(ps -o stat= -p "$RDV_PID" 2>/dev/null | tr -d '[:space:]' || true)
    if ! kill -0 "$RDV_PID" 2>/dev/null || [[ $stat == Z* ]]; then
      show_file_tail "$logfile" 4
      wait "$RDV_PID" 2>/dev/null || true
      RDV_PID=""
      die "rendezvous HTTP server exited early (is port $JOIN_PORT already in use on $NODE_IP_ACTUAL?)"
    fi
    if timeout --foreground -k 10 3 curl --noproxy '*' -fsS "http://$NODE_IP_ACTUAL:$JOIN_PORT/$ENV_NAME/join.json" -o /dev/null 2>/dev/null; then
      log "rendezvous serving: http://$NODE_IP_ACTUAL:$JOIN_PORT/$ENV_NAME/join.json (bind overlay IP only)"
      return 0
    fi
    if (( SECONDS >= deadline )); then
      show_file_tail "$logfile" 4
      die "rendezvous HTTP server did not become reachable on $NODE_IP_ACTUAL:$JOIN_PORT within 15s"
    fi
    sleep 0.5
  done
}

stop_rendezvous() {
  local pid=${RDV_PID:-} stat
  if [[ -z $pid ]]; then
    return 0
  fi
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      stat=$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)
      if ! kill -0 "$pid" 2>/dev/null || [[ $stat == Z* ]]; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
  wait "$pid" 2>/dev/null || true
  RDV_PID=""
  return 0
}

remove_rendezvous_files() {
  if [[ -n ${RDV_ROOT:-} && $RDV_ROOT != / ]]; then
    rm -rf -- "$RDV_ROOT" 2>/dev/null || true
  fi
  RDV_ROOT=""
  return 0
}

# 轮询 kubectl get nodes，直到 master/worker 两个预期节点都存在且 Ready，
# 且 Ready 节点数 >= EXPECTED_NODES；deadline = token 创建时间 + WAIT_READY_SECONDS，并受全局预算截断。
wait_nodes_ready() {
  local deadline tmp out rc now next_report last left
  deadline=$((TOKEN_CREATED_AT + WAIT_READY_SECONDS))
  (( deadline > DEADLINE_GLOBAL )) && deadline=$DEADLINE_GLOBAL
  tmp="$WORK_DIR/nodes.json"
  last=""
  next_report=0
  LAST_NODES_SUMMARY=""
  while :; do
    rc=1
    if timeout --foreground -k 10 20 kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=10s get nodes -o json \
      >"$tmp" 2>"$WORK_DIR/kubectl.err"; then
      if out=$(python3 "$PY" nodes-ready --file "$tmp" --expected "$HOST_NAME,$ENV_NAME-$WORKER_MEMBER" --min "$EXPECTED_NODES" 2>>"$RUN_LOG"); then
        rc=0
      fi
      if [[ -n $out ]]; then
        last=$out
        LAST_NODES_SUMMARY=$out
      fi
      if (( rc == 0 )); then
        log "nodes ready: $last"
        return 0
      fi
    fi
    now=$SECONDS
    if (( now >= next_report )); then
      log "waiting for nodes: ${last:-api not ready yet}"
      next_report=$((now + 30))
    fi
    if (( now >= deadline )); then
      return 1
    fi
    left=$((deadline - now))
    (( left > READY_POLL_SECONDS )) && left=$READY_POLL_SECONDS
    sleep "$left"
  done
}

# Ready 后的非致命验收提示：节点 InternalIP 应为 overlay；Flannel 应写 FLANNEL_MTU=OVERLAY_MTU-50。
verify_master_cluster() {
  local tmp="$WORK_DIR/nodes-verify.json" out rc=0 mtu_line
  if kctl get nodes -o json >"$tmp" 2>>"$RUN_LOG"; then
    if out=$(python3 "$PY" nodes-verify --file "$tmp" --subnet "$OVERLAY_SUBNET" --master-name "$HOST_NAME" --master-ip "$NODE_IP_ACTUAL" 2>>"$RUN_LOG"); then
      rc=0
    else
      rc=$?
    fi
    log "node InternalIP check: $(printf '%s' "$out" | tr '\n' '; ')"
    (( rc == 0 )) || log "WARN: node InternalIP check failed; expected overlay addresses (${OVERLAY_SUBNET})"
  else
    log "WARN: cannot read nodes JSON for InternalIP check"
  fi

  if as_root timeout -k 5 10 test -r /run/flannel/subnet.env 2>/dev/null; then
    mtu_line=$(as_root timeout -k 5 10 cat /run/flannel/subnet.env 2>/dev/null | grep -E '^FLANNEL_MTU=' | head -n 1 || true)
    log "flannel: ${mtu_line:-FLANNEL_MTU not found}"
    if [[ $mtu_line != "FLANNEL_MTU=$((OVERLAY_MTU - 50))" ]]; then
      log "WARN: expected FLANNEL_MTU=$((OVERLAY_MTU - 50)) from Backend.MTU=$OVERLAY_MTU"
    fi
  else
    log "WARN: /run/flannel/subnet.env not readable yet; verify Flannel iface/MTU manually"
  fi
  return 0
}

run_master() {
  local init_cfg resolv_line manifest_summary need_init t rc
  prepare_flannel_manifest
  manifest_summary=${FLANNEL_MANIFEST_EFFECTIVE#"$REPO"/}

  resolve_kubelet_resolv_conf
  resolv_line=""
  if [[ -n $KUBELET_RESOLV_CONF_EFFECTIVE ]]; then
    resolv_line="resolvConf: \"$KUBELET_RESOLV_CONF_EFFECTIVE\""
  fi

  if [[ -n ${MASTER_IP:-} && $MASTER_IP != "$NODE_IP_ACTUAL" ]]; then
    log "WARN: MASTER_IP=$MASTER_IP differs from this master's overlay IP $NODE_IP_ACTUAL; worker discovery may fail"
  fi
  log "master: hostname=$HOST_NAME overlay_ip=$NODE_IP_ACTUAL kubernetes=$K8S_EFFECTIVE imageRepository=$IMAGE_REPO"

  init_cfg="$WORK_DIR/kubeadm-init.yaml"
  render_template "$HERE/kubeadm-init.yaml.tmpl" "$init_cfg" \
    "MASTER_IP=$NODE_IP_ACTUAL" \
    "MASTER_HOSTNAME=$HOST_NAME" \
    "K8S_VERSION=$K8S_EFFECTIVE" \
    "IMAGE_REPO=$IMAGE_REPO" \
    "DNS_IMAGE_REPO=$DNS_IMAGE_REPO" \
    "POD_CIDR=$POD_CIDR" \
    "SERVICE_CIDR=$SERVICE_CIDR" \
    "RESOLV_CONF_LINE=$resolv_line" || die "failed to render kubeadm-init.yaml"
  cp -f -- "$init_cfg" "$DIAG_DIR/kubeadm-init.yaml" 2>/dev/null || true
  chmod 644 "$DIAG_DIR/kubeadm-init.yaml" 2>/dev/null || true
  log "kubeadm init config: $DIAG_DIR/kubeadm-init.yaml"

  # 幂等：已有健康控制面则跳过 init；有 admin.conf 但 API 不健康、或有残留静态 Pod 时直接失败并请重建 ENV。
  need_init=1
  if as_root test -s /etc/kubernetes/admin.conf; then
    log "existing /etc/kubernetes/admin.conf found; checking control plane health"
    t=$(step_timeout 60 "$DEADLINE_GLOBAL")
    if (( t >= 5 )) && wait_for "$t" 2 api_health_admin; then
      need_init=0
      log "reusing existing control plane (kubeadm init skipped)"
    else
      die "existing control plane is present but not healthy; delete and recreate the ENV (no automatic kubeadm reset on master)"
    fi
  # The kubelet package ships /etc/kubernetes/manifests/.kubelet-keep (an empty
  # hidden placeholder), so only real static Pod manifests count as leftovers.
  elif as_root sh -c 'test -d /etc/kubernetes/manifests && [ -n "$(find /etc/kubernetes/manifests -maxdepth 1 -type f -name "*.yaml" 2>/dev/null)" ]'; then
    die "partial control plane state found (/etc/kubernetes/manifests contains static Pod manifests but admin.conf is missing); delete and recreate the ENV"
  fi

  if (( need_init == 1 )); then
    t=$(step_timeout "$TIMEOUT_KUBEADM_INIT" "$DEADLINE_GLOBAL")
    (( t >= 30 )) || die "not enough global budget for kubeadm init (${t}s left)"
    MASTER_INIT_BY_US=1
    log "running kubeadm init --config $init_cfg --skip-token-print (timeout ${t}s; output: $DIAG_DIR/kubeadm-init.log root-only)"
    rc=0
    run_priv_logged "$t" "$DIAG_DIR/kubeadm-init.log" kubeadm init --config "$init_cfg" --skip-token-print || rc=$?
    if (( rc != 0 )); then
      redact_priv_log "$DIAG_DIR/kubeadm-init.log" "$DIAG_DIR/kubeadm-init.redacted.log"
      show_priv_log_tail "$DIAG_DIR/kubeadm-init.log" 6
      die "kubeadm init failed (rc=$rc); see $DIAG_DIR/kubeadm-init.log (root-only), $DIAG_DIR/kubeadm-init.redacted.log and diagnostics"
    fi
    log "kubeadm init succeeded"
  fi

  install_user_kubeconfig

  t=$(step_timeout "$WAIT_APISERVER_SECONDS" "$DEADLINE_GLOBAL")
  (( t >= 10 )) || die "not enough global budget to wait for the apiserver (${t}s left)"
  log "waiting for apiserver /healthz (timeout ${t}s)"
  wait_for "$t" 2 api_health_user || die "apiserver did not become healthy within ${t}s"

  if (( need_init == 1 )); then
    delete_all_bootstrap_tokens || die "failed to remove the default bootstrap token created by kubeadm init; refusing to publish join info"
    MASTER_DEFAULT_TOKENS_CLEARED=1
  fi

  # 应用 Flannel（vendored；FLANNELD_IFACE=status.hostIP，Backend.MTU=OVERLAY_MTU）。
  t=$(step_timeout "$TIMEOUT_CNI_APPLY" "$DEADLINE_GLOBAL")
  (( t >= 10 )) || die "not enough global budget to apply CNI (${t}s left)"
  log "applying CNI manifest: $manifest_summary (timeout ${t}s)"
  rc=0
  timeout --foreground -k 10 "$t" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=15s apply -f "$FLANNEL_MANIFEST_EFFECTIVE" \
    >>"$RUN_LOG" 2>&1 || rc=$?
  (( rc == 0 )) || die "kubectl apply flannel failed (rc=$rc); see $RUN_LOG and $DIAG_DIR"

  create_master_token
  compute_ca_hash
  publish_join_info
  start_rendezvous

  if ! wait_nodes_ready; then
    show_file_tail "$WORK_DIR/kubectl.err" 4
    die "nodes did not become Ready within WAIT_READY_SECONDS=${WAIT_READY_SECONDS}s (last: ${LAST_NODES_SUMMARY:-unavailable}); see $DIAG_DIR"
  fi
  log "cluster ready: ${LAST_NODES_SUMMARY:-expected nodes Ready}"
  verify_master_cluster || true

  # 成功清理顺序：先停 rendezvous 并删 join.json（不再暴露），再删 token。
  stop_rendezvous
  remove_rendezvous_files
  delete_master_token || true
  collect_success_summary
  log "master done: $HOST_NAME ($NODE_IP_ACTUAL)"
  emit_result_ok
  return 0
}

# ---------------------------------------------------------------------------
# worker：发现 join 信息、join、本机 kubelet 检查、失败 reset + 重试一次
# ---------------------------------------------------------------------------

# kubeadm 通常写 --node-ip=<ip>，但兼容 --node-ip <ip> 的写法。
kubelet_flags_have_node_ip() {
  local flags=/var/lib/kubelet/kubeadm-flags.env
  as_root timeout -k 5 10 grep -Fq -- "--node-ip=$NODE_IP_ACTUAL" "$flags" 2>/dev/null && return 0
  as_root timeout -k 5 10 grep -Fq -- "--node-ip $NODE_IP_ACTUAL" "$flags" 2>/dev/null && return 0
  return 1
}

worker_local_check() {
  as_root timeout -k 5 10 systemctl is-active --quiet containerd 2>/dev/null || return 1
  as_root timeout -k 5 10 systemctl is-active --quiet kubelet 2>/dev/null || return 1
  as_root timeout -k 5 10 test -s /var/lib/kubelet/pki/kubelet-client-current.pem 2>/dev/null || return 1
  as_root timeout -k 5 10 test -s /etc/kubernetes/kubelet.conf 2>/dev/null || return 1
  kubelet_flags_have_node_ip || return 1
  return 0
}

worker_local_state() {
  local containerd_state="inactive" kubelet_state="inactive" cert="no" conf="no" flag="no"
  as_root timeout -k 5 10 systemctl is-active --quiet containerd 2>/dev/null && containerd_state="active"
  as_root timeout -k 5 10 systemctl is-active --quiet kubelet 2>/dev/null && kubelet_state="active"
  as_root timeout -k 5 10 test -s /var/lib/kubelet/pki/kubelet-client-current.pem 2>/dev/null && cert="yes"
  as_root timeout -k 5 10 test -s /etc/kubernetes/kubelet.conf 2>/dev/null && conf="yes"
  kubelet_flags_have_node_ip && flag="yes"
  printf 'containerd=%s kubelet=%s cert=%s kubelet.conf=%s node-ip-flag=%s' "$containerd_state" "$kubelet_state" "$cert" "$conf" "$flag"
}

worker_has_residual_state() {
  as_root timeout -k 5 10 test -e /etc/kubernetes/kubelet.conf 2>/dev/null && return 0
  as_root timeout -k 5 10 test -e /etc/kubernetes/bootstrap-kubelet.conf 2>/dev/null && return 0
  as_root timeout -k 5 10 test -e /var/lib/kubelet/pki/kubelet-client-current.pem 2>/dev/null && return 0
  return 1
}

worker_reset() {
  local logfile="$DIAG_DIR/kubeadm-reset.log" rc=0
  log "resetting worker state: kubeadm reset -f (output: $logfile)"
  as_root timeout --foreground -k 10 180 kubeadm reset -f --cri-socket "$CRI_SOCKET" >>"$logfile" 2>&1 || rc=$?
  if (( rc != 0 )); then
    log "WARN: kubeadm reset returned rc=$rc; continuing with residual cleanup"
  fi
  as_root timeout -k 5 60 rm -rf /etc/cni/net.d /var/lib/kubelet/pki /etc/kubernetes/kubelet.conf /etc/kubernetes/bootstrap-kubelet.conf \
    >>"$logfile" 2>&1 || true
  as_root timeout -k 5 30 systemctl stop kubelet >>"$logfile" 2>&1 || true
  rm -f -- "$WORK_DIR/kubeadm-join.yaml" "$WORK_DIR/join.json" 2>/dev/null || true
  JOIN_FILE=""
  return 0
}

wait_worker_healthy() {
  local deadline
  # join 已成功时至少做一次本机检查；之后按 KUBELET_CHECK_SECONDS 等待，但不超过全局预算。
  deadline=$((SECONDS + KUBELET_CHECK_SECONDS))
  while :; do
    if worker_local_check; then
      log "worker kubelet check ok: $(worker_local_state)"
      return 0
    fi
    if (( SECONDS >= deadline || SECONDS >= DEADLINE_GLOBAL )); then
      return 1
    fi
    sleep 2
  done
}

# 等 join.json：先轮询主地址；SCAN_AFTER_SECONDS 后按 SCAN_INTERVAL_SECONDS 扫描 overlay 子网。
wait_for_join_info() {
  local primary=$1 tmp="$WORK_DIR/join.json" start next_scan_epoch announced=0 found scan_wall inner nap left
  start=$SECONDS
  next_scan_epoch=$((start + SCAN_AFTER_SECONDS))
  if [[ -z $primary ]]; then
    next_scan_epoch=$start
  fi
  while (( SECONDS < DEADLINE_JOIN )); do
    if [[ -n $primary ]]; then
      if timeout --foreground -k 10 6 python3 "$PY" fetch-join --host "$primary" --join-port "$JOIN_PORT" \
        --environment "$ENV_NAME" --subnet "$OVERLAY_SUBNET" --port 6443 --timeout 2 --output "$tmp" \
        >"$WORK_DIR/fetch.out" 2>"$WORK_DIR/fetch.err"; then
        JOIN_FILE=$tmp
        log "join info found at master candidate $primary"
        return 0
      fi
    fi
    if (( SCAN_ENABLED == 1 )) && (( SECONDS >= next_scan_epoch )); then
      if (( DEADLINE_JOIN - SECONDS > 12 )); then
        scan_wall=10
        inner=$((scan_wall - 2))
        found=""
        if timeout --foreground -k 10 "$scan_wall" python3 "$PY" scan-join --subnet "$OVERLAY_SUBNET" \
          --join-port "$JOIN_PORT" --environment "$ENV_NAME" --port 6443 --exclude "$NODE_IP_ACTUAL" \
          --output "$tmp" --connect-timeout "$SCAN_CONNECT_TIMEOUT" --concurrency "$SCAN_CONCURRENCY" \
          --max-hosts "$SCAN_MAX_HOSTS" --overall-timeout "$inner" \
          >"$WORK_DIR/scan.out" 2>"$WORK_DIR/scan.err"; then
          found=$(head -n 1 "$WORK_DIR/scan.out" 2>/dev/null || true)
        fi
        if [[ -n $found ]]; then
          JOIN_FILE=$tmp
          log "join info found by overlay subnet scan at $found"
          return 0
        fi
        next_scan_epoch=$((SECONDS + SCAN_INTERVAL_SECONDS))
      fi
    fi
    if (( announced == 0 )); then
      log "waiting for join info at http://${primary:-<scan>}:$JOIN_PORT/$ENV_NAME/join.json (scan every ${SCAN_INTERVAL_SECONDS}s after ${SCAN_AFTER_SECONDS}s)"
      announced=1
    fi
    nap=$JOIN_POLL_SECONDS
    left=$((DEADLINE_JOIN - SECONDS))
    (( nap > left )) && nap=$left
    (( nap > 0 )) && sleep "$nap"
  done
  return 1
}

render_join_config() {
  local endpoint token hash
  [[ -n ${JOIN_FILE:-} && -f $JOIN_FILE ]] || die "internal error: no join info file to render"
  endpoint=$(python3 "$PY" join-get --file "$JOIN_FILE" --field endpoint 2>>"$RUN_LOG") \
    || die "cannot read apiServerEndpoint from join info"
  token=$(python3 "$PY" join-get --file "$JOIN_FILE" --field token 2>>"$RUN_LOG") \
    || die "cannot read token from join info"
  hash=$(python3 "$PY" join-get --file "$JOIN_FILE" --field hash 2>>"$RUN_LOG") \
    || die "cannot read CA hash from join info"
  is_bootstrap_token "$token" || die "join info contains an unexpected token format"
  is_ca_key_hash "$hash" || die "join info contains an unexpected CA hash format"
  python3 "$PY" validate-ip --ip "$endpoint" --subnet "$OVERLAY_SUBNET" >/dev/null 2>&1 \
    || die "join info apiServerEndpoint is outside OVERLAY_SUBNET=$OVERLAY_SUBNET"
  render_template "$HERE/kubeadm-join.yaml.tmpl" "$WORK_DIR/kubeadm-join.yaml" \
    "MASTER_IP=$endpoint" \
    "JOIN_TOKEN=$token" \
    "CA_CERT_HASH=$hash" \
    "WORKER_HOSTNAME=$HOST_NAME" \
    "WORKER_IP=$NODE_IP_ACTUAL" || die "failed to render kubeadm-join.yaml"
  chmod 600 "$WORK_DIR/kubeadm-join.yaml" 2>/dev/null || true
  rm -f -- "$JOIN_FILE" 2>/dev/null || true
  JOIN_FILE=""
  log "join config rendered for apiServerEndpoint=$endpoint:6443 (token not logged)"
}

worker_attempt_join() {
  local attempt=$1 logfile t rc=0
  logfile="$DIAG_DIR/kubeadm-join.attempt${attempt}.log"
  t=$(step_timeout "$TIMEOUT_KUBEADM_JOIN" "$DEADLINE_JOIN")
  (( t >= 20 )) || die "not enough join budget for kubeadm join attempt $attempt (${t}s left)"
  log "running kubeadm join --config $WORK_DIR/kubeadm-join.yaml (attempt $attempt, timeout ${t}s; output: $logfile root-only)"
  run_priv_logged "$t" "$logfile" kubeadm join --config "$WORK_DIR/kubeadm-join.yaml" || rc=$?
  rm -f -- "$WORK_DIR/kubeadm-join.yaml" 2>/dev/null || true
  if (( rc != 0 )); then
    redact_priv_log "$logfile" "$DIAG_DIR/kubeadm-join.attempt${attempt}.redacted.log"
    show_priv_log_tail "$logfile" 5
    return "$rc"
  fi
  return 0
}

finish_worker_success() {
  rm -f -- "$WORK_DIR/kubeadm-join.yaml" "$WORK_DIR/join.json" 2>/dev/null || true
  JOIN_FILE=""
  collect_success_summary
  log "worker done: $HOST_NAME ($NODE_IP_ACTUAL)"
  emit_result_ok
  return 0
}

run_worker() {
  local primary="" attempt jrc left
  if [[ -n ${MASTER_IP:-} ]]; then
    python3 "$PY" validate-ip --ip "$MASTER_IP" --subnet "$OVERLAY_SUBNET" >/dev/null 2>>"$RUN_LOG" \
      || die "MASTER_IP=$MASTER_IP is not a valid IPv4 address in OVERLAY_SUBNET=$OVERLAY_SUBNET"
    primary=$MASTER_IP
    [[ $primary != "$NODE_IP_ACTUAL" ]] || die "MASTER_IP=$primary equals this worker's overlay IP; check config.env"
  else
    primary=$(python3 "$PY" default-master --subnet "$OVERLAY_SUBNET" 2>>"$RUN_LOG") \
      || die "cannot derive default master IP from OVERLAY_SUBNET=$OVERLAY_SUBNET; set MASTER_IP"
    if [[ $primary == "$NODE_IP_ACTUAL" ]]; then
      log "WARN: default master candidate $primary equals this worker's overlay IP; disabling primary, relying on subnet scan"
      primary=""
    fi
  fi
  if [[ -z $primary && ${SCAN_ENABLED:-0} != 1 ]]; then
    die "no master candidate: MASTER_IP is empty and SCAN_ENABLED=0"
  fi
  log "worker: hostname=$HOST_NAME overlay_ip=$NODE_IP_ACTUAL master_candidate=${primary:-<scan>} join_port=$JOIN_PORT"

  # 幂等：已经成功加入且本机健康则跳过 join（由 master 做最终 Ready 判定）。
  if worker_local_check; then
    log "worker already joined and kubelet is healthy; skipping join"
    finish_worker_success
    return 0
  fi
  if worker_has_residual_state; then
    log "residual join state found on worker; resetting before join"
    worker_reset
  fi

  DEADLINE_JOIN=$((SECONDS + WAIT_JOIN_SECONDS))
  (( DEADLINE_JOIN > DEADLINE_GLOBAL )) && DEADLINE_JOIN=$DEADLINE_GLOBAL

  attempt=0
  while (( attempt < 2 )); do
    attempt=$((attempt + 1))
    log "waiting for join info (attempt $attempt; join budget ends in $((DEADLINE_JOIN - SECONDS))s)"
    if ! wait_for_join_info "$primary"; then
      show_file_tail "$WORK_DIR/fetch.err" 3
      show_file_tail "$WORK_DIR/scan.err" 3
      die "join info was not discovered within WAIT_JOIN_SECONDS=${WAIT_JOIN_SECONDS}s (master candidate ${primary:-<scan>}); see $DIAG_DIR"
    fi
    render_join_config
    jrc=0
    if worker_attempt_join "$attempt"; then
      if wait_worker_healthy; then
        finish_worker_success
        return 0
      fi
      log "WARN: kubelet health check failed after join attempt $attempt: $(worker_local_state)"
    else
      jrc=$?
      log "WARN: kubeadm join attempt $attempt failed (rc=$jrc)"
    fi
    if (( attempt >= 2 )); then
      break
    fi
    left=$((DEADLINE_JOIN - SECONDS))
    if (( left < 45 )); then
      log "not enough join budget to retry (${left}s left)"
      break
    fi
    log "resetting worker state and retrying join (${left}s budget left)"
    worker_reset
  done
  die "kubeadm join failed after ${attempt} attempt(s); see $DIAG_DIR/kubeadm-join.attempt*.log (root-only), *.redacted.log and diagnostics.txt"
}

# ---------------------------------------------------------------------------
# 清理与 trap
# ---------------------------------------------------------------------------

cleanup_master_tokens() {
  local rc=$1 attempt token_id
  if [[ -n ${MASTER_TOKEN:-} ]]; then
    token_id=${MASTER_TOKEN%%.*}
    for attempt in 1 2 3; do
      if as_root timeout -k 5 30 kubeadm token delete "$token_id" --kubeconfig /etc/kubernetes/admin.conf >>"$RUN_LOG" 2>&1; then
        log "join token deleted during cleanup"
        MASTER_TOKEN=""
        break
      fi
      sleep 1
    done
    if [[ -n ${MASTER_TOKEN:-} ]]; then
      log "WARN: could not delete join token during cleanup; it expires after JOIN_TOKEN_TTL=$JOIN_TOKEN_TTL"
    fi
  fi
  # init 由本次运行执行但默认 token 尚未清理（如 init 失败/中途退出）时，尽力清掉所有 bootstrap token。
  # 控制面不健康时不再逐个尝试 token list（每次要等 API 超时），避免失败收尾被拖长。
  if (( rc != 0 )) && [[ ${MASTER_INIT_BY_US:-0} == 1 && ${MASTER_DEFAULT_TOKENS_CLEARED:-0} != 1 ]]; then
    if as_root test -s /etc/kubernetes/admin.conf 2>/dev/null && api_health_admin; then
      log "cleaning bootstrap tokens left by the failed kubeadm init"
      delete_all_bootstrap_tokens || true
    else
      log "skip bootstrap token cleanup: control plane is not healthy or admin.conf is missing"
    fi
    MASTER_DEFAULT_TOKENS_CLEARED=1
  fi
  return 0
}

cleanup_all() {
  local rc=${1:-0} f
  stop_rendezvous || true
  if [[ ${ROLE:-} == master ]]; then
    cleanup_master_tokens "$rc" || true
  fi
  remove_rendezvous_files || true
  if [[ -n ${WORK_DIR:-} && -d $WORK_DIR ]]; then
    for f in "$WORK_DIR"/*.err; do
      [[ -f $f ]] || continue
      cp -f -- "$f" "$DIAG_DIR/${f##*/}" 2>/dev/null || true
    done
    rm -rf -- "$WORK_DIR" 2>/dev/null || true
  fi
  if [[ -n ${JOIN_FILE:-} ]]; then
    rm -f -- "$JOIN_FILE" 2>/dev/null || true
    JOIN_FILE=""
  fi
  return 0
}

on_err() {
  local rc=${1:-1} line=${2:-?} cmd=${3:-?}
  # 命令替换/子 shell 里的失败（如 detect_role 返回 1、overlay-ip 尚无地址、join 探测失败）
  # 是调用方用 || / if 显式处理的正常路径，不当作意外错误刷日志。
  if (( BASH_SUBSHELL > 0 )); then
    return 0
  fi
  cmd=$(printf '%s' "$cmd" | sed -E "$TOKEN_REDACT_SED" | head -c 240 2>/dev/null) || cmd="<unavailable>"
  log "ERROR: unexpected failure rc=$rc at line $line: $cmd"
}

on_exit() {
  local rc=$?
  trap - EXIT INT TERM ERR
  set +e
  cleanup_all "$rc"
  if (( rc != 0 )); then
    collect_diagnostics
    log "FAILED (rc=$rc); diagnostics: $DIAG_DIR/diagnostics.txt (root-only kubeadm logs: kubeadm-init.log / kubeadm-join.attempt*.log)"
  fi
  exit "$rc"
}

main() {
  validate_config
  HOST_NAME=$(hostname) || die "hostname command failed"
  ROLE=$(detect_role) || die "hostname '$HOST_NAME' must end with -${MASTER_MEMBER} or -${WORKER_MEMBER}; check member names"
  ENV_NAME=$(environment_name) || die "cannot derive environment name from hostname '$HOST_NAME'"
  validate_role_hostname "$HOST_NAME" "$ENV_NAME"
  START_SECONDS=$SECONDS
  DEADLINE_GLOBAL=$((START_SECONDS + GLOBAL_BUDGET_SECONDS))
  log "start: role=$ROLE environment=$ENV_NAME host=$HOST_NAME repo=$REPO"

  check_runtime_prereqs
  prepare_host
  wait_for_overlay_ip

  if [[ $ROLE == master ]]; then
    run_master
  else
    run_worker
  fi
  [[ ${RESULT_EMITTED:-0} == 1 ]] || die "internal error: bootstrap finished without emitting the result line"
}

trap 'on_err "$?" "$LINENO" "$BASH_COMMAND"' ERR
trap 'on_exit' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

main "$@"
