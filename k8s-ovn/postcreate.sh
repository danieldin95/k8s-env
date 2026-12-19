#!/usr/bin/env bash
# k8s + OVS + OVN profile 入口。
#
#   project.postCreate = "bash k8s-ovn/postcreate.sh"
#
# 两个成员都执行：
#   1. VM 内 apt 安装 openvswitch-switch，启动 OVS，建 br-int（OVS 在 VM 内，不在 Pod 内）
#   2. 调用现有 k8s/postcreate.sh 建 1 master + 1 worker 的 k8s（Flannel CNI）
#   3. master 把 OpenStack-Helm ovn chart 的渲染清单 kubectl apply 到 k8s，
#      OVN 的 NB/SB/northd/ovn-controller 全部以 Pod 运行；等待 Ready 且 chassis 注册完成
#   4. 每个成员只输出一次 automation_RESULT rc=0
#
# 边界：OVN 不是 k8s CNI；Flannel 继续负责 Pod/Service 网络，OVN 仅作为独立部署在 k8s 上的
# 网络控制面/转发组件。OVN 镜像来自 OpenStack 社区（OpenStack-Helm / Airship），不是 Kube-OVN。
#
# 约定：脚本以模板登录用户（ubuntu，sudo NOPASSWD）运行；HOME 必须是非 root 绝对路径。
set -Eeuo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
BASE="$REPO/k8s"
cd "$REPO"

for _f in "$BASE/config.env" "$BASE/lib.sh" "$BASE/postcreate.sh" \
  "$HERE/config.env" "$HERE/manifests/ovn.yaml" "$BASE/k8s_env.py"; do
  if [[ ! -f $_f ]]; then
    printf '== k8s-ovn: ERROR: missing required file: %s\n' "$_f" >&2
    exit 1
  fi
done

