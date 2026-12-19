#!/usr/bin/env bash
# k8s-env 公共主机准备（master/worker 相同、幂等）；由 postcreate.sh 在加载 lib.sh 之后加载。
#
# 依赖调用方设置：ROLE/ENV_NAME/HOST_NAME/NODE_IP_ACTUAL/DIAG_DIR/WORK_DIR/APT_LOG/RUN_LOG/PY/
#                   DEADLINE_GLOBAL 以及 config.env 参数。
# 产出全局量：K8S_EFFECTIVE、PAUSE_IMAGE、KUBELET_RESOLV_CONF_EFFECTIVE。

# ---------------------------------------------------------------------------
# 基础检查
# ---------------------------------------------------------------------------

ensure_hostname_in_hosts() {
  if grep -qw -- "$HOST_NAME" /etc/hosts 2>/dev/null; then
    return 0
  fi
  log "adding $HOST_NAME to /etc/hosts"
  printf '127.0.1.1 %s\n' "$HOST_NAME" | as_root tee -a /etc/hosts >/dev/null || die "cannot append $HOST_NAME to /etc/hosts"
}

host_basics() {
  local cg
  if (( EUID != 0 )); then
    sudo -n true 2>/dev/null || die "sudo -n failed for $(id -un); passwordless sudo is required"
  fi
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
  need_cmd tee
  [[ -n ${PY:-} && -f $PY ]] || die "python helper not found: ${PY:-<unset>}"
  [[ -d ${REPO:-} ]] || die "repo directory not found: ${REPO:-<unset>}"

  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
  fi
  [[ ${ID:-} == ubuntu ]] || die "unsupported distro '${ID:-unknown}': expected Ubuntu 24.04"
  case "${VERSION_ID:-}" in
    22.04|24.04) ;;
    *) log "WARN: tested on Ubuntu 24.04; found ${PRETTY_NAME:-${VERSION_ID:-unknown}}" ;;
  esac

  cg=$(stat -fc %T /sys/fs/cgroup 2>/dev/null || true)
  [[ $cg == cgroup2fs ]] || die "cgroup v2 (cgroup2fs) is required; got '${cg:-unknown}' (do not switch to cgroup v1)"

  ensure_hostname_in_hosts
  log "host: user=$(id -un) hostname=$HOST_NAME os=${PRETTY_NAME:-${ID:-?}} kernel=$(uname -r) cgroup=$cg cpu=$(nproc) mem=$(awk '/^MemTotal:/{printf "%dMiB", $2/1024}' /proc/meminfo 2>/dev/null || echo '?')"
}

time_sync() {
  command -v timedatectl >/dev/null 2>&1 || return 0
  local state
  state=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)
  if [[ $state != yes ]]; then
    as_root timeout -k 5 20 systemctl enable --now systemd-timesyncd >/dev/null 2>&1 || true
    sleep 1
    state=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)
  fi
  log "time sync: NTPSynchronized=${state:-unknown}"
  return 0
}

# ---------------------------------------------------------------------------
# swap / 内核模块 / sysctl
# ---------------------------------------------------------------------------

disable_swap() {
  log "disabling swap"
  as_root timeout -k 5 60 swapoff -a >/dev/null 2>&1 || true
  if as_root timeout -k 5 10 swapon --show --noheadings 2>/dev/null | grep -q .; then
    die "swap is still active after swapoff -a"
  fi
  if as_root test -f /etc/fstab; then
    as_root timeout -k 5 20 sed -ri 's/^([[:space:]]*[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+swap[[:space:]].*)$/# \1/' /etc/fstab \
      || die "failed to comment swap entries in /etc/fstab"
  fi
  if as_root grep -Eq '^[[:space:]]*[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+swap[[:space:]]' /etc/fstab 2>/dev/null; then
    die "an active swap entry remains in /etc/fstab"
  fi
}

load_modules() {
  log "loading kernel modules: overlay br_netfilter vxlan"
  printf '%s\n' 'overlay' 'br_netfilter' 'vxlan' >"$WORK_DIR/modules.conf"
  as_root timeout -k 5 20 install -d -m 0755 /etc/modules-load.d || die "cannot create /etc/modules-load.d"
  as_root timeout -k 5 20 install -m 0644 -o root -g root "$WORK_DIR/modules.conf" /etc/modules-load.d/k8s.conf \
    || die "cannot write /etc/modules-load.d/k8s.conf"
  local module
  for module in overlay br_netfilter vxlan; do
    as_root timeout -k 5 30 modprobe "$module" >>"$RUN_LOG" 2>&1 || die "modprobe $module failed"
  done
  as_root timeout -k 5 10 test -e /proc/sys/net/bridge/bridge-nf-call-iptables \
    || die "br_netfilter is not active (/proc/sys/net/bridge/bridge-nf-call-iptables missing)"
}

