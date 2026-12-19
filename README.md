# k8s-env

用 PolarStar 托管多成员 ENV 启动一个最小的 **1 master + 1 worker** Kubernetes 集群。

> **状态：目录骨架（2026-12-19），引导脚本尚未实现。**
> 本目录先固定仓库布局、创建样例、配置默认值、kubeadm 配置模板和 vendored Flannel 清单。
> 真正的引导流程按设计稿完成 Phase 0 Spike 后再填充（`.star/k8s/postcreate.sh` 目前会明确失败）。
>
> 设计稿：[docs/k8s-env.md](../docs/k8s-env.md)。本目录若移到独立仓库，请把设计稿一并复制/链接过去。

## 目标形态

| 项 | 值 |
| --- | --- |
| 环境 | 一个 PolarStar 托管 ENV，两个成员：`master`、`worker` |
| hostname | `<env>-master`、`<env>-worker`（由环境名和成员名生成） |
| 网络 | 环境私有 VXLAN，`10.77.0.0/24`、MTU 1450；overlay 静态 IP 从 `.2` 起；管理网卡 DHCP |
| 发行版 | Ubuntu 24.04（containerd 2.x） |
| Kubernetes | kubeadm v1.38.x（v1beta4 配置）+ Flannel VXLAN |
| 引导 | 自定义 `postCreate`：`bash .star/k8s/postcreate.sh`；退出码即集群就绪 |
| 结果 | 成功时每个成员输出唯一一行 `automation_RESULT rc=0` |
| 回收 | ENV TTL（`.star/env.json` 的 `ttl`）或手动删除整个环境 |

平台边界和完整设计见 [../docs/k8s-env.md](../docs/k8s-env.md)。核心改动（P0 成员拓扑下发）不在本目录范围内。

## 目录

```text
k8s-env/
├── README.md
└── .star/
    ├── env.json                      # 创建样例（占位符需替换；TTL 从这里/API 设置）
    ├── PROJECT.md                    # 版本、源、超时、实测结果、已知坑
    └── k8s/
        ├── config.env                # 默认参数（版本、CIDR、超时等）
        ├── lib.sh                    # 公共函数（角色、超时、结果标记）
        ├── postcreate.sh             # 引导入口（当前为骨架，尚未实现 §5 流程）
        ├── kubeadm-init.yaml.tmpl    # master 的 kubeadm v1beta4 配置模板
        ├── kubeadm-join.yaml.tmpl    # worker 的 kubeadm v1beta4 配置模板
        └── flannel.yaml              # vendored Flannel v0.29.0 清单（本地改动见文件头）
```

## 快速开始（引导脚本实现后）

1. 准备节点侧资源：Ubuntu 24.04 模板（至少 2 vCPU / 4 GiB，建议 40 GiB 磁盘，登录用户可 sudo）、
   可访问本仓库的 deploy key secret，以及用于登录成员的 SSH 公钥。
2. 把 `.star/env.json` 里的 `name`、模板名、仓库 URL、`secretRef`、`sshKeys` 等占位符换成真实值。
3. 用 `polarstar-env` 或 SDK 提交（TTL 从 JSON 带入；CLI 当前没有 `--ttl`）：

   ```bash
   POLARSTAR_URL=https://<manager>:10011 LIGHTSTAR_TOKEN=... \
     python3 ../docs/automation/polarstar-env/scripts/run_env.py run .star/env.json --timeout 3600
   ```

4. 等待结果：

   ```bash
   python3 ../docs/automation/polarstar-env/scripts/run_env.py follow k8s-dev
   # 或逐个成员读日志：GET /api/v1/cluster/environments/k8s-dev/log?member=master
   ```

5. 使用与回收：从可路由到 master 的网络 SSH 登录（平台成员 `/api/v1/cluster/instances/{uuid}/ssh`），
   在 master 上用 `$HOME/.kube/config` 运行 `kubectl`；结束后删除 ENV 或等 TTL 回收。

注意：

- 成员名显式用 `master` / `worker`；Dashboard 创建多成员时会把第一个成员命名为环境名，hostname 就没有 `-master` 后缀。
- CLI `--vxlan` 生成的私有网段固定叫 `lab`；`.star/env.json` 示例用 `k8s-net`。网段名只是描述。
- 外部 `kubectl` 不是 MVP 目标；需要时用 SSH 隧道或后续端口映射（见设计稿 §6.2）。
- 平台 `state=ready` 只表示 VM 已启动，不代表 kubeadm 集群就绪；以逐成员 bootstrap 和结果行为准。

## 待办（按设计稿 §9）

- [ ] **Phase 0 Spike**：在真实 ENV 上实测 overlay 网卡/MTU、Flannel `FLANNELD_IFACE` 与 `FLANNEL_MTU=1400`、
      systemd-resolved/CoreDNS、containerd 2.x sandbox、apiserver bind-address、重启时序、镜像源和耗时；
      结论写回 `.star/PROJECT.md`。
- [ ] **Phase 1**：实现 `.star/k8s/postcreate.sh` 的 master/worker 流程（主机准备、kubeadm init/join、
      CNI、rendezvous、等待 Ready、诊断、结果标记）；按实测校准 `config.env` 与 `flannel.yaml`。
- [ ] 按设计稿 §9.4 的 A1–A10 验收，并把时间线与结果写回 `.star/PROJECT.md`。
- [ ] 若长期复用：推动设计稿 §8 的 P0 成员拓扑下发，然后脚本改为读取 guest 拓扑文件（不再依赖 hostname/扫描）。

## 相关文档

- [在 PolarStar ENV 中构建最小 Kubernetes 环境（设计稿）](../docs/k8s-env.md)
- [PolarStar ENV 自动化 skill](../docs/automation/polarstar-env/SKILL.md)
- [自动化 skill（bootstrap / postCreate 契约）](../docs/automation/SKILL.md)
- [多节点自动化与拓扑环境](../docs/automation-multi-node.md)