if [[ -z ${HOME:-} || $HOME != /* || $HOME == / ]]; then
  printf '== k8s-ovn: ERROR: HOME must be a non-root absolute path (got %s)\n' "${HOME:-<unset>}" >&2
  exit 1
fi

# 先读基础 k8s 配置（成员名、超时等），再用本 profile 覆盖 OVERLAY_SUBNET 等参数。
# shellcheck source=../k8s/config.env
source "$BASE/config.env"
# shellcheck source=config.env
source "$HERE/config.env"
# shellcheck source=../k8s/lib.sh
source "$BASE/lib.sh"

DIAG_DIR="$HOME/k8s-ovn-logs"
RUN_LOG="$DIAG_DIR/run.log"
OVS_APT_LOG="$DIAG_DIR/apt-ovs.log"

# 本 profile 的日志前缀；base lib 的 die() 会调用这里的 log。
log() {
  local ts msg
  ts=$(date -u +%H:%M:%S 2>/dev/null || true)
  msg="== k8s-ovn: $*"
  printf '%s\n' "$msg" >&2
  if [[ -n ${RUN_LOG:-} ]]; then
    printf '%s %s\n' "$ts" "$msg" >>"$RUN_LOG" 2>/dev/null || true
  fi
}

on_exit() {
  local rc=$?
  trap - EXIT INT TERM
  set +e
  if (( rc != 0 )); then
    log "FAILED (rc=$rc); logs: $DIAG_DIR (base k8s logs: $HOME/k8s-env-logs)"
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

validate_ovn_config() {
  local name value
  need_cmd python3
  need_cmd timeout
  for name in OVN_NAMESPACE OVN_BRIDGE OVN_EXTERNAL_BRIDGE OVN_MANIFESTS OVN_CONTROLLER_DAEMONSET \
    OVN_EXPECTED_CHASSIS OVN_ROLLOUT_TIMEOUT_SECONDS OVN_CHASSIS_WAIT_SECONDS \
    OVS_APT_PACKAGE OVERLAY_SUBNET OVERLAY_MTU; do
    value=${!name:-}
    [[ -n $value ]] || die "config.env: $name must not be empty"
  done
  [[ $OVN_NAMESPACE =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "config.env: invalid OVN_NAMESPACE='$OVN_NAMESPACE'"
  [[ $OVN_CONTROLLER_DAEMONSET =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "config.env: invalid OVN_CONTROLLER_DAEMONSET"
  [[ $OVN_EXPECTED_CHASSIS =~ ^[0-9]+$ ]] && (( OVN_EXPECTED_CHASSIS >= 1 )) \
    || die "config.env: OVN_EXPECTED_CHASSIS must be a positive integer"
  [[ $OVN_ROLLOUT_TIMEOUT_SECONDS =~ ^[0-9]+$ ]] && (( OVN_ROLLOUT_TIMEOUT_SECONDS >= 60 )) \
    || die "config.env: OVN_ROLLOUT_TIMEOUT_SECONDS must be >= 60"
  [[ $OVN_CHASSIS_WAIT_SECONDS =~ ^[0-9]+$ ]] && (( OVN_CHASSIS_WAIT_SECONDS >= 30 )) \
    || die "config.env: OVN_CHASSIS_WAIT_SECONDS must be >= 30"
  [[ $OVN_MANIFESTS != /* ]] || die "config.env: OVN_MANIFESTS must be relative to the repo root"
  [[ -f $REPO/$OVN_MANIFESTS ]] || die "OVN manifest not found: $REPO/$OVN_MANIFESTS"
}

configure_apt_mirror() {
  local f
  if [[ -z ${UBUNTU_MIRROR:-} ]]; then
    log "UBUNTU_MIRROR empty; keeping the image's apt sources"
    return 0
  fi
  for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do
    as_root test -f "$f" || continue
    as_root timeout --foreground -k 5 10 sh -c 'cp -p "$1" "$2"' _ "$f" "$DIAG_DIR/$(basename "$f").bak" || true
    # 只改 Ubuntu 官方 archive/security 源；其它第三方源保持不动。
    as_root timeout --foreground -k 5 15 sed -i -E \
      "s#https?://(archive|security)\\.ubuntu\\.com/ubuntu#${UBUNTU_MIRROR}#g" "$f" \
      || die "cannot rewrite apt source $f"
  done
  log "apt mirror: $UBUNTU_MIRROR (OVS 与基础 k8s 的 apt 都走它)"
}

ovs_ready() {
  as_root timeout --foreground -k 5 10 ovs-vsctl show >/dev/null 2>&1
}

install_ovs() {
  local rc=0 sid
  log "installing OVS in VM: apt package $OVS_APT_PACKAGE"
  : >"$OVS_APT_LOG" 2>/dev/null || true

  as_root env DEBIAN_FRONTEND=noninteractive timeout --foreground -k 10 300 \
    apt-get -o Acquire::Retries=3 update >>"$OVS_APT_LOG" 2>&1 || rc=$?
  if (( rc != 0 )); then
    tail -20 "$OVS_APT_LOG" >&2 || true
    die "apt-get update failed (OVS); see $OVS_APT_LOG"
  fi

  rc=0
  as_root env DEBIAN_FRONTEND=noninteractive timeout --foreground -k 10 900 \
    apt-get install -y --no-install-recommends "$OVS_APT_PACKAGE" >>"$OVS_APT_LOG" 2>&1 || rc=$?
  if (( rc != 0 )); then
    tail -30 "$OVS_APT_LOG" >&2 || true
    die "apt-get install $OVS_APT_PACKAGE failed; see $OVS_APT_LOG"
  fi

  # 包安装通常会启动 OVS；这里显式保证服务 enabled，并在需要时拉起来。
  as_root systemctl enable openvswitch-switch >>"$OVS_APT_LOG" 2>&1 || true
  as_root systemctl start openvswitch-switch >>"$OVS_APT_LOG" 2>&1 || true
  if ! wait_for 90 2 ovs_ready; then
    as_root systemctl start ovsdb-server ovs-vswitchd >>"$OVS_APT_LOG" 2>&1 || true
    if ! wait_for 120 2 ovs_ready; then
      tail -30 "$OVS_APT_LOG" >&2 || true
      die "OVS did not become ready in VM (ovs-vsctl show failed); see $OVS_APT_LOG"
    fi
  fi

  # ovn-controller 需要 OVS system-id；Ubuntu 包通常会生成，缺失时补一个。
  sid=$(as_root timeout --foreground -k 5 10 ovs-vsctl --if-exists get Open_vSwitch . external_ids:system-id 2>/dev/null | tr -d '"' || true)
  if [[ -z $sid ]]; then
    sid=$(as_root timeout --foreground -k 5 10 cat /etc/openvswitch/system-id.conf 2>/dev/null | tr -d '[:space:]' || true)
    if [[ -z $sid ]]; then
      sid=$(python3 -c 'import uuid; print(uuid.uuid4())')
      as_root timeout --foreground -k 5 10 sh -c 'umask 077; printf "%s\n" "$1" > /etc/openvswitch/system-id.conf' _ "$sid" || true
    fi
    as_root timeout --foreground -k 5 10 ovs-vsctl set Open_vSwitch . external_ids:system-id="$sid" \
      || die "cannot set OVS system-id"
  fi

  # OVN 集成桥；ovn-controller 需要它。OVS 只在该 VM 内，不在 Pod 内。
  # 不要在桥上固定 OpenFlow13：OVN 24.03 的 controller 协商 OpenFlow 1.5，
  # 固定 1.3 会报 br-int.mgmt "peer supports version 0x04" 且永远不 Ready
  # （2026-12-19 在 254 实测）。清空协议，让 ovn-controller 自行协商。
  as_root timeout --foreground -k 5 15 ovs-vsctl --may-exist add-br "$OVN_BRIDGE" \
    >>"$OVS_APT_LOG" 2>&1 \
    || die "cannot create OVS bridge $OVN_BRIDGE"
  as_root timeout --foreground -k 5 15 ovs-vsctl clear bridge "$OVN_BRIDGE" protocols \
    >>"$OVS_APT_LOG" 2>&1 \
    || die "cannot clear OpenFlow protocols on OVS bridge $OVN_BRIDGE"
  # chart 默认 ovn-bridge-mappings=external:br-ex；建一个空 br-ex 免得 controller
  # 每 5 秒告警 "Bridge 'br-ex' not found for network 'external'"（非致命）。
  as_root timeout --foreground -k 5 15 ovs-vsctl --may-exist add-br "$OVN_EXTERNAL_BRIDGE" \
    >>"$OVS_APT_LOG" 2>&1 \
    || die "cannot create OVS bridge $OVN_EXTERNAL_BRIDGE"
  as_root timeout --foreground -k 5 10 ovs-vsctl show >"$DIAG_DIR/ovs-vsctl-show.txt" 2>&1 || true
  log "OVS ready: version=$(as_root timeout -k 5 5 ovs-vsctl --version | head -n 1), bridge=$OVN_BRIDGE, system-id=${sid:-existing}"
}

# 继续复用 k8s profile 的完整引导；结果行延后到本脚本最后统一输出。
run_base_k8s() {
  log "running base k8s bootstrap (post-create result deferred)"
  export OVERLAY_SUBNET OVERLAY_MTU KUBE_APT \
    TIMEOUT_APT_INSTALL GLOBAL_BUDGET_SECONDS WAIT_JOIN_SECONDS WAIT_READY_SECONDS
  if ! K8S_BOOTSTRAP_DEFER_RESULT=1 \
    OVERLAY_SUBNET="$OVERLAY_SUBNET" OVERLAY_MTU="$OVERLAY_MTU" \
    KUBE_APT="$KUBE_APT" \
    TIMEOUT_APT_INSTALL="$TIMEOUT_APT_INSTALL" \
    GLOBAL_BUDGET_SECONDS="$GLOBAL_BUDGET_SECONDS" \
    WAIT_JOIN_SECONDS="$WAIT_JOIN_SECONDS" \
    WAIT_READY_SECONDS="$WAIT_READY_SECONDS" \
    bash "$BASE/postcreate.sh"; then
    die "base k8s bootstrap failed; see $HOME/k8s-env-logs"
  fi
}

kube() {
  timeout --foreground -k 5 120 kubectl "$@"
}

kube_long() {
  timeout --foreground -k 10 1800 kubectl "$@"
}

label_nodes() {
  local nodes node
  nodes=$(kube get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}') \
    || die "cannot list k8s nodes"
  [[ -n $nodes ]] || die "no k8s nodes found"
  while IFS= read -r node; do
    [[ -n $node ]] || continue
    kube label node "$node" openstack-network-node=enabled openvswitch=enabled --overwrite \
      >>"$RUN_LOG" 2>&1 || die "cannot label node $node (OVN node selectors)"
  done <<<"$nodes"
  log "labelled nodes for OVN: $(printf '%s' "$nodes" | tr '\n' ' ')"
}

apply_ovn_manifests() {
  local manifest="$REPO/$OVN_MANIFESTS"
  kube create namespace "$OVN_NAMESPACE" --dry-run=client -o yaml 2>>"$RUN_LOG" \
    | kube apply -f - >>"$RUN_LOG" 2>&1 || die "cannot ensure namespace $OVN_NAMESPACE"
  kube -n "$OVN_NAMESPACE" apply -f "$manifest" >>"$RUN_LOG" 2>&1 || {
    tail -30 "$RUN_LOG" >&2 || true
    die "kubectl apply $OVN_MANIFESTS failed; see $RUN_LOG"
  }
  log "applied OVN manifests from $OVN_MANIFESTS (OpenStack-Helm ovn chart render)"
}

wait_ovn_rollout() {
  local t=$OVN_ROLLOUT_TIMEOUT_SECONDS
  log "waiting OVN control plane rollout (timeout ${t}s)"
  kube_long -n "$OVN_NAMESPACE" rollout status statefulset/ovn-ovsdb-nb --timeout="${t}s" >>"$RUN_LOG" 2>&1 || return 1
  kube_long -n "$OVN_NAMESPACE" rollout status statefulset/ovn-ovsdb-sb --timeout="${t}s" >>"$RUN_LOG" 2>&1 || return 1
  kube_long -n "$OVN_NAMESPACE" rollout status deployment/ovn-northd --timeout="${t}s" >>"$RUN_LOG" 2>&1 || return 1
  kube_long -n "$OVN_NAMESPACE" rollout status "daemonset/$OVN_CONTROLLER_DAEMONSET" --timeout="${t}s" >>"$RUN_LOG" 2>&1 || return 1
  return 0
}

controller_pod() {
  kube -n "$OVN_NAMESPACE" get pods -l component=ovn-controller \
    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true
}

ovn_sb_show() {
  local pod=$1
  kube -n "$OVN_NAMESPACE" exec "$pod" -- ovn-sbctl \
    --db="tcp:ovn-ovsdb-sb.$OVN_NAMESPACE.svc.cluster.local:6642" show 2>/dev/null || true
}

wait_ovn_chassis() {
  local deadline=$((SECONDS + OVN_CHASSIS_WAIT_SECONDS)) attempt=0 out count pod
  while (( SECONDS < deadline )); do
    attempt=$((attempt + 1))
    pod=$(controller_pod)
    out=""
    if [[ -n $pod ]]; then
      out=$(ovn_sb_show "$pod")
    fi
    count=$(printf '%s\n' "$out" | grep -c '^Chassis ' || true)
    if (( count >= OVN_EXPECTED_CHASSIS )); then
      log "OVN chassis registered: $count/$OVN_EXPECTED_CHASSIS"
      printf '%s\n' "$out" >"$DIAG_DIR/ovn-sbctl-show.txt" 2>/dev/null || true
      return 0
    fi
    if (( attempt % 6 == 1 )); then
      log "waiting for OVN chassis: $count/$OVN_EXPECTED_CHASSIS (attempt $attempt)"
    fi
    sleep 5
  done
  return 1
}

dump_ovn_status() {
  {
    echo "### kubectl get pods -n $OVN_NAMESPACE -o wide"
    kube -n "$OVN_NAMESPACE" get pods -o wide 2>&1 || true
    echo
    echo "### recent events"
    kube -n "$OVN_NAMESPACE" get events --sort-by=.lastTimestamp 2>&1 | tail -n 40 || true
    echo
    echo "### ovs-vsctl show (VM)"
    as_root timeout --foreground -k 5 10 ovs-vsctl show 2>&1 || true
  } >"$DIAG_DIR/ovn-diagnostics.txt" 2>&1 || true
}

deploy_ovn() {
  label_nodes
  apply_ovn_manifests
  if ! wait_ovn_rollout; then
    dump_ovn_status
    die "OVN pods did not become Ready; see $DIAG_DIR/ovn-diagnostics.txt and $RUN_LOG"
  fi
  if ! wait_ovn_chassis; then
    dump_ovn_status
    die "OVN chassis did not register ($OVN_EXPECTED_CHASSIS expected); see $DIAG_DIR/ovn-diagnostics.txt"
  fi
  kube -n "$OVN_NAMESPACE" get pods -o wide >>"$RUN_LOG" 2>&1 || true
  log "OVN deployed: namespace=$OVN_NAMESPACE (NB/SB/northd/ovn-controller)"
}

main() {
  local host role env_name
  validate_ovn_config
  mkdir -p -- "$DIAG_DIR" || { printf '== k8s-ovn: ERROR: cannot create %s\n' "$DIAG_DIR" >&2; exit 1; }
  chmod 700 "$DIAG_DIR" 2>/dev/null || true
  : >"$RUN_LOG" 2>/dev/null || true
  : >"$OVS_APT_LOG" 2>/dev/null || true

  host=$(hostname) || die "hostname command failed"
  role=$(detect_role) || die "hostname '$host' must end with -${MASTER_MEMBER} or -${WORKER_MEMBER}"
  env_name=$(environment_name) || die "cannot derive environment name from hostname '$host'"
  log "start: profile=k8s-ovn role=$role environment=$env_name host=$host"

  configure_apt_mirror
  install_ovs
  run_base_k8s

  if [[ $role == master ]]; then
    deploy_ovn
  else
    log "worker: OVS installed and joined k8s; OVN controller on this node is managed by the master step"
  fi

  log "done: role=$role host=$host"
  result_ok
}

main "$@"
