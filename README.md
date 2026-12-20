# k8s-env

用 PolarStar 托管多成员 ENV 启动 **1 个 master 和 1–15 个 worker** 的 Kubernetes 集群。

> **状态：已在两台宿主机上完成跨节点实测（2026-12-20）。**
> `node-254` 上的 master 与 `node-250` 上的 worker 均 Ready，跨宿主机 Pod 互通、DNS 和 Service 访问通过。实测版本与引导脚本修复范围见 [PROJECT.md](PROJECT.md)。
>
> 2026-12-19 的同宿主机验证使用 254 PolarStar。
> `k8s-dev` ENV 的两个成员 bootstrap 均以 `automation_RESULT rc=0` 结束，两节点 Ready，
> Flannel / CoreDNS 正常，跨节点 pod 互 ping（1372 字节）与集群 DNS 验证通过。
> 实测记录、耗时和踩坑见 [PROJECT.md](PROJECT.md)。
>
> 设计稿在 lightstar 仓库：[docs/k8s-env.md](../docs/k8s-env.md)（独立 clone 本仓库时该相对链接不可用）。
>
> **k8s-ovn profile 已在 254 实跑通过（2026-12-19 晚）**：OVS 安装在 VM 内，OVN 通过 OpenStack-Helm `ovn` chart 的渲染清单部署到 k8s 上，**OVN 不作为 k8s CNI**（Flannel 继续负责 Pod/Service 网络）。`k8s-ovn-dev` 两成员 bootstrap 成功，OVN Pods Ready，两台 Chassis 注册。见 [k8s-ovn/README.md](k8s-ovn/README.md)。

| profile | ENV 样例 | postCreate | 状态 |
| --- | --- | --- | --- |
| k8s | `env.json`（`k8s-dev`，`10.77.0.0/24`，VNI 10001） | `bash k8s/postcreate.sh` | 已在 254 实测通过 |
| k8s-ovn | `env.ovn.json`（`k8s-ovn-dev`，`10.78.0.0/24`，VNI 10002） | `bash k8s-ovn/postcreate.sh` | 已在 254 实测通过 |

## 目标形态

| 项 | 值 |
| --- | --- |
| 环境 | 一个 PolarStar 托管 ENV，一个实例标注 `master=true`，其余实例标注 `worker=true` |
| hostname | 例如 `k8s-1-control`、`k8s-1-gpu`、`k8s-1-batch` |
| 网络 | 环境私有 VXLAN，`10.77.0.0/24`、MTU 1450；overlay 静态 IP 从 `.2` 起；管理网卡 DHCP |
| 镜像 | `ubuntu-24.04`：Ubuntu 24.04 cloud image（`noble-server-cloudimg-amd64.img`，580M，sha256 `8b30889c4dd7210ebb9a875fb57ea0a678064afcbeea2c73fc921352dacf8757`），默认用户 `ubuntu`；位于 node-254 的 `datastore@01` |
| 模板 | `u24c4g`：4 vCPU / 4096 MiB / 40 GiB / 用户 `ubuntu` / 网络 `virbr0` |
| 部署密钥 | 复用 node-254 已有的 `ssh_deploy_key` `go`（对本仓库 preflight 已通过） |
| Kubernetes | kubeadm v1.38.0（v1beta4 配置）+ containerd 2.2.1 + Flannel v0.29.0 VXLAN |
| 引导 | 自定义 `postCreate`：`bash k8s/postcreate.sh`；退出码即集群就绪 |
| 结果 | 成功时每个成员输出唯一一行 `automation_RESULT rc=0` |
| 回收 | ENV TTL（`env.json` 的 `ttl`）或手动删除整个环境 |

平台边界和完整设计见 [../docs/k8s-env.md](../docs/k8s-env.md)。核心改动（P0 成员拓扑下发）不在本仓库范围内。

## 目录