apply_sysctl() {
  log "applying sysctl: ip_forward, bridge-nf-call-iptables/ip6tables"
  cat >"$WORK_DIR/99-k8s-env.conf" <<'EOF'
net.ipv4.ip_forward = 1
net.bridge.bridge-nf-call-iptables = 1
net.bridge.bridge-nf-call-ip6tables = 1
EOF
  as_root timeout -k 5 20 install -m 0644 -o root -g root "$WORK_DIR/99-k8s-env.conf" /etc/sysctl.d/99-k8s-env.conf \
    || die "cannot write /etc/sysctl.d/99-k8s-env.conf"
  as_root timeout -k 5 60 sysctl -p /etc/sysctl.d/99-k8s-env.conf >>"$RUN_LOG" 2>&1 || die "sysctl -p failed"
  local key value
  for key in net.ipv4.ip_forward net.bridge.bridge-nf-call-iptables net.bridge.bridge-nf-call-ip6tables; do
    value=$(as_root timeout -k 5 10 sysctl -n "$key" 2>/dev/null || true)
    [[ $value == 1 ]] || die "sysctl $key is '${value:-unset}' (expected 1)"
  done
}

# ---------------------------------------------------------------------------
# apt 包
# ---------------------------------------------------------------------------

apt_fail() {
  local what=$1 rc=$2
  log "ERROR: $what failed (rc=$rc)"
  timeout --foreground -k 10 5 tail -n 10 "$APT_LOG" 2>/dev/null | while IFS= read -r line; do
    log "  | $line"
  done
  die "$what failed (rc=$rc); full log: $APT_LOG"
}

apt_update() {
  local label=$1 secs rc=0
  secs=$(step_timeout "$TIMEOUT_APT_UPDATE" "$DEADLINE_GLOBAL")
  (( secs >= 10 )) || die "not enough global budget for apt-get update ($label); ${secs}s left"
  log "apt-get update ($label; timeout ${secs}s)"
  as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    timeout --foreground -k 10 "$secs" apt-get -o Acquire::Retries=2 -o DPkg::Lock::Timeout=120 update >>"$APT_LOG" 2>&1 || rc=$?
  (( rc == 0 )) || apt_fail "apt-get update ($label)" "$rc"
}

apt_install() {
  local label=$1
  shift
  local secs rc=0
  secs=$(step_timeout "$TIMEOUT_APT_INSTALL" "$DEADLINE_GLOBAL")
  (( secs >= 20 )) || die "not enough global budget for apt-get install ($label); ${secs}s left"
  log "apt-get install ($label; timeout ${secs}s)"
  as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    timeout --foreground -k 10 "$secs" apt-get install -y --no-install-recommends \
      -o DPkg::Lock::Timeout=120 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
      -o Acquire::Retries=2 "$@" >>"$APT_LOG" 2>&1 || rc=$?
  (( rc == 0 )) || apt_fail "apt-get install ($label)" "$rc"
}

