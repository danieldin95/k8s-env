# polar-env

`polar-env`（原 `k8s-env`）用 PolarStar **Create Env** 创建一台或多台虚拟机，在每台 VM 克隆本仓库，
再运行同一条 `postCreate` 命令。每套环境单独创建一个 ENV。

| 环境 | 部署内容 | 入口和状态 |
| --- | --- | --- |
| [VM 开发机](vm/README.md) | 单台 Ubuntu 24.04，Git、C/C++ 构建工具和 Python 虚拟环境，仅用管理网 | [env.vm.json](env.vm.json) · 待实机验证 |
| [k8s](k8s/) | 1 个 master、1–15 个 worker。kubeadm 初始化 Kubernetes，containerd 运行容器，Flannel 提供 Pod 网络 | [env.json](env.json) · 双节点同宿主机和跨宿主机均有实测记录 |
| [ovn](ovn/README.md) | 在上述集群的每台 VM 内安装 OVS，在 Kubernetes 中部署独立的 OVN 控制面和控制器。Flannel 仍为唯一 CNI | [env.ovn.json](env.ovn.json) · 双节点同宿主机有实测记录 |
| [postgresql](postgresql/README.md) | 3 台 VM 直接运行 PostgreSQL 16、Patroni 和 etcd，一主两备、自动选主，无需 Kubernetes | [env.postgresql.json](env.postgresql.json) · 254 已实测复制及主库停服切换 |
| [Redis](redis/README.md) | 1 主 2 从，每台运行 Sentinel | [env.redis.json](env.redis.json) · 254 已实测复制及 Sentinel 切换 |
| [Harbor](harbor/README.md) | 单机 Docker Compose、HTTPS 镜像仓库 | [env.harbor.json](env.harbor.json) · 254 已实测登录、推送和拉取 |
| [Ceph](ceph/README.md) | 3 MON、3 MGR、3 独立数据盘 BlueStore OSD | [env.ceph.json](env.ceph.json) · 多盘版待实机验证 |

