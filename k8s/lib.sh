#!/usr/bin/env bash
# k8s-env 公共函数；由 postcreate.sh 在 source config.env 之后加载。
#
# 约定：
#   - 调用方设置 ROLE / ENV_NAME / HOST_NAME / NODE_IP_ACTUAL / DIAG_DIR / WORK_DIR / RUN_LOG；
#   - 所有 root 操作走 `sudo -n`（模板登录用户 ubuntu 有 NOPASSWD sudo），脚本自身也可用 root 运行；
#   - 任何包含 join token 的内容都不进日志/终端；root-only 日志只由 root 读取或经 redact 后复制。

CRI_SOCKET=unix:///run/containerd/containerd.sock
TOKEN_REDACT_SED='s/[a-z0-9]{6}\.[a-z0-9]{16}/<redacted-token>/g'

log() {
  local ts msg
  ts=$(date -u +%H:%M:%S 2>/dev/null || true)
  msg="== k8s-env: $*"
  printf '%s\n' "$msg" >&2
  if [[ -n ${RUN_LOG:-} ]]; then
    printf '%s %s\n' "$ts" "$msg" >>"$RUN_LOG" 2>/dev/null || true
  fi
}

die() {
  log "ERROR: $*"
  exit 1
}

# Labels are data, never shell code. Only the node registration name uses hostname.
identify_member() {
  local host=$1 file=${POLAR_FILE:-/etc/polar} line key value master="" worker=""
  [[ $host =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ && ${#host} -le 63 ]] \
    || die "hostname '$host' must be a DNS-1123 label of at most 63 characters"
  [[ -f $file && -r $file ]] || die "missing $file; create this instance with PolarStar labels"
  EXPECTED_NODES=""
  ENV_NAME=""
  while IFS= read -r line || [[ -n $line ]]; do
    [[ -n $line ]] || continue
    [[ $line == *=* ]] || die "invalid label line in $file"
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      master|worker)
        [[ $value == true || $value == false ]] || die "$key in $file must be true or false"
        if [[ $key == master ]]; then
          [[ -z $master ]] || die "duplicate master label in $file"
          master=$value
        else
          [[ -z $worker ]] || die "duplicate worker label in $file"
          worker=$value
        fi ;;
      nodes)
        [[ -z $EXPECTED_NODES && $value =~ ^([2-9]|1[0-6])$ ]] || die "expected one nodes label in $file (2-16 including master)"
        EXPECTED_NODES=$value ;;
      lightstar.io/cluster-environment)
        [[ -z $ENV_NAME && $value =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$ ]] || die "invalid environment label in $file"
        ENV_NAME=$value ;;
    esac
  done <"$file"
  [[ -n $EXPECTED_NODES ]] || die "missing nodes label in $file"
  # A manually supplied label file can use the same private-network rendezvous path on all members.
  ENV_NAME=${ENV_NAME:-polar}
  if [[ $master == true && $worker != true ]]; then
    ROLE=master
  elif [[ $worker == true && $master != true ]]; then
    ROLE=worker
  else
    die "set exactly one of master=true or worker=true in $file"
  fi
}

# bounded <seconds> <command...>：给单个长命令加硬超时。
bounded() {
  local seconds=$1
  shift
  timeout --foreground -k 10 "$seconds" "$@"
}

# wait_for <seconds> <interval> <command...>：轮询直到命令成功或超时。
wait_for() {
  local limit=$1 interval=$2
  shift 2
  local deadline=$((SECONDS + limit))
  until "$@"; do
    if ((SECONDS >= deadline)); then
      return 1
    fi
    sleep "$interval"
  done
}

# 成功时由 bootstrap 入口调用一次，供 polarstar-env 判定。
result_ok() {
  printf 'automation_RESULT rc=0\n'
}

# ---------------------------------------------------------------------------
# 基本校验 / 命令检查
# ---------------------------------------------------------------------------

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

is_uint() {
  [[ ${1:-} =~ ^[0-9]+$ ]]
}

