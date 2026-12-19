#!/usr/bin/env bash
# k8s-env bootstrap 入口（目录骨架，尚未实现集群引导）。
#
# 调用方式：project.postCreate = "bash .star/k8s/postcreate.sh"
# 平台在克隆后的仓库目录以模板登录用户执行该命令；退出 0 = 集群就绪。
#
# STATUS: skeleton. 完成 docs/k8s-env.md §9 Phase 0 Spike 后，按 §5 实现下面的流程，
# 成功时调用 result_ok 输出唯一的 automation_RESULT rc=0。
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
cd "$REPO"

# shellcheck source=config.env
source "$HERE/config.env"
# shellcheck source=lib.sh
source "$HERE/lib.sh"

role=$(detect_role) || die "hostname $(hostname) must end with -${MASTER_MEMBER} or -${WORKER_MEMBER}"
env_name=$(environment_name) || die "cannot derive environment name from hostname $(hostname)"
log "role=${role} environment=${env_name} repo=${REPO}"

# TODO(Phase 1): 按 docs/k8s-env.md §5 实现：
#   1. 公共主机准备（§5.3）：swap、内核模块、sysctl、apt、containerd、kubeadm/kubelet/kubectl、
#      systemctl enable containerd kubelet。
#   2. master（§5.2/§5.4/§5.5）：渲染 kubeadm-init.yaml.tmpl；kubeadm init --skip-token-print；写登录用户
#      kubeconfig；应用 flannel.yaml；token+CA hash；在 overlay:${JOIN_PORT} 发布 <env>/join.json；
#      等两节点 Ready（WAIT_READY_SECONDS）；清理 token/rendezvous；诊断与结果。
#   3. worker：发现 join.json（MASTER_IP 或扫描 overlay 子网）；渲染 kubeadm-join.yaml.tmpl；
#      kubeadm join；本机 kubelet 检查；诊断与结果。
#   4. 所有等待与长命令都有上限；失败写 ~/k8s-env-logs/ 并非 0 退出。
die "k8s-env bootstrap is not implemented yet (see docs/k8s-env.md §9 Phase 0/1)"