add_k8s_repo() {
  local keyring=/etc/apt/keyrings/kubernetes-apt-keyring.gpg
  local key_url="${KUBE_APT_KEY:-${KUBE_APT%/}/Release.key}"
  local key_tmp="$WORK_DIR/kubernetes-release.key"
  as_root timeout -k 5 20 install -d -m 0755 /etc/apt/keyrings || die "cannot create /etc/apt/keyrings"
  if ! as_root test -s "$keyring"; then
    log "fetching kubernetes apt key: $key_url"
    if [[ $key_url == /* || $key_url == file://* ]]; then
      cp -- "${key_url#file://}" "$key_tmp" 2>"$WORK_DIR/apt-key.err" \
        || die "cannot read KUBE_APT_KEY source: $key_url"
    else
      timeout --foreground -k 10 90 curl -fsSL --retry 2 --connect-timeout 15 "$key_url" -o "$key_tmp" 2>"$WORK_DIR/apt-key.err" \
        || die "cannot download kubernetes apt key from $key_url (see $WORK_DIR/apt-key.err)"
    fi
    as_root timeout -k 5 30 gpg --dearmor --yes -o "$keyring" "$key_tmp" >/dev/null 2>"$WORK_DIR/apt-key.err" \
      || die "gpg --dearmor failed for $key_url (see $WORK_DIR/apt-key.err)"
    as_root timeout -k 5 10 chmod 0644 "$keyring" || true
  else
    log "kubernetes apt key already present: $keyring"
  fi
  printf 'deb [signed-by=%s] %s /\n' "$keyring" "$KUBE_APT" >"$WORK_DIR/kubernetes.list"
  as_root timeout -k 5 20 install -m 0644 -o root -g root "$WORK_DIR/kubernetes.list" /etc/apt/sources.list.d/kubernetes.list \
    || die "cannot write /etc/apt/sources.list.d/kubernetes.list"
  log "kubernetes apt repo: $KUBE_APT"
}

# 安装并固定 kubeadm/kubelet/kubectl/cri-tools，返回已安装的 kubeadm 版本并解析 pause 镜像。
resolve_versions_and_pause() {
  local out images err pause raw rc
  out=$(timeout --foreground -k 10 20 kubeadm version -o short 2>>"$RUN_LOG") || die "kubeadm version failed"
  out=$(printf '%s' "$out" | tr -d '[:space:]')
  [[ $out =~ ^v[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$ ]] || die "unexpected kubeadm version: '${out:-<empty>}'"
  K8S_EFFECTIVE=$out
  if [[ -n ${K8S_VERSION:-} && $K8S_VERSION != auto && $K8S_VERSION != "$K8S_EFFECTIVE" ]]; then
    log "WARN: configured K8S_VERSION=$K8S_VERSION differs from installed kubeadm $K8S_EFFECTIVE; using installed version"
  fi

  images="$DIAG_DIR/kubeadm-images.txt"
  err="$WORK_DIR/kubeadm-images.err"
  pause=""
  rc=0
  # --image-repository 由 kubeadm 的 AddImageMetaFlags 提供；同时写 kubernetesVersion 以避免联网查最新版。
  as_root timeout -k 5 40 kubeadm config images list --kubernetes-version "$K8S_EFFECTIVE" --image-repository "$IMAGE_REPO" \
    >"$images" 2>"$err" || rc=$?
  if (( rc == 0 )); then
    pause=$(grep -E '/pause:[^[:space:]]+$' "$images" 2>/dev/null | head -n 1 || true)
  fi
  if [[ -z $pause ]]; then
    # 兼容不支持 --image-repository 的旧 kubeadm：用默认仓库列表再替换前缀。
    local derr="$WORK_DIR/kubeadm-images-default.err"
    rc=0
    as_root timeout -k 5 40 kubeadm config images list --kubernetes-version "$K8S_EFFECTIVE" >"$images" 2>"$derr" || rc=$?
    if (( rc == 0 )); then
      raw=$(grep -E '/pause:[^[:space:]]+$' "$images" 2>/dev/null | head -n 1 || true)
      if [[ -n $raw ]]; then
        pause="${IMAGE_REPO}/${raw#*/}"
      fi
    fi
    if [[ -z $pause ]]; then
      show_file_tail "$derr" 4
      show_file_tail "$err" 4
      die "cannot determine pause image with 'kubeadm config images list' (see $images)"
    fi
  fi
  [[ $pause == "$IMAGE_REPO/pause:"* ]] || log "WARN: pause image '$pause' does not use IMAGE_REPO=$IMAGE_REPO"
  PAUSE_IMAGE=$pause
  log "kubernetes: kubeadm=$K8S_EFFECTIVE imageRepository=$IMAGE_REPO pause=$PAUSE_IMAGE"
}

# ---------------------------------------------------------------------------
# containerd / crictl / ufw
# ---------------------------------------------------------------------------

configure_containerd() {
  local cfg=/etc/containerd/config.toml
  local tmp="$WORK_DIR/containerd-config.toml"
  local source_desc="default" rc=0
  need_cmd containerd
  as_root timeout -k 5 20 install -d -m 0755 /etc/containerd || die "cannot create /etc/containerd"
  log "containerd: $(timeout -k 5 10 containerd --version 2>/dev/null | head -n 1 || true)"

  if as_root test -s "$cfg" && as_root grep -Eq 'io\.containerd\.(cri\.v1|grpc\.v1\.cri)' "$cfg" 2>/dev/null; then
    as_root timeout -k 5 20 cat "$cfg" >"$tmp" || die "cannot read $cfg"
    as_root timeout -k 5 20 cat "$cfg" >"$DIAG_DIR/containerd-config.before.toml" 2>/dev/null || true
    source_desc="existing+patch"
  else
    if as_root test -s "$cfg"; then
      as_root timeout -k 5 20 cat "$cfg" >"$DIAG_DIR/containerd-config.before.toml" 2>/dev/null || true
      log "containerd: existing config lacks CRI plugin sections; regenerating from 'containerd config default'"
    fi
    as_root timeout -k 5 40 containerd config default >"$tmp" 2>"$WORK_DIR/containerd-default.err" || rc=$?
    if (( rc != 0 )) || [[ ! -s $tmp ]]; then
      show_file_tail "$WORK_DIR/containerd-default.err" 4
      die "containerd config default failed (rc=$rc)"
    fi
  fi

  local patch_out
  patch_out=$(python3 "$PY" containerd-patch --config "$tmp" --sandbox "$PAUSE_IMAGE" 2>>"$RUN_LOG") \
    || die "failed to patch containerd config (see $RUN_LOG)"
  log "$patch_out"
  as_root timeout -k 5 20 install -m 0644 -o root -g root "$tmp" "$cfg" || die "cannot install $cfg"
  log "containerd config: $source_desc -> $cfg (backup: $DIAG_DIR/containerd-config.before.toml)"

  as_root timeout -k 5 60 systemctl enable containerd >>"$RUN_LOG" 2>&1 || die "failed to enable containerd"
  as_root timeout -k 5 60 systemctl restart containerd >>"$RUN_LOG" 2>&1 || die "failed to restart containerd"

  local deadline=$((SECONDS + 45)) crictl_ok=0
  while (( SECONDS < deadline )); do
    if as_root timeout -k 5 10 systemctl is-active --quiet containerd 2>/dev/null \
      && as_root timeout -k 5 15 crictl --runtime-endpoint "$CRI_SOCKET" --image-endpoint "$CRI_SOCKET" version \
        >"$WORK_DIR/crictl-version.out" 2>"$WORK_DIR/crictl-version.err"; then
      crictl_ok=1
      break
    fi
    sleep 1
  done
  if (( crictl_ok == 0 )); then
    show_file_tail "$WORK_DIR/crictl-version.err" 4
    die "containerd/cri-tools not ready after restart (socket $CRI_SOCKET; see $DIAG_DIR)"
  fi
  as_root timeout -k 5 10 test -S /run/containerd/containerd.sock || die "containerd socket /run/containerd/containerd.sock not found"
  log "containerd ready: $(tr '\n' ' ' <"$WORK_DIR/crictl-version.out" 2>/dev/null | sed 's/  */ /g' | cut -c1-160)"
}

configure_crictl() {
  printf 'runtime-endpoint: "%s"\nimage-endpoint: "%s"\ntimeout: 10\n' "$CRI_SOCKET" "$CRI_SOCKET" >"$WORK_DIR/crictl.yaml"
  as_root timeout -k 5 20 install -m 0644 -o root -g root "$WORK_DIR/crictl.yaml" /etc/crictl.yaml \
    || die "cannot write /etc/crictl.yaml"
}

# 云镜像默认 ufw inactive；若已启用，只放行 overlay 段内的 k8s/rendezvous 端口。
configure_ufw() {
  command -v ufw >/dev/null 2>&1 || return 0
  local state rule port proto
  state=$(as_root timeout -k 5 10 ufw status 2>/dev/null | head -n 1 || true)
  case "$state" in
    *inactive*)
      log "ufw: inactive (no rules added)"
      return 0
      ;;
    *active*)
      ;;
    *)
      log "ufw: status unknown ('${state:-}'); not touching firewall"
      return 0
      ;;
  esac
  log "ufw: active; allowing k8s ports from $OVERLAY_SUBNET"
  for rule in 6443/tcp 10250/tcp 10256/tcp 8472/udp "$JOIN_PORT/tcp"; do
    port=${rule%/*}
    proto=${rule#*/}
    as_root timeout -k 5 15 ufw allow from "$OVERLAY_SUBNET" to any port "$port" proto "$proto" >>"$RUN_LOG" 2>&1 \
      || log "WARN: ufw allow $rule failed"
  done
}

# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

prepare_host() {
  host_basics
  time_sync
  disable_swap
  load_modules
  apply_sysctl

  apt_update "ubuntu archive"
  apt_install "base packages" \
    apt-transport-https ca-certificates curl gnupg containerd conntrack iptables iproute2 \
    ethtool socat openssl python3
  add_k8s_repo
  apt_update "kubernetes repo"

  if [[ -n ${K8S_VERSION:-} && $K8S_VERSION != auto ]]; then
    [[ -n ${K8S_PKG_SUFFIX:-} ]] || die "K8S_PKG_SUFFIX is required when K8S_VERSION is pinned"
    local pkgver="${K8S_VERSION#v}-${K8S_PKG_SUFFIX}"
    apt_install "kubernetes $K8S_VERSION" "kubeadm=$pkgver" "kubelet=$pkgver" "kubectl=$pkgver" "cri-tools=$pkgver"
  else
    apt_install "kubernetes latest from repo" kubeadm kubelet kubectl cri-tools
  fi
  if ! as_root timeout -k 5 30 apt-mark hold kubelet kubeadm kubectl cri-tools >>"$RUN_LOG" 2>&1; then
    log "WARN: apt-mark hold failed; continuing"
  fi
  as_root timeout -k 5 60 systemctl enable kubelet >>"$RUN_LOG" 2>&1 || die "failed to enable kubelet"

  resolve_versions_and_pause
  configure_containerd
  configure_crictl
  configure_ufw
  log "host prep done"
}