```text
k8s-env/
├── README.md
├── LICENSE
├── env.json                          # k8s 创建样例（已按 254 填好；TTL 从这里/API 设置）
├── env.ovn.json                      # k8s-ovn 创建样例（k8s-ovn-dev，10.78.0.0/24，VNI 10002）
├── PROJECT.md                        # 标识、实测结果、耗时、已知坑
├── k8s/                              # k8s profile
│   ├── config.env                    # 默认参数（版本、镜像源、CIDR、超时等）
│   ├── host-prep.sh                  # 公共主机准备（swap/模块/sysctl/apt/containerd/kubeadm）
│   ├── k8s_env.py                    # 标准库 Python 助手（overlay IP、join 发现、containerd 配置等）
│   ├── lib.sh                        # 公共函数（角色、超时、结果标记、诊断）
│   ├── postcreate.sh                 # 引导入口：读取 /etc/polar 中的角色和节点数
│   ├── kubeadm-init.yaml.tmpl        # master 的 kubeadm v1beta4 配置模板
│   ├── kubeadm-join.yaml.tmpl        # worker 的 kubeadm v1beta4 配置模板
│   └── flannel.yaml                  # vendored Flannel v0.29.0 清单（本地改动见文件头）
└── k8s-ovn/                          # k8s-ovn profile
    ├── README.md                     # 调研结论、架构、清单改动、验证方法
    ├── config.env                    # OVN 参数（namespace、bridge、超时、chassis 期望数）
    ├── postcreate.sh                 # 先装 VM 内 OVS，再复用 k8s 引导，最后由 master apply OVN
    └── manifests/
        ├── ovn.yaml                  # OpenStack-Helm ovn chart 渲染清单（kubectl apply）
        └── values.yaml               # 渲染时的 helm values 覆盖
```

## 快速开始

1. 节点侧资源（254 已就绪）：image `ubuntu-24.04`、template `u24c4g`、deploy key `go`、
   SSH 公钥（取自节点 secret `daniel`）。换环境时按需准备同样的资源。
2. `env.json` 已填入 254 的实际值；换环境时改 `name`、`node`、`template`、`secretRef`、
   `sshKeys`。`networks[].vni` 显式写 10001：node-254 的 VNI 10000 已被共享网络 `v1` 占用，
   自动分配可能触发 `segment_conflict`。
3. 用 `polarstar-env` 或 SDK 提交（TTL 从 JSON 带入；CLI 当前没有 `--ttl`）：

   ```bash
   POLARSTAR_URL=https://100.100.5.254:10011 LIGHTSTAR_TOKEN=... \
     python3 ../docs/automation/polarstar-env/scripts/run_env.py run env.json --timeout 3600
   ```

4. 等待结果：

   ```bash
   python3 ../docs/automation/polarstar-env/scripts/run_env.py follow k8s-dev
   # 或逐个成员读日志：GET /api/v1/cluster/environments/k8s-dev/log?member=master
   ```

5. 使用与回收：从可路由到 master 管理地址的网络 SSH 登录（在 254 上可用
   `virsh domifaddr k8s-dev-master --source agent` 查地址；平台成员接口
   `/api/v1/cluster/instances/{uuid}/ssh` 也可读 SSH 信息），在 master 上用
   `$HOME/.kube/config` 运行 `kubectl`；结束后删除 ENV 或等 TTL 回收。

注意：

- **镜像源是 254 专有的**：guest 直连 `registry.k8s.io` 会跳转到 `us-west2-docker.pkg.dev`
  并超时，`ghcr.io` 也不可达。`config.env` 已固定 `IMAGE_REPO=m.daocloud.io/registry.k8s.io`、
  `FLANNEL_IMAGE_REPO=m.daocloud.io/ghcr.io/flannel-io`；CoreDNS 的
  `registry.k8s.io/coredns:v1.15.0` 在 m.daocloud.io 返回 403，因此单独使用
  `DNS_IMAGE_REPO=registry.aliyuncs.com/google_containers`。