is_dns_label() {
  [[ ${1:-} =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] && (( ${#1} <= 63 ))
}

is_bootstrap_token() {
  [[ ${1:-} =~ ^[a-z0-9]{6}\.[a-z0-9]{16}$ ]]
}

is_ca_key_hash() {
  [[ ${1:-} =~ ^[0-9a-f]{64}$ ]]
}

# 运行 root 命令：root 直接执行，否则 sudo -n（不提示密码）。
as_root() {
  if (( EUID == 0 )); then
    "$@"
  else
    sudo -n "$@"
  fi
}

# kubeadm 成功且 stdout 为空表示没有 token。命令失败或响应无法解析时中止。
bootstrap_token_ids() {
  local attempt json
  for attempt in 1 2 3; do
    if json=$(as_root timeout -k 5 30 kubeadm token list -o json --kubeconfig /etc/kubernetes/admin.conf 2>>"$RUN_LOG"); then
      printf '%s' "$json" | python3 "$PY" token-ids 2>>"$RUN_LOG" || return 1
      return 0
    fi
    sleep 2
  done
  log "ERROR: kubeadm token list failed"
  return 1
}

# 仅在本次 init 创建的新控制面清理默认 token，发布加入信息前再次确认。
delete_all_bootstrap_tokens() {
  local ids id count=0 rc=0
  ids=$(bootstrap_token_ids) || return 1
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
  (( rc == 0 )) || return 1
  ids=$(bootstrap_token_ids) || return 1
  if [[ -n $ids ]]; then
    log "ERROR: bootstrap tokens still present after cleanup"
    return 1
  fi
  return 0
}

# 按全局预算截断单步超时：step_timeout <want> <deadline_seconds>，输出 >= 0 的整数秒。
step_timeout() {
  local want=$1 deadline=$2 left
  left=$((deadline - SECONDS))
  (( left < 0 )) && left=0
  (( want > left )) && want=$left
  printf '%d\n' "$want"
}

# 需要至少 <min> 秒剩余全局预算，否则失败（说明当前步骤）。
need_time() {
  local min=$1 what=$2 left
  left=$((DEADLINE_GLOBAL - SECONDS))
  (( left >= min )) || die "global budget (${GLOBAL_BUDGET_SECONDS}s) exhausted before $what (remaining ${left}s, need ${min}s)"
}

# 模板渲染：render_template <tmpl> <out> KEY=VALUE ...
# 只做精确的 {{KEY}} 替换；渲染后若仍有 {{...}} 占位符则失败。输出权限 0600（由调用方自行放宽）。
render_template() {
  local tmpl=$1 out=$2
  shift 2
  [[ -r $tmpl ]] || { log "ERROR: template not readable: $tmpl"; return 1; }
  local content kv key val
  content=$(<"$tmpl") || return 1
  for kv in "$@"; do
    key=${kv%%=*}
    val=${kv#*=}
    # 兼容 bash 5.2 patsub_replacement：转义替换串中的反斜杠与 &。
    val=${val//\\/\\\\}
    val=${val//&/\\&}
    content=${content//"{{$key}}"/"$val"}
  done
  if [[ $content =~ \{\{[A-Z0-9_]+\}\} ]]; then
    log "ERROR: unresolved template placeholder ${BASH_REMATCH[0]} in $tmpl"
    return 1
  fi
  ( umask 077; printf '%s\n' "$content" >"$out" ) || return 1
  return 0
}

# ---------------------------------------------------------------------------
# root-only 日志与 token 脱敏
# ---------------------------------------------------------------------------

# 预创建 root:root 0600 日志（已存在则截断）。
prepare_priv_log() {
  local log=$1
  as_root timeout -k 5 10 sh -c 'umask 077; : > "$1"; chmod 600 "$1"' _ "$log"
}

# run_priv_logged <seconds> <root-only log> <command...>
# 以 root 运行命令并把 stdout/stderr 写入 root-only 日志；返回命令退出码。
# 用于 kubeadm init / join（--skip-token-print 或 join --config，日志不应含 token）。
run_priv_logged() {
  local secs=$1 log=$2
  shift 2
  prepare_priv_log "$log" || return 1
  local rc=0
  set +e
  if (( EUID == 0 )); then
    timeout --foreground -k 10 "$secs" "$@" </dev/null 2>&1 | tee "$log" >/dev/null
    rc=${PIPESTATUS[0]}
  else
    sudo -n timeout --foreground -k 10 "$secs" "$@" </dev/null 2>&1 | sudo -n tee "$log" >/dev/null
    rc=${PIPESTATUS[0]}
  fi
  set -e
  return "$rc"
}

# 复制 root-only 日志到用户可读的脱敏副本（token 模式替换为 <redacted-token>）。
redact_priv_log() {
  local src=$1 dst=$2
  as_root timeout -k 5 10 test -s "$src" || return 0
  ( umask 022; as_root timeout -k 5 15 cat "$src" 2>/dev/null | sed -E "$TOKEN_REDACT_SED" >"$dst" ) 2>/dev/null || true
  chmod 644 "$dst" 2>/dev/null || true
  return 0
}

# 把用户可读文件的末尾若干行（脱敏后）打到控制台/run log。
show_file_tail() {
  local file=$1 n=${2:-5}
  [[ -n $file && -r $file ]] || return 0
  timeout --foreground -k 10 5 tail -n 20 "$file" 2>/dev/null | sed -E "$TOKEN_REDACT_SED" | tail -n "$n" \
    | while IFS= read -r line; do log "  | $line"; done
  return 0
}

# 把 root-only 日志的末尾若干行（脱敏后）打到控制台/run log，用于失败即时提示。
show_priv_log_tail() {
  local file=$1 n=${2:-5}
  [[ -n $file ]] || return 0
  as_root timeout -k 5 10 test -s "$file" || return 0
  as_root timeout -k 5 10 tail -n 30 "$file" 2>/dev/null | sed -E "$TOKEN_REDACT_SED" | tail -n "$n" \
    | while IFS= read -r line; do log "  | $line"; done
  return 0
}

# ---------------------------------------------------------------------------
# 诊断与摘要
# ---------------------------------------------------------------------------

DIAG_OUT=""
DIAG_TIMEOUT=${DIAG_TIMEOUT:-10}

diag_header() {
  printf '\n### %s\n' "$1" >>"$DIAG_OUT"
}

diag_user() {
  local title=$1
  shift
  {
    printf '\n### %s\n$ %s\n' "$title" "$*"
    timeout --foreground -k 10 "$DIAG_TIMEOUT" "$@" 2>&1 || printf '[rc=%s]\n' "$?"
  } >>"$DIAG_OUT"
}

diag_root() {
  local title=$1
  shift
  {
    printf '\n### %s\n$ sudo %s\n' "$title" "$*"
    if (( EUID == 0 )); then
      timeout --foreground -k 10 "$DIAG_TIMEOUT" "$@" 2>&1 || printf '[rc=%s]\n' "$?"
    else
      timeout --foreground -k 10 "$DIAG_TIMEOUT" sudo -n "$@" 2>&1 || printf '[rc=%s]\n' "$?"
    fi
  } >>"$DIAG_OUT"
}

diag_root_sh() {
  local title=$1 script=$2
  {
    printf '\n### %s\n' "$title"
    if (( EUID == 0 )); then
      timeout --foreground -k 10 "$DIAG_TIMEOUT" sh -c "$script" 2>&1 || printf '[rc=%s]\n' "$?"
    else
      timeout --foreground -k 10 "$DIAG_TIMEOUT" sudo -n sh -c "$script" 2>&1 || printf '[rc=%s]\n' "$?"
    fi
  } >>"$DIAG_OUT"
}

# 收集失败诊断到 ~/k8s-env-logs/diagnostics.txt。
# 注意：不要在这里读取 join 配置、kubeadm token list、kubeconfig 或 bootstrap-kubelet.conf；
# root-only 的 kubeadm init/join 日志只生成脱敏副本。
collect_diagnostics() {
  local had_e=0 out f base
  [[ $- == *e* ]] && had_e=1
  set +e
  out="$DIAG_DIR/diagnostics.txt"
  DIAG_OUT="$out"
  : >"$out" 2>/dev/null

  {
    printf '== k8s-env diagnostics ==\n'
    printf 'time: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"
    printf 'role: %s  environment: %s  hostname: %s  overlay_ip: %s\n' \
      "${ROLE:-?}" "${ENV_NAME:-?}" "${HOST_NAME:-?}" "${NODE_IP_ACTUAL:-?}"
    printf 'config: OVERLAY_SUBNET=%s MASTER_IP=%s JOIN_PORT=%s K8S_VERSION=%s IMAGE_REPO=%s KUBE_APT=%s\n' \
      "${OVERLAY_SUBNET:-?}" "${MASTER_IP:-}" "${JOIN_PORT:-?}" "${K8S_VERSION:-?}" "${IMAGE_REPO:-?}" "${KUBE_APT:-?}"
    printf 'repo: %s\n' "${REPO:-?}"
    printf 'diag dir: %s\n' "$DIAG_DIR"
  } >>"$out" 2>&1

  diag_user "uname" uname -a
  diag_user "os-release" cat /etc/os-release
  diag_user "ip addr" ip -4 -o addr show
  diag_user "ip route" ip route show
  diag_user "resolv.conf" cat /etc/resolv.conf
  diag_root "systemd-resolved resolv.conf" cat /run/systemd/resolve/resolv.conf
  diag_root "filesystem" sh -c 'df -h /; free -m'
  diag_root "kernel modules/sysctl" sh -c 'lsmod 2>/dev/null | grep -E "^(overlay|br_netfilter|vxlan) " || true; sysctl net.ipv4.ip_forward net.bridge.bridge-nf-call-iptables net.bridge.bridge-nf-call-ip6tables 2>&1 || true'
  diag_root "kubernetes dir" ls -la /etc/kubernetes
  diag_root "kubelet flags" cat /var/lib/kubelet/kubeadm-flags.env
  diag_root "kubelet pki" ls -la /var/lib/kubelet/pki
  diag_root "cni config" ls -la /etc/cni/net.d
  diag_root "flannel subnet.env" cat /run/flannel/subnet.env
  diag_root "flannel link" ip -d link show flannel.1
  diag_root "listeners" ss -ltnup
  diag_root "services" systemctl is-active containerd kubelet
  diag_root "containerd status" systemctl status containerd --no-pager -l -n 20
  diag_root "containerd journal" journalctl -u containerd --no-pager -n 120
  diag_root "kubelet status" systemctl status kubelet --no-pager -l -n 20
  diag_root "kubelet journal" journalctl -u kubelet --no-pager -n 200
  diag_root "crictl version" crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" version
  diag_root "crictl pods" crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" pods
  diag_root "crictl ps" crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" ps -a
  diag_root "crictl images" crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" images

  if [[ ${ROLE:-} == master ]] && command -v kubectl >/dev/null 2>&1 && [[ -r "$HOME/.kube/config" ]]; then
    diag_user "kubectl get nodes" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s get nodes -o wide
    diag_user "kubectl get pods" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s get pods -A -o wide
    diag_user "kubectl get events" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s get events -A --sort-by=.lastTimestamp
    diag_user "kubectl flannel logs" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s -n kube-flannel logs daemonset/kube-flannel --all-containers --tail=80
    diag_user "kubectl coredns logs" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s -n kube-system logs -l k8s-app=kube-dns --all-containers --tail=40
    diag_user "kubectl apiserver healthz" kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=8s get --raw=/healthz
  fi

  # kubeadm init/join 原始日志为 root-only；这里只生成 token 脱敏副本。
  for f in "$DIAG_DIR"/kubeadm-init.log "$DIAG_DIR"/kubeadm-join.attempt*.log; do
    [[ -f $f ]] || continue
    base=${f##*/}
    redact_priv_log "$f" "$DIAG_DIR/${base%.log}.redacted.log"
  done
  printf '\n### collected log files\n' >>"$out"
  ls -la "$DIAG_DIR" >>"$out" 2>&1 || true

  # 最后整体脱敏，防御 kubelet journal / events / logs 里意外出现 token 形态的内容。
  if sed -E "$TOKEN_REDACT_SED" "$out" >"$out.tmp" 2>/dev/null; then
    mv -f "$out.tmp" "$out" 2>/dev/null || rm -f "$out.tmp"
  else
    rm -f "$out.tmp" 2>/dev/null || true
  fi

  if (( had_e )); then set -e; fi
  return 0
}

# 成功摘要：~/k8s-env-logs/summary-<role>.txt（不含任何凭据）。
collect_success_summary() {
  local had_e=0 out
  [[ $- == *e* ]] && had_e=1
  set +e
  out="$DIAG_DIR/summary-${ROLE:-unknown}.txt"
  {
    printf '== k8s-env summary ==\n'
    printf 'time: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"
    printf 'role: %s  environment: %s  hostname: %s  overlay_ip: %s\n' \
      "${ROLE:-?}" "${ENV_NAME:-?}" "${HOST_NAME:-?}" "${NODE_IP_ACTUAL:-?}"
    printf 'kubernetes: %s  imageRepository: %s  kubeadm: %s\n' \
      "${K8S_EFFECTIVE:-?}" "${IMAGE_REPO:-?}" "$(timeout -k 5 10 kubeadm version -o short 2>/dev/null || echo '?')"
    printf '\n--- services ---\n'
    as_root timeout -k 5 10 systemctl is-active containerd kubelet
    as_root timeout -k 5 10 systemctl is-enabled containerd kubelet
    printf '\n--- crictl version ---\n'
    as_root timeout -k 5 15 crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" version
    printf '\n--- kubelet flags ---\n'
    as_root timeout -k 5 10 cat /var/lib/kubelet/kubeadm-flags.env
    printf '\n--- flannel subnet.env ---\n'
    # worker 注册时 Flannel 可能仍在拉镜像。显式处理缺失以免触发 ERR trap。
    if ! as_root timeout -k 5 10 cat /run/flannel/subnet.env 2>/dev/null; then
      printf '%s\n' 'Flannel subnet.env not available at summary time'
    fi
    printf '\n--- ip addr ---\n'
    ip -4 -o addr show
  } >"$out" 2>&1
  if [[ ${ROLE:-} == master ]]; then
    {
      printf '\n--- kubectl get nodes -o wide ---\n'
      timeout --foreground -k 10 20 kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=10s get nodes -o wide
      printf '\n--- kubectl -n kube-system get pods -o wide ---\n'
      timeout --foreground -k 10 20 kubectl --kubeconfig "$HOME/.kube/config" --request-timeout=10s -n kube-system get pods -o wide
    } >>"$out" 2>&1
  fi
  if sed -E "$TOKEN_REDACT_SED" "$out" >"$out.tmp" 2>/dev/null; then
    mv -f "$out.tmp" "$out" 2>/dev/null || rm -f "$out.tmp"
  else
    rm -f "$out.tmp" 2>/dev/null || true
  fi
  if (( had_e )); then set -e; fi
  log "summary: $out"
  return 0
}