[部署拓扑](#部署拓扑) · [准备资源](#create-env-前要准备什么) · [填写 Create Env](#create-env-填写步骤) · [检查就绪](#创建后如何判断就绪)

## 查看使用说明

在仓库根目录运行以下命令，可查看七套环境的入口、实例标签、私网参数和检查命令。

```bash
bash .star/auto/30-case.sh
```

在 PolarStar 中将 **Automation repo URL** 和 **Post-create commands** 都留空时，
内置 runner 会执行[使用说明脚本](.star/auto/30-case.sh)。可在引导日志或客户机的
`~/star-auto.log` 查看输出。**此时成功标记只表示说明已输出，集群尚未部署。**
创建开发机请填写 `vm/auto`。其他环境请填写 `k8s/auto`、`ovn/auto`、`postgresql/auto`、`redis/auto`、`harbor/auto` 或 `ceph/auto`。

## Create Env 前要准备什么

在每台目标宿主机上确认以下资源可用。表中的资源名来自 `node-254` 样例，换节点时按实际目录选择。

| 资源 | 样例 | 准备要求 |
| --- | --- | --- |
| 宿主机 Node | `node-254` | 节点在线，支持实例标签下发。跨宿主机时逐台确认资源和网络 |
| 系统镜像 Image | `ubuntu-24.04` | Ubuntu 24.04 amd64 cloud image，文件 `noble-server-cloudimg-amd64.img`，支持 cloud-init |
| 模板 Template | `u24c4g` | 引用上面的镜像，每台 4 vCPU、4096 MiB 内存、40 GiB 磁盘，管理网络 `virbr0` |
| 登录用户 | `ubuntu` | 可执行 `sudo -n`，基础引导需要 Python 3 和 `timeout` |
| 仓库部署密钥 Deploy key | `go` | 选择有权读取本项目的 `ssh_deploy_key`，确认新仓库地址能通过平台预检 |
| 登录公钥 SSH public keys | 操作者的 SSH 公钥 | 需要登录 VM 时填写，每行一把公钥。与克隆 Git 仓库使用的部署密钥分开配置 |
| 出网与 DNS | 管理网卡 DHCP | VM 能解析并访问 Git、Ubuntu apt 和所选环境的软件包源、容器镜像仓库 |

**Template or image** 选择目标节点上引用该镜像的模板。254 在本轮验证时使用 `u24c4g-1`，
旧样例中的 `u24c4g` 要按实际目录替换。若直接选 Image，
需另行核对资源、默认用户、管理网络和免密 sudo。表中的 Image 指 VM 系统镜像，容器镜像由引导脚本拉取。

## Create Env 填写步骤

### 1. 环境与实例

按下方说明选择一套环境。**TTL** 在 Dashboard 以天为单位，范围 1–365，默认 365。
短期测试可填 `1`。七个 JSON 样例均为 `"ttl": "4h"`，需要小时级回收时使用 JSON/API。
到期会回收整个 ENV，需要保留的数据请提前备份到环境外。

**单台 VM 开发机**使用 [env.vm.json](env.vm.json)。环境名 `vm-dev`，在 `node-254` 上
用 `u24c4g-1` 创建一台 `vm1`，标签填 `vm=true`，保留模板的管理网即可。
跳到[第 4 步](#4-项目密钥与-post-create-commands)，填 `vm/auto` 并选择自己的 SSH 登录公钥。
引导后用 `ubuntu` 登录，在 `~/src` 下开发。详见[开发机说明](vm/README.md)。

| 表单项 | k8s | ovn | postgresql |
| --- | --- | --- | --- |
| 环境名 | `k8s-dev` | `ovn-dev` | `postgresql-dev` |
| 首个实例名 | `master` | `master` | `pg1` |
| 追加实例 | `worker` | `worker` | `pg2`、`pg3` |
| 每台的 Node / Template | `node-254` / `u24c4g` | `node-254` / `u24c4g` | `node-254` / `u24c4g` |
| Clone mode | `linked` | `linked` | `linked` |

以下三套环境使用 `node-254` 的 `u24c4g-1`，每台 4 vCPU、4 GiB 内存、40 GiB 磁盘。
按表中顺序添加成员，分别设置字符串标签 `index=1`、`index=2`、`index=3`，单机仅填 `index=1`。
所有成员接入同一条专用 VXLAN，MTU 1450。首次引导信任该网段，勿接入其他实例。

| 环境 | 按顺序添加 | 每台的额外标签 | 私网及前缀 | VNI 示例 | Post-create commands |
| --- | --- | --- | --- | --- | --- |
| `redis-dev` | redis1、redis2、redis3 | `redis=true` | `redis-net` · `10.80.0.0/24` | 10004 | `redis/auto` |
| `harbor-dev` | harbor1 | `harbor=true` | `harbor-net` · `10.81.0.0/24` | 10005 | `harbor/auto` |
| `ceph-dev` | ceph1、ceph2、ceph3 | `ceph=true` | `ceph-net` · `10.82.0.0/24` | 10006 | `ceph/auto` |

**Ceph 每台还需一块空白数据盘。** 在每台实例的标签下点击「添加数据盘」，保留默认
8 GiB。JSON 通过顶层 `dataDisks` 给三台实例分别建盘。请先升级 PolarStar 管理面与节点，
确认节点已上报 `environment-data-disks`。缺少数据盘时 Ceph 引导会停止。
详见 [Ceph 磁盘要求](ceph/README.md)。

同宿主机适合功能测试。要测试 PostgreSQL 在任意一台宿主机故障后仍能保持多数派，应把三台 VM 分别放到三台独立宿主机。

### 2. 每台实例的 Labels

Redis、Harbor 和 Ceph 按上表添加成员。K8s、OVN 和 PostgreSQL 按下表添加实例。每一行的标签只填在该实例的 **Labels** 框中。
每个实例可填写多个标签，用中英文逗号或换行分隔，例如 `worker=true, zone=east`。
最后一列供核对，IP 由平台分配。

| 环境 | 顺序 | 实例名 | Labels | 预期私网 IP |
| --- | --- | --- | --- | --- |
| k8s | 1 | `master` | `master=true` | `10.77.0.2` |
| k8s | 2 | `worker` | `worker=true` | `10.77.0.3` |
| ovn | 1 | `master` | `master=true` | `10.78.0.2` |
| ovn | 2 | `worker` | `worker=true` | `10.78.0.3` |
| PostgreSQL | 1 | `pg1` | `postgresql=true, index=1` | `10.79.0.2` |
| PostgreSQL | 2 | `pg2` | `postgresql=true, index=2` | `10.79.0.3` |
| PostgreSQL | 3 | `pg3` | `postgresql=true, index=3` | `10.79.0.4` |

**两个 Kubernetes 环境**都要有且仅有一个 `master=true`，其余实例各填 `worker=true`。
实例名可以换，引导脚本要求最终主机名（如 `k8s-dev-worker`）只含小写字母、数字和连字符，
以字母或数字开头和结尾，最多 63 个字符。建议把 master 排第一，worker 默认先到
`.2` 获取加入信息。加第三台时可命名为 `worker2`，填 `worker=true`，勾选同一私网，预期地址为 `.4`。
`ovn` 的 `openstack-network-node=enabled` 和 `openvswitch=enabled` 由脚本给 Kubernetes
节点设置，无需在 PolarStar 填写。

**PostgreSQL** 固定使用三台实例。`postgresql=true` 标识数据库节点，
`index` 是成员编号，按顺序分别填 1、2、3，不能重复。脚本据此生成成员名并核对实际 IP。
Patroni 动态选主，任何一台都可能成为主库。不要给数据库节点设置 `master=true` 或 `worker=true`。

使用 JSON 时，在每个 `members[].labels` 中填写字符串键值，例如 `"labels": {"worker": "true"}`。
多实例请求不要在顶层设置 `labels`。平台自动添加 `nodes` 和 `lightstar.io/cluster-environment`，无需手填。

### 3. 私有网络 Networks

除 VM 开发机外，在 **Create Env** 中新增一条环境私有 VXLAN，勾选本环境的**所有实例**。表单自动使用
`vxlan-mesh`，私网关闭 DHCP。请替换表单预填的默认网段。
Redis、Harbor 和 Ceph 的参数见第一步，其余三套见下表。

| 环境 | Name | Prefix | MTU | VNI 示例 |
| --- | --- | --- | --- | --- |
| k8s | `k8s-net` | `10.77.0.0/24` | 1450 | 10001 |
| ovn | `ovn-net` | `10.78.0.0/24` | 1450 | 10002 |
| postgresql | `postgresql-net` | `10.79.0.0/24` | 1450 | 10003 |

- **VNI** 可留空让平台分配，或在 10000–16383 内指定空闲值。表中数值不保证空闲。
  `node-254` 曾因共享网络占用 10000 报 `segment_conflict`。遇到冲突先核对各目标宿主机的网络。
- **网卡与 IP** 由平台配置。管理网卡使用 DHCP，负责默认路由、DNS、出网及 SSH。
  私网卡按接入该私网的实例顺序从 `.2` 分配静态地址，不设置网关和 DNS。
  无需填 `members[].ip`，实例名和标签不决定地址。共享网络不适用这条分配规则。
- **跨宿主机** 时为各实例分别选择 Node，保持同一条私网，确保宿主机间 VXLAN 端点可互通
  （UDP 4789）。各 ENV 的私网相互隔离。若 Kubernetes 应用要连接单独创建的 PostgreSQL ENV，
  还需单独规划两者间的路由和访问控制。

#### 各环境如何使用网络

| 流量 | 路径与用途 |
| --- | --- |
| Kubernetes 节点 | 使用私网 IP 作为节点 InternalIP 和 API 通信地址。worker 访问 master 的 TCP 18080（临时加入信息）和 TCP 6443（API）。API 默认也监听管理网卡，应限制管理网访问 |
| Pod 与 Service | 两套 Kubernetes 各自使用 Pod 网段 `10.244.0.0/16`、Service 网段 `10.96.0.0/12`。Flannel VXLAN 走节点私网（UDP 8472），私网 MTU 1450 时 Pod MTU 为 1400。无需在表单中另建这两条网络 |
| ovn | OVN 位于 `openstack` 命名空间。当前清单按默认路由选择 Geneve 隧道地址，通常走管理网卡。跨宿主机测试 OVN 数据面前要单独确认这些地址互通 |
| PostgreSQL | 私网承载 PostgreSQL 连接和复制（TCP 5432）、Patroni API（TCP 8008）、etcd 客户端和成员通信（TCP 2379、2380）。仅引导时 pg2、pg3 访问 pg1 的 TCP 18081 申请证书。不配置 Pod、Service 网段或 VIP |
| Redis | TCP 6379 承载读写和复制，26379 提供 Sentinel 发现，18082 仅供首次引导 |
| Harbor | TCP 443 提供 HTTPS UI 和 Registry，80 用于跳转。仅在 ENV 私网发布 |
| Ceph | MON 使用 TCP 3300 和 6789，放通私网成员间的 OSD、MGR 动态端口，18083 仅供首次引导 |

如需修改私网前缀或 MTU，同步检查对应服务目录内 `config.env` 中的 `OVERLAY_SUBNET`、`OVERLAY_MTU`。
私网、管理网、Pod 和 Service 网段应彼此错开。Kubernetes 修改 MTU 或 Pod 网段时，还要同步
[Flannel 清单](k8s/flannel.yaml) 的 `Backend.MTU` 或 `Network`。

### 4. 项目、密钥与 Post-create commands

同一 ENV 的所有实例共用下列项目配置。登录公钥和部署密钥按前面的资源表选择。

| 表单项 | 填写内容 |
| --- | --- |
| Project URL | `git@github.com:danieldin95/polar-env.git` |
| Git ref | `main`，或包含对应脚本的分支或标签 |
| Guest path | 可留空使用默认路径 |
| Deploy key | 样例为 `go`，JSON 对应 `project.auth.secretRef` |
| Automation repo URL | 留空，引导脚本已在项目仓库中 |
| Post-create commands | 填写对应目录的 `auto` 路径，见各样例的 `project.postCreate` |
| SSH public keys | 需要登录时填公钥，对应 JSON 的 `sshKeys`。所有样例默认不注入登录公钥 |

`project.postCreate` 只填对应的文件路径。首次引导和重新引导时，Polar 都会以初始用户在
项目目录中为文件添加执行权限并直接运行。入口通过首行 `#!` 指定解释器，客户机需预装
`/usr/bin/python3` 和 Bash（用于读取 `config.env`）。各目录也提供 `auto.sh`，可从 Bash 调用。
已有环境切换到新版代码时，请在重新引导前将命令更新为上表中对应的路径。
PostgreSQL、Redis、Harbor、Ceph 要求全新 VM。日常重启使用各自的服务管理命令，避免重复初始化。

提交前核对 **环境名唯一、每台实例有标签、入口正确**。使用私网时还要核对**成员和网段**。
若要用 JSON 创建，复制对应样例并按上表修改。注意样例在顶层和 `members[]` 都指定了
`node` 和 `template`，成员自己的值优先。

## 创建后如何判断就绪

填写部署入口后，逐台查看 bootstrap 日志，确认每台均有
`stage=post-create state=done`，且仅出现一次 `automation_RESULT rc=0`。
失败时先查看 `/var/log/star-bootstrap.log`。PostgreSQL 安装日志在 `/var/log/polar-postgresql.log`。
Kubernetes 诊断目录为 `~/k8s-env-logs/` 和 OVN 环境的 `~/ovn-logs/`。

在 VM 内检查平台下发的标签、私网地址和默认路由。

```bash
cat /etc/polar
ip -4 -o addr show
ip -4 route show default
```

例如 `ovn-dev` 的第二台实例应看到以下内容。

```ini
lightstar.io/cluster-environment=ovn-dev
nodes=2
worker=true
```

Kubernetes 的 `nodes` 包含 master，有效范围为 2–16。PostgreSQL 要求 `nodes=3`。
平台会在引导前生成 `/etc/polar`，该文件可被所有本地用户读取。
不要在标签、命令或提交到仓库的样例里放密码、私钥或令牌。

**Kubernetes** 在 master 上查看集群。所有实例应为 Ready，InternalIP 应与上表的私网地址一致。

```bash
kubectl --request-timeout=15s get nodes -o wide
kubectl --request-timeout=15s -n kube-system get pods -o wide
```

`ovn` 还需确认 `openstack` 中的 OVN Pod 就绪、Chassis 数量等于实例总数。
详见 [OVN 验证步骤](ovn/README.md#使用)。

**PostgreSQL** 在任意成员上运行以下命令，检查一台 Leader 和两台 Replica。

```bash
sudo -n -u postgres timeout 20 patronictl -c /etc/polar-postgresql/patroni.yml list
```

引导还会检查三个 etcd 端点、主库的两条流复制连接和两台备库对探测数据的回放。
详见 [PostgreSQL 使用说明](postgresql/README.md)。

| 其他环境 | 成功标记之前执行的检查 | 手动复查 |
| --- | --- | --- |
| VM 开发机 | 检查 Git，用 Make 编译运行 C 程序，创建临时 venv 并检查 pip | [登录与复查](vm/README.md) |
| Redis | 三个 Sentinel 认同同一主库，两个从库读回随机键 | [查询当前主库和复制状态](redis/README.md) |
| Harbor | 组件健康，HTTPS 登录、推送、移除本地镜像、拉取并比较镜像 ID | [查看服务和仓库](harbor/README.md) |
| Ceph | 三个 MON 达成 quorum、三个 MGR 就绪、三个 OSD up/in、PG 正常、三副本对象读写 | [查看 Ceph 和 RBD](ceph/README.md) |

测试结束后删除整个 ENV 或等待 TTL 回收。

## 使用 JSON 样例创建

下例假设 `lightstar` 与 `polar-env` 位于同一父目录。将 `POLARSTAR_URL` 设为可信的 HTTPS 管理面根地址
（不带 `/api/v1`），通过环境变量 `LIGHTSTAR_TOKEN` 注入有创建权限的令牌。
在仓库根目录按需选择一条 `run` 命令。
`follow` 只跟踪已创建的环境。命令中的超时控制客户端等待时间，环境寿命由 TTL 决定。

```bash
runner=../lightstar/docs/automation/polarstar-env/scripts/run_env.py

# 单台 VM 开发机。需要 SSH 时请使用下方添加登录公钥的示例。
python3 "$runner" run env.vm.json --timeout 2400

# Kubernetes
python3 "$runner" run env.json --timeout 4200

# Kubernetes + OVS + OVN
python3 "$runner" run env.ovn.json --timeout 10800

# PostgreSQL + Patroni + etcd
python3 "$runner" run env.postgresql.json --timeout 4200

# Redis、Harbor、Ceph
python3 "$runner" run env.redis.json --timeout 4200
python3 "$runner" run env.harbor.json --timeout 6000
python3 "$runner" run env.ceph.json --timeout 4200

# 重新跟踪已有环境，按实际名称替换
python3 "$runner" follow k8s-dev --timeout 4200
```

### 给本次请求添加 SSH 公钥

七份 JSON 均不含登录公钥。Dashboard 可选择已保存的公钥。用 API 时，可在子 Shell 中
生成仅本次使用的请求。按需替换样例、公钥路径和分支，部署密钥 `go` 只用于克隆项目。
提交前确认每个成员的模板存在，Git ref 包含对应入口。使用私网时还要确认 VNI 空闲。

```bash
(
  set -eu
  request=$(mktemp)
  trap 'rm -f "$request"' EXIT
  python3 - env.vm.json "$HOME/.ssh/id_ed25519.pub" >"$request" <<'PYTHON'
import json, pathlib, sys
spec = json.loads(pathlib.Path(sys.argv[1]).read_text())
key = pathlib.Path(sys.argv[2]).read_text().strip()
if not key.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")) or len(key.splitlines()) != 1:
    raise SystemExit("请指定单行 OpenSSH 公钥")
spec["sshKeys"] = [key]
json.dump(spec, sys.stdout)
PYTHON
  python3 ../lightstar/docs/automation/polarstar-env/scripts/run_env.py run "$request" --timeout 6000
)
```

## 部署拓扑

图中方框表示 VM 或工作负载，地址为 ENV 私网地址。七个样例都把 VM 放在 `node-254`。
跨宿主机部署时修改各实例的 Node，PolarStar 负责连接宿主机之间的 VXLAN。

### VM 开发机

单台 VM 通过模板自带的管理网出网和登录，不创建私网、额外数据盘或常驻开发服务。

### k8s

```mermaid
flowchart TB
    subgraph M["master VM · 10.77.0.2 · master=true"]
        API["kube-apiserver :6443"]
        CP["scheduler · controller-manager"] --> API
        API --> KV["etcd"]
        K1["kubelet · containerd · kube-proxy"]
        F1["Flannel · Pod 网络"]
    end
    subgraph W["worker VM · 10.77.0.3 · worker=true"]
        K2["kubelet · containerd · kube-proxy"]
        F2["Flannel · Pod 网络"]
    end
    K1 --> API
    K2 -->|"私网访问 API"| API
    F1 <-->|"Flannel VXLAN 经 10.77.0.0/24"| F2
```

master 用 kubeadm 初始化单控制面。worker 先从 master 的私网 TCP 18080 取得加入信息，再连接 API。
每加一个 worker，重复右侧 VM 的部署。增加 worker 不增加控制面副本。

### ovn

```mermaid
flowchart TB
    subgraph K["Kubernetes · openstack 命名空间"]
        NB["NB 数据库 × 1"] --> N["ovn-northd × 1"] --> SB["SB 数据库 × 1"]
        SB <-->|"TCP 6642"| C1["ovn-controller Pod · master"]
        SB <-->|"TCP 6642"| C2["ovn-controller Pod · worker"]
    end
    subgraph M["master VM · 10.78.0.2"]
        O1["OVS · br-int / br-ex"]
        F1["Flannel"]
    end
    subgraph W["worker VM · 10.78.0.3"]
        O2["OVS · br-int / br-ex"]
        F2["Flannel"]
    end
    C1 -->|"/run/openvswitch"| O1
    C2 -->|"/run/openvswitch"| O2
    F1 <-->|"Pod 网络 · 私网 VXLAN"| F2
    O1 <-.->|"OVN Geneve · 默认路由网卡"| O2
```

本图省略与 k8s 相同的控制面。NB、SB 和 northd 由 Kubernetes 调度，位置不固定。
DaemonSet 在每台 VM 上运行一个 controller Pod，通过挂载的本地套接字控制该 VM 的 OVS。
虚线表示配置 OVN 逻辑网络后可使用的数据路径。当前引导只注册 Chassis，`br-ex` 为空桥，
不创建逻辑交换机或端口。Pod 流量仍使用 Flannel。

### postgresql

```mermaid
flowchart TB
    subgraph P1["pg1 VM · 10.79.0.2"]
        A["Patroni"] --> DB1["PostgreSQL · 主库示例"]
        A --> E1["etcd 1"]
    end
    subgraph P2["pg2 VM · 10.79.0.3"]
        B["Patroni"] --> DB2["PostgreSQL · 备库"]
        B --> E2["etcd 2"]
    end
    subgraph P3["pg3 VM · 10.79.0.4"]
        C["Patroni"] --> DB3["PostgreSQL · 备库"]
        C --> E3["etcd 3"]
    end
    DB1 -->|"WAL"| DB2
    DB1 -->|"WAL"| DB3
    E1 <--> E2
    E2 <--> E3
    E3 <--> E1
```

三台 VM 各用 systemd 运行 etcd 和 Patroni，Patroni 管理本机 PostgreSQL。
每个 Patroni 都配置了全部三个 etcd 端点。图示以 pg1 为主库，实际主库由选举决定。

### Redis、Harbor 和 Ceph

- **Redis** 的三台 VM 各运行 Redis 和 Sentinel。初始主库 redis1 向 redis2、redis3
  异步复制。三个 Sentinel 监控 `polar` 组，切换后客户端需重新发现主库。
- **Harbor** 的单台 VM 运行 Docker Compose。客户端通过 HTTPS 访问私网的 nginx，
  由 nginx 转发给 UI、API 和镜像仓库。数据目录随 VM 回收。
- **Ceph** 每台 VM 各运行一个 MON、一个 MGR 和一个使用独立虚拟数据盘的 OSD。一个 MGR 活跃，两个备用。
  `polar` 池按 VM 分布三份数据。同一宿主机上的三台 VM 无法承受该宿主机整体故障。

## 实现与实测记录

以下实测记录对应当时的代码版本。K8s 和 OVN 的 Python 入口尚未在真实 ENV 中复跑。

- [Kubernetes 引导](k8s/auto) 使用 kubeadm、containerd 和 Flannel。
  [公共模块](common/context.py) 解析标签，[网络模块](common/network.py) 选择私网 IP，
  [worker 发现逻辑](k8s/discovery.py) 在私网查找 master。
  版本、镜像源和等待上限见 [基础配置](k8s/config.env)。
- [ovn 引导](ovn/auto) 先在 VM 内安装 OVS，再复用基础引导，由 master 应用
  [OVN 清单](ovn/manifests/ovn.yaml)。软件源、桥和等待上限见 [OVN 配置](ovn/config.env)。
- [PostgreSQL 引导](postgresql/bootstrap.py) 在三台 VM 上配置 etcd、Patroni 和 PostgreSQL，
  并检查主备复制。软件源和引导参数见 [PostgreSQL 配置](postgresql/config.env)。
- 2026-12-21 在 `node-254` 分别验证了 [Redis](redis/bootstrap.py)、
  [Harbor](harbor/bootstrap.py) 和旧版文件型 OSD 的 Ceph。七台 VM 均完成自动引导。
  各轮任务、故障切换和恢复记录见 [PROJECT.md 第 11 节](PROJECT.md#11-redisharborceph2026-12-21utc8)。
- 2026-12-19 在 `node-254` 完成双节点 k8s 和 ovn 测试。2026-12-20 在
  `node-254` 和 `node-250` 完成双节点 k8s 测试，跨宿主机 Pod、DNS、Service 访问通过。
  多 worker 仅做过离线模拟。对应代码版本、现场处理、已知限制和复跑条件见 [PROJECT.md](PROJECT.md)。
- 平台契约见 LightStar 仓库的 `docs/automation/SKILL.md`、`docs/automation/polarstar-env/SKILL.md`
  和 `docs/k8s-env.md`。

## 待验证事项

- 限制管理网卡对 API 端口 6443 的访问，检查节点重启恢复和 TTL 到期回收。
- 使用修复后的脚本复跑 ovn 全自动引导，确认 apt 下载、OpenFlow 协商和 `br-ex`。
  当前 OVN 数据库使用 `emptyDir`，需要长期保存配置时应另配持久卷。
- 待平台下发完整成员拓扑后，用明确的成员地址替代 worker 查找 master 时的网段扫描。
- PostgreSQL 已通过同宿主机的停服切换，跨宿主机故障仍待验证。