- 在 Dashboard 中为第一个实例填写标签 `master=true`，其余实例填写 `worker=true`。实例名称自定，主机名仍须符合 Kubernetes 节点命名规则。
- 跨宿主机复跑时，先确认两个宿主机都有所需镜像、模板和部署密钥，再将 `env.json` 副本中两个 `members[].node` 分别设置为目标节点，删除 `networks[0].vni` 让管理面分配或选择空闲 VNI。保留 `10.77.0.0/24` 和 MTU 1450，两个实例共用 `bash k8s/postcreate.sh`。
- CLI `--vxlan` 生成的私有网段固定叫 `lab`；`env.json` 示例用 `k8s-net`。网段名只是描述。
- 外部 `kubectl` 不是 MVP 目标；需要时用 SSH 隧道或后续端口映射（见设计稿 §6.2）。
- 平台 `state=ready` 只表示 VM 已启动，不代表 kubeadm 集群就绪；以逐成员 bootstrap 和结果行为准。
- `K8S_VERSION=v1.38.0` 对应 apt 包版本 `1.38.0-1.1`（`K8S_PKG_SUFFIX`）；换版本时同步改
  `KUBE_APT` 与 `K8S_PKG_SUFFIX`（或设 `K8S_VERSION=auto` 用仓库最新版）。

## 通过实例标签分配角色

在 Create Env 中创建下列三个实例，接入同一个私有 VXLAN。每个实例的标签单独填写，每行一个 `key=value`。

| 实例名示例 | 标签 | 引导动作 |
| --- | --- | --- |
| `control` | `master=true` | 初始化控制面并等待所有节点就绪 |
| `gpu` | `worker=true` | 加入集群 |
| `batch` | `worker=true` | 加入集群 |

所有实例共用一条 **Post-create commands**。基础集群用 `bash k8s/postcreate.sh` 和 `10.77.0.0/24`，
OVN 用 `bash k8s-ovn/postcreate.sh` 和 `10.78.0.0/24`。

PolarStar 在引导前将标签写入 `/etc/polar`。例如环境 `k8s-1` 中的 `gpu` 会收到以下内容。

```text
lightstar.io/cluster-environment=k8s-1
nodes=3
worker=true
```

`nodes` 包含 master，由平台自动计算，支持 2–16 个实例。所有节点必须升级到支持实例标签的版本。
每台虚机必须且只能启用一个角色，整个集群只设一个 master。脚本只读取文件中的数据，
不会执行其内容，也不会根据主机名推断角色。文件缺失、角色冲突或节点数量无效时会在安装前退出。
旧环境需要补齐标签和文件后重新引导。此版本已做三实例离线模拟，尚未实机验证。

## k8s-ovn（k8s + OVS + OVN，已在 254 实跑）

与 k8s profile 的区别：每个成员的 **VM 内**安装 OVS；master 通过 `kubectl apply` 部署 OpenStack-Helm `ovn` chart 的渲染清单（`ovn-ovsdb-nb`、`ovn-ovsdb-sb`、`ovn-northd`、`ovn-controller` 都在 k8s 上）；Flannel 仍是 CNI，OVN 只是独立工作负载。

```bash
POLARSTAR_URL=https://100.100.5.254:10011 LIGHTSTAR_TOKEN=... \
  python3 ../docs/automation/polarstar-env/scripts/run_env.py run env.ovn.json --timeout 3600
# 环境名 k8s-ovn-dev；overlay 10.78.0.0/24；VNI 10002
```