# 从 `ip -4 -o addr show` 选出 OVERLAY_SUBNET 内地址（NODE_IP 可显式指定）；设置 NODE_IP_ACTUAL。
wait_for_overlay_ip() {
  local deadline=$((SECONDS + WAIT_NETWORK_SECONDS)) out rc err="$WORK_DIR/overlay-ip.err" announced=0
  need_cmd ip
  (( deadline > DEADLINE_GLOBAL )) && deadline=$DEADLINE_GLOBAL
  while :; do
    if [[ -n ${NODE_IP:-} ]]; then
      out=$(ip -4 -o addr show 2>/dev/null | python3 "$PY" overlay-ip --subnet "$OVERLAY_SUBNET" --pin "$NODE_IP" 2>"$err") && rc=0 || rc=$?
    else
      out=$(ip -4 -o addr show 2>/dev/null | python3 "$PY" overlay-ip --subnet "$OVERLAY_SUBNET" 2>"$err") && rc=0 || rc=$?
    fi
    if (( rc == 0 )); then
      NODE_IP_ACTUAL=$out
      log "overlay ip: $NODE_IP_ACTUAL (subnet $OVERLAY_SUBNET)"
      return 0
    fi
    if (( rc == 2 )); then
      log "ERROR: $(tr '\n' ' ' <"$err")"
      die "multiple IPv4 addresses in $OVERLAY_SUBNET; set NODE_IP or fix the overlay configuration"
    fi
    if (( SECONDS >= deadline )); then
      show_file_tail "$err" 2
      die "no usable IPv4 address in $OVERLAY_SUBNET${NODE_IP:+ (NODE_IP=$NODE_IP)} within ${WAIT_NETWORK_SECONDS}s; check the ENV private VXLAN/network-config"
    fi
    if (( announced == 0 )); then
      log "waiting for overlay IP in $OVERLAY_SUBNET..."
      announced=1
    fi
    sleep 2
  done
}

# 依 /etc/resolv.conf 是否为 systemd-resolved stub 计算 KubeletConfiguration.resolvConf。
# 设置 KUBELET_RESOLV_CONF_EFFECTIVE（空 = 不写 resolvConf）。
resolve_kubelet_resolv_conf() {
  KUBELET_RESOLV_CONF_EFFECTIVE=""
  if [[ -n ${KUBELET_RESOLV_CONF:-} ]]; then
    if [[ $KUBELET_RESOLV_CONF == none ]]; then
      log "kubelet resolvConf: disabled (KUBELET_RESOLV_CONF=none)"
      return 0
    fi
    as_root timeout -k 5 10 test -r "$KUBELET_RESOLV_CONF" || die "KUBELET_RESOLV_CONF=$KUBELET_RESOLV_CONF is not readable"
    KUBELET_RESOLV_CONF_EFFECTIVE=$KUBELET_RESOLV_CONF
    log "kubelet resolvConf: $KUBELET_RESOLV_CONF_EFFECTIVE (configured)"
    return 0
  fi
  if grep -Eq '^[[:space:]]*nameserver[[:space:]]+127\.0\.0\.53([[:space:]]|$)' /etc/resolv.conf 2>/dev/null; then
    if as_root timeout -k 5 10 test -r /run/systemd/resolve/resolv.conf 2>/dev/null \
      && ! as_root timeout -k 5 10 grep -Eq '^[[:space:]]*nameserver[[:space:]]+127\.0\.0\.53([[:space:]]|$)' /run/systemd/resolve/resolv.conf 2>/dev/null; then
      KUBELET_RESOLV_CONF_EFFECTIVE=/run/systemd/resolve/resolv.conf
      log "kubelet resolvConf: /run/systemd/resolve/resolv.conf (systemd-resolved stub detected)"
    else
      log "WARN: /etc/resolv.conf points to 127.0.0.53 but /run/systemd/resolve/resolv.conf is missing or also a stub; not setting resolvConf"
    fi
  else
    log "kubelet resolvConf: not set (/etc/resolv.conf is not a systemd-resolved stub)"
  fi
  return 0
}
