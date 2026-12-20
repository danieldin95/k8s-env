#!/usr/bin/env bash
# 离线回归。仅调用公共函数，不启动引导，也不访问真实的集群或凭据。
set -Eeuo pipefail
cd "$(dirname "$0")/.."
source k8s/lib.sh
PY=k8s/k8s_env.py
DIAG_DIR=$(mktemp -d)
trap 'rm -rf -- "$DIAG_DIR"' EXIT
RUN_LOG="$DIAG_DIR/run.log"
trap 'echo unexpected >>"$DIAG_DIR/errors"' ERR

# 模拟 kubeadm v1.38 的单条、多条和空输出，兼容列表封装。
entry() { printf '{"kind":"BootstrapToken","token":"%s.%016d"}' "$1" 0; }
one=$(entry abc123)
two=$(entry def456)
parse() { printf '%s' "$1" | python3 "$PY" token-ids; }
[[ $(parse "$one") == abc123 ]]
[[ $(parse "$one"$'\n'"$two"$'\n'"$one") == $'abc123\ndef456' ]]
[[ $(parse "[$one,$two]") == $'abc123\ndef456' ]]
[[ $(parse "{\"items\":[$one]}") == abc123 ]]
for empty in '' '[]' '{"items":[]}'; do
  ids=$(parse "$empty")
  [[ -z $ids ]]
done
for bad in '{}' 'null' '{"items":false}' '{"token":"bad"}' "$one{" "[$one,null]"; do
  if parse "$bad" >"$DIAG_DIR/ids" 2>>"$RUN_LOG"; then exit 1; fi
  [[ ! -s $DIAG_DIR/ids ]]
done

# 使用文件记录子 shell 中的模拟删除。失败的 list 与成功的空列表必须区分。
sleep() { :; }
as_root() {
  case "$*" in
    *"kubeadm token list "*)
      [[ $mode != failed ]] || return 1
      if [[ $mode == stale || ! -f $DIAG_DIR/deleted ]]; then printf '%s' "$one"; fi ;;
    *"kubeadm token delete abc123 "*) touch "$DIAG_DIR/deleted" ;;
    *) return 1 ;;
  esac
}
mode=normal
delete_all_bootstrap_tokens 2>"$DIAG_DIR/cleanup.log"
[[ -f $DIAG_DIR/deleted ]]
delete_all_bootstrap_tokens 2>>"$DIAG_DIR/cleanup.log"
for mode in stale failed; do
  if delete_all_bootstrap_tokens 2>>"$DIAG_DIR/cleanup.log"; then exit 1; fi
done
grep -q 'still present after cleanup' "$RUN_LOG"
grep -q 'token list failed' "$RUN_LOG"
if grep -q '0000000000000000' "$RUN_LOG"; then exit 1; fi

# 复现 worker 注册成功但 Flannel 文件尚未写入的窗口，ERR trap 不应触发。
ROLE=worker
timeout() { :; }
ip() { :; }
as_root() {
  if [[ $* == *"cat /run/flannel/subnet.env" ]]; then
    [[ $flannel == ready ]] || return 1
    echo FLANNEL_MTU=1400
  fi
}
flannel=pending
collect_success_summary
grep -q 'not available at summary time' "$DIAG_DIR/summary-worker.txt"
flannel=ready
collect_success_summary
grep -q 'FLANNEL_MTU=1400' "$DIAG_DIR/summary-worker.txt"
[[ ! -s $DIAG_DIR/errors ]]
echo 'PASS bootstrap token parsing, cleanup and Flannel summaries'