- 使用 `env.ovn.json`；环境名、VNI、网段可在同目录样例基础上调整（VNI 10002 当前未占用；10001 是 `k8s-dev`，10000 是 node-254 共享网络 `v1`）。
- 基础 k8s 脚本只增加了两个向后兼容开关：`OVERLAY_SUBNET`/`OVERLAY_MTU` 可被环境变量覆盖；`K8S_BOOTSTRAP_DEFER_RESULT=1` 时暂不输出结果行（供本 profile 在 OVN 也成功后统一输出唯一一行）。
- OVN 镜像取自 OpenStack 社区的 OpenStack-Helm（`quay.nju.edu.cn/airshipit/ovn:ubuntu_noble`，Ubuntu 24.04 / OVN 24.03.8 / OVS 3.3.9）；不是 Kube-OVN，也不是 CNI。
- OVN 默认部署在 **`openstack` namespace**（`OVN_NAMESPACE=openstack`，OpenStack-Helm 约定）；验证命令见 profile README。
- 详细调研、清单来源/改动、验证命令和已知风险见 [k8s-ovn/README.md](k8s-ovn/README.md)。

## 已验证（2026-12-19，254 PolarStar）

- 建机：ENV 创建任务 13 秒；成员 hostname `k8s-dev-master` / `k8s-dev-worker`，overlay IP `10.77.0.2` / `10.77.0.3`。
- 引导：master bootstrap 约 9 分 25 秒（含 apt、镜像拉取、init、等 Ready）；worker 约 7 分 37 秒；两个成员均 `post-create done` + 唯一 `automation_RESULT rc=0`。
- 集群：`kubectl get nodes -o wide` 两节点 Ready，INTERNAL-IP 为 overlay，版本 `v1.38.0` / `containerd://2.2.1`；`kube-flannel`、`kube-proxy`、`coredns`、etcd、apiserver、controller-manager、scheduler 全部 Running。
- 网络：`/run/flannel/subnet.env` 的 `FLANNEL_MTU=1400`；master/worker 各起一个 busybox pod，跨节点互 ping 1372 字节 0% 丢包；`nslookup kubernetes.default.svc.cluster.local` 解析到 `10.96.0.1`。
- 测试 pod 与测试 namespace 已删除；`u24-probe` 探测环境、首个失败环境均已删除。

2026-12-19 晚另测 `k8s-ovn` profile（`k8s-ovn-dev`，`10.78.0.0/24`）：master / worker 均 `post-create done` + 唯一 `automation_RESULT rc=0`，OVN 的 NB/SB/northd/2 个 controller 全部 Ready，`ovn-sbctl` 两台 Chassis（master/worker），VM 内 OVS 3.3.9。首次实跑的 apt 镜像、下载速度、OpenFlow 版本和 br-ex 坑及修复见 [k8s-ovn/README.md](k8s-ovn/README.md)。

## 待办 / 后续

- [x] Phase 0/1：主机准备、containerd、kubeadm init/join、Flannel、rendezvous、超时/诊断、结果标记。
- [ ] apiserver 默认仍监听 `0.0.0.0:6443`：在管理网卡限制 6443 或实测后收紧 `bind-address`。
- [ ] 两节点重启恢复、TTL 到期回收的实测记录。
- [x] **k8s-ovn profile 实跑**：2026-12-19 在 `k8s-ovn-dev` 通过；OVS/OVN 镜像、NB/SB FQDN、controller 访问 VM 内 OVS、两台 chassis 注册均验证。DB 仍为 emptyDir，长期使用再改持久卷。
- [ ] k8s-ovn 首次实跑踩坑已修（Ubuntu/K8s apt 镜像、OVN br-int OpenFlow、br-ex、apt 超时），后续重建可再确认一次全自动流程。
- [ ] 若长期复用：推动设计稿 §8 的 P0 成员拓扑下发，然后脚本改为读取 guest 拓扑文件（不再依赖 hostname/扫描）。

## 相关文档

- [在 PolarStar ENV 中构建最小 Kubernetes 环境（设计稿）](../docs/k8s-env.md)
- [PolarStar ENV 自动化 skill](../docs/automation/polarstar-env/SKILL.md)
- [自动化 skill（bootstrap / postCreate 契约）](../docs/automation/SKILL.md)
- [多节点自动化与拓扑环境](../docs/automation-multi-node.md)
