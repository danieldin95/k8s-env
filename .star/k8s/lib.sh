#!/usr/bin/env bash
# k8s-env 公共函数；由 postcreate.sh 在 source config.env 之后加载。

log() {
  printf '== k8s-env: %s\n' "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

# 输出 master / worker；hostname 不符合 <env>-<member> 约定时返回 1。
detect_role() {
  local host
  host=$(hostname)
  case "$host" in
    *-"$MASTER_MEMBER") printf 'master\n' ;;
    *-"$WORKER_MEMBER") printf 'worker\n' ;;
    *) return 1 ;;
  esac
}

# 从 hostname 去掉 -<member> 后缀得到环境名。
environment_name() {
  local host
  host=$(hostname)
  case "$host" in
    *-"$MASTER_MEMBER") printf '%s\n' "${host%-"$MASTER_MEMBER"}" ;;
    *-"$WORKER_MEMBER") printf '%s\n' "${host%-"$WORKER_MEMBER"}" ;;
    *) return 1 ;;
  esac
}

# bounded <seconds> <command...>：给单个长命令加硬超时。
bounded() {
  local seconds=$1
  shift
  timeout --foreground "$seconds" "$@"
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
