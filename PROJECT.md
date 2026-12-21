# polar-env 自动化档案

> 只记录本项目相关事实与实测结论；平台契约（bootstrap、postCreate、结果判定）见
> lightstar 仓库的 `docs/automation/SKILL.md`，设计见 `docs/k8s-env.md`（本独立仓库里这两个链接需按 lightstar 仓库路径阅读）。
>
> **实测索引**　K8s 见第 8 节，OVN 见第 9 节，PostgreSQL 见第 10 节，Redis、Harbor、Ceph 见第 11 节。

七个 profile 共用 `common/`。按样例的 `project.postCreate` 指定入口。
历史实测对应所列提交，K8s 和 OVN 的 Python 入口尚未复跑。

## 1. 标识（以 k8s 为例）

| 项 | 值 |
| --- | --- |
| 项目 / 仓库 | `git@github.com:danieldin95/polar-env.git`（原 `k8s-env`） |
| 自动化脚本目录 | `k8s/` 负责部署，`.star/auto/` 负责显示使用说明 |
| 入口 | `project.postCreate = "k8s/auto"` |
| 默认 ref | `main` |
| 环境名 | `k8s-dev`（`env.json`；可按批次改名） |
| 节点 | `node-254`（两个成员均放该节点） |
| 模板 | `u24c4g`：4 vCPU / 4096 MiB / 40 GiB / 用户 `ubuntu` / 网络 `virbr0`；image `ubuntu-24.04` |
| 镜像 | `ubuntu-24.04`：`noble-server-cloudimg-amd64.img`（580M；sha256 `8b30889c4dd7210ebb9a875fb57ea0a678064afcbeea2c73fc921352dacf8757`），datastore `datastore@01`，默认用户 `ubuntu` |
| 部署密钥 | `go`（node-254 已有 `ssh_deploy_key`；对本仓库 preflight 通过） |
| 网络 | 私有 VXLAN `k8s-net`：`10.77.0.0/24`、MTU 1450、VNI **10001**；master `.2`、worker `.3` |
| Token | 环境 owner 为 `admin`；创建/操作使用 admin 凭据或 `env-automation`，明文不入库 |
| ENV TTL | `4h`（`env.json`；CLI 无 `--ttl`） |

## 2. 参数

默认值在 [k8s/config.env](k8s/config.env)；254 实测后固定如下：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `K8S_VERSION` / `K8S_PKG_SUFFIX` | `v1.38.0` / `1.1` | apt 包 `1.38.0-1.1`；与 `KUBE_APT` 的 v1.38 仓库一致 |
| `KUBE_APT` | `https://pkgs.k8s.io/core:/stable:/v1.38/deb/` | guest 可达，实测安装成功 |
| `IMAGE_REPO` | `m.daocloud.io/registry.k8s.io` | guest 直连 `registry.k8s.io` 会跳 `us-west2-docker.pkg.dev` 并超时；此镜像可用（apiserver/controller-manager/scheduler/kube-proxy/etcd/pause 已实测） |
| `DNS_IMAGE_REPO` | `registry.aliyuncs.com/google_containers` | m.daocloud.io 对单路径 `registry.k8s.io/coredns:v1.15.0` 返回 403；Aliyun 的 `coredns:v1.15.0` 可用 |
| `FLANNEL_IMAGE_REPO` | `m.daocloud.io/ghcr.io/flannel-io` | guest 直连 ghcr.io 不可用；flannel / flannel-cni-plugin 已实测 |
| `POD_CIDR` | `10.244.0.0/16` | 与 vendored Flannel 的 `Network` 一致 |
| `SERVICE_CIDR` | `10.96.0.0/12` | 避开 overlay（10.77.0.0/24）与管理网段 |
| `OVERLAY_SUBNET` / `OVERLAY_MTU` | `10.77.0.0/24` / `1450` | 与 ENV 私有 VXLAN 一致；容器内 `/run/flannel/subnet.env` 实测 `FLANNEL_MTU=1400` |
| `JOIN_PORT` | `18080` | master 临时 rendezvous，仅绑 overlay IP |
| `JOIN_TOKEN_TTL` | `60m` | join token；master 在节点 Ready 后删除（日志：`join token deleted`） |
| `WAIT_JOIN_SECONDS` | `1800` | worker 等 join.json 上限 |
| `/etc/polar` 的 `nodes` | 平台自动注入 | 总实例数（2–16），包含 1 个 master。OVN 的 chassis 目标数与其一致 |
| `WAIT_READY_SECONDS` | `1200` | master 从 token 创建起等待预期节点 Ready 的上限 |
| `GLOBAL_BUDGET_SECONDS` | `3600` | 脚本全局预算 |
| `KUBELET_RESOLV_CONF` | 留空（自动） | 实测 `/etc/resolv.conf` 为 systemd-resolved stub，脚本自动设为 `/run/systemd/resolve/resolv.conf` |

## 3. 入口与超时

未配置独立自动化仓库且 `project.postCreate` 留空时，内置 runner 执行
[`.star/auto/30-case.sh`](.star/auto/30-case.sh)，将七个 profile 的使用说明写入
引导日志和默认的 `~/star-auto.log`。结果行由 runner 输出，仅表示说明脚本的执行结果。
此模式不部署集群。下文的就绪判据适用于显式填写部署入口的环境。

- 模式：自定义命令 `k8s/auto`（平台不运行内置阶段 runner）。
- 就绪：脚本退出 0 = bootstrap `post-create done`；成功时每个成员输出唯一 `automation_RESULT rc=0`。
- 自定义命令没有平台内置超时：所有长步骤（apt、镜像拉取、`kubeadm init/join`）套 `timeout`，脚本设置全局 deadline。
- 实测预算：master 约 9 分 25 秒、worker 约 7 分 37 秒；等待上限（30 分钟 join / 20 分钟 Ready）留有余量。
- 失败：输出诊断到 `~/k8s-env-logs/` 并退出非 0；ENV 保留现场，由 TTL 或手动删除回收。
- 失败现场：master 端 `kubeadm-init.log` 为 root-only，同目录另有脱敏副本；token 不写日志。

## 4. 网络与环境特化（实测）

| 症状 | 本环境处置 |
| --- | --- |
| 容器/节点 DNS（systemd-resolved stub） | 检测到 `127.0.0.53` stub，自动在 KubeletConfiguration 设置 `resolvConf: /run/systemd/resolve/resolv.conf`；pod 内 `nslookup kubernetes.default.svc.cluster.local` 解析到 `10.96.0.1` |
| Flannel 选卡 | vendored 清单注入 `FLANNELD_IFACE=status.hostIP`；`flannel.1` 为 `local 10.77.0.2`，Flannel pod 在 `kube-flannel` 命名空间 Running |
| 镜像仓库 | 见 §2：kube 控制面用 m.daocloud.io，CoreDNS 用 Aliyun，Flannel 用 m.daocloud.io/ghcr.io；测试 pod 镜像 `m.daocloud.io/docker.io/library/busybox:1.36` 可用 |
| 包仓库 | Ubuntu archive 与 pkgs.k8s.io 均可达（apt update/install 实测成功） |
| 工具链下载 | 未走离线预置；镜像站足够 |
| 子模块 | 无 |

## 5. 产物与成功判据

| 项 | 值 |
| --- | --- |
| 日志 | bootstrap 输出进入串口与 `/var/log/star-bootstrap.log`（平台自动） |
| 诊断目录 | `~/k8s-env-logs/`（run.log、apt.log、kubeadm 日志/脱敏副本、diagnostics.txt、summary-master/worker.txt 等） |
| 控制台摘要行 | `automation_RESULT rc=0`（每个成员唯一一行，仅成功时） |
| 就绪判据 | 各成员 `stage=post-create state=done` 且各出现唯一 `automation_RESULT rc=0`。master 等待本环境的 master 和 worker 达到预期数量并全部 Ready |
| 集群判据 | `kubectl get nodes -o wide` 各节点 Ready，INTERNAL-IP 为 overlay，kubelet 版本 `v1.38.0`，运行时 `containerd://2.2.1` |

每台虚机从 `/etc/polar` 读取 `master=true` 或 `worker=true`，从 `lightstar.io/cluster-environment`
读取共用环境名，从 `nodes` 读取总实例数。hostname 仅用作节点名称。
`bash tests/members.sh` 离线覆盖角色判断、环境名提取、join 配置、节点就绪及 OVN 计数。
下文实机记录均为单 worker 场景。

## 6. 时间线（实测，2026-12-19）

| 阶段 | 耗时 |
| --- | --- |
| 建机（ct- 任务） | 13 秒（10:13:37→10:13:50 UTC） |
| master bootstrap（主机准备 → init → CNI → 等 Ready） | 约 9 分 25 秒（10:15:57→10:25:22 UTC） |
| worker bootstrap（主机准备 → join → 本机检查） | 约 7 分 37 秒（10:16:06→10:23:43 UTC） |
| 创建 ENV 到两节点 Ready | 约 12 分钟 |

## 7. 已知坑与验证结果

| 现象/风险 | 原因 | 处置 / 状态 |
| --- | --- | --- |
| `kubeadm init` 前误报 partial control plane | kubelet 包自带 `/etc/kubernetes/manifests/.kubelet-keep` | 检查改为只把 `*.yaml` 静态 Pod 清单当残留；**已修复并实测通过** |
| ENV 创建报 `segment_conflict` / VNI 冲突 | node-254 已有共享网络 `v1`（VNI 10000）；私有网段自动分配也取到 10000 | `env.json` 显式写 `vni: 10001`；**已实测通过** |
| kubeadm 拉 `registry.k8s.io` 镜像超时 | guest 被跳转到 `us-west2-docker.pkg.dev`，IPv4 也超时 | 控制面改用 `m.daocloud.io/registry.k8s.io`；**已实测通过** |
| CoreDNS 镜像 403 | `m.daocloud.io/registry.k8s.io/coredns:v1.15.0` 返回 403 | 单独用 `registry.aliyuncs.com/google_containers`；**已实测通过** |
| Flannel/CNI 镜像不可达 | guest 直连 ghcr.io 失败 | `FLANNEL_IMAGE_REPO=m.daocloud.io/ghcr.io/flannel-io`；**已实测通过** |
| pod 大包丢失 | overlay 1450 + Flannel VXLAN 封装 | `Backend.MTU: 1450` → pod MTU 1400；`FLANNEL_MTU=1400`；跨节点 ping 1372 字节 0% 丢包；**已实测通过** |
| kubelet/node IP 变管理 IP | 未设 `node-ip` / `advertiseAddress` | 模板固定 overlay IP；两节点 INTERNAL-IP 正确；**已实测通过** |
| containerd 2.x 配置差异 / sandbox 不一致 | Ubuntu 24.04 为 containerd 2.2.1 | 脚本自动适配 1.x/2.x 配置并把 sandbox 对齐 pause 3.10.2；**已实测通过** |
| CoreDNS 解析异常 | systemd-resolved stub `127.0.0.53` | 自动设置 `resolvConf`；**已实测通过** |
| join token 进日志 | `kubeadm init` 默认打印 join 命令 | `--skip-token-print` + root-only 日志 + 启动前清理默认 token；日志确认 `join token deleted` |
| apiserver 在管理网卡 6443 可达 | kubeadm 默认 bind `0.0.0.0` | 未收紧；建议管理网卡 deny 6443 或实测后设置 `apiServer.extraArgs bind-address`（仍是待办风险） |
| 外部 SSH 地址不可达 | `/ssh` 的 IP 来自 guest-agent，双网卡可能是管理或 overlay | 本轮从 254 宿主经管理 IP 访问验证；不改 MVP 边界 |
| 节点重启恢复 | 未做实测 | 待办；脚本已 `systemctl enable containerd kubelet` |
| 单独删成员致 ENV degraded | 成员删除语义 | 不单独删成员；整 ENV 删除重建 |
| 多次管理面重启（部署新版本） | 254 PolarStar 在测试窗口内被其他部署重启 | ENV 的 guest 与 bootstrap 不受影响；日志 API 短暂不可用后恢复 |

## 8. 验收记录（2026-12-19）

- ENV：`k8s-dev`，state `ready`，owner `admin`，创建 10:13:44 UTC，到期 14:13:37 UTC；成员 `k8s-dev-master`（10.77.0.2）、`k8s-dev-worker`（10.77.0.3）。
- Bootstrap：master / worker 均 `stage=post-create state=done rc=0`，各自唯一 `automation_RESULT rc=0`；master 日志确认 `kubeadm init succeeded`、`join token deleted`、InternalIP 检查通过、`flannel: FLANNEL_MTU=1400`。
- 集群：两节点 Ready；`kube-system`（etcd/apiserver/controller-manager/scheduler/kube-proxy/CoreDNS）与 `kube-flannel` Pod 全部 Running。
- 网络：跨节点 pod 互 ping（1372 字节）0% 丢包；服务 DNS 解析正常。测试 namespace 已删除。
- 清理：`u24-probe` 探测环境、首个失败环境已删除；首个失败环境由 VNI 冲突造成，见 §7。

### 8.1 跨宿主机验证（2026-12-20）

- PolarStar API 创建 `k8s-cross-1220`，使用项目版本 `b8e10b6`、`u24c4g` 模板、私有 VXLAN `10.77.0.0/24`、VNI 10023、MTU 1450。master 位于 `node-254`，worker 位于 `node-250`。管理面建机 11 秒，从提交到两节点 Ready 约 10 分 19 秒。
- 两端 `post-create done`，各输出一次 `automation_RESULT rc=0`。Kubernetes v1.38.0、containerd 2.2.1。两个节点 InternalIP 分别为 `10.77.0.2` 和 `10.77.0.3`，API 地址为 `https://10.77.0.2:6443`。
- 两端 Flannel MTU 1400。测试 Pod `10.244.0.2` 与 `10.244.1.4` 互 ping，1372 字节负载双向各 5 次，零丢包。两端解析集群 DNS 成功，master Pod 经 Service 域名和 ClusterIP 访问 worker HTTP 服务均成功。
- 现场发现 kubeadm 输出单个 `BootstrapToken` 对象时，旧解析器将列表视为空。短时 join 令牌已自动删除，默认令牌仍存在。现场已删除默认令牌并确认剩余数量为零。另一个问题是 worker 完成注册时 Flannel 文件尚未生成，摘要采集触发了 ERR trap，稍后文件正常生成。
- 清理了测试命名空间、整个 ENV、跨节点私有网段及临时分发到 `node-250` 的镜像和模板。复跑前需重新准备该节点的目录资源。
- 后续修复通过 `bash tests/bootstrap.sh` 离线验证，覆盖对象流、数组、空结果、查询失败、删除后复查及 Flannel 文件缺失和就绪两种状态。本次实机结果对应修复前的版本。

## 9. ovn profile（2026-12-19 实跑通过）

- 目标：OVS 安装在 VM 内；OVN 控制面/控制器部署在 k8s 上；OVN 不是 k8s CNI，Flannel 继续负责 Pod/Service 网络。
- 部署方式调研：OpenStack 社区使用 **OpenStack-Helm `ovn` chart**（`openstack/openstack-helm`，本轮基于 2026-12-18 的 commit `4a7bb31`；chart 2026.2.0 / appVersion `v23.3.0`）部署 `ovn-ovsdb-nb/sb`、`ovn-northd`、`ovn-controller`；不是 Kube-OVN / ovn-kubernetes CNI。chart 的 ovn-controller 通过 hostPath 使用宿主机 `/run/openvswitch`，契合「OVS 在 VM 内」。
- 镜像：`quay.io/airshipit/ovn:ubuntu_noble` 实测为 Ubuntu 24.04 / OVN 24.03.8 / OVS 3.3.9；与 VM 内 Ubuntu 24.04 的 `openvswitch-switch 3.3.9`、`ovn-* 24.03.8` 对齐。254 guest 直连 quay.io 不稳定、`m.daocloud.io` 不镜像 airshipit；本轮用 `quay.nju.edu.cn/airshipit/...`（从 254 与 guest 均可达，已实际拉取 ovn/kubernetes-entrypoint 镜像；ceph-config-helper 已用 ovn 镜像替代）。
- 文件：`ovn/{auto,config.env,README.md,manifests/ovn.yaml}`、`env.ovn.json`；样例环境 `ovn-dev`、`10.78.0.0/24`、VNI 10002。
- 基础 k8s 脚本扩展（向后兼容）：`OVERLAY_SUBNET`/`OVERLAY_MTU` 支持环境变量覆盖；`K8S_BOOTSTRAP_DEFER_RESULT=1` 时延后结果行。
- 清单改动：镜像源、去掉对 openvswitch Pod 的启动依赖、NB/SB Service 改 headless（Pod FQDN 可解析）、关闭 PVC（emptyDir）、打开 control-plane toleration、使用短 hostname、get-gw-enabled 使用 ovn 镜像、加 `Namespace/openstack`（`OVN_NAMESPACE` 默认 `openstack`）。
- **验证（2026-12-19 晚，双节点环境）**：创建 14:47:52 UTC、到期 18:47:45 UTC；worker `post-create done` 14:55:18 UTC、master `post-create done` 15:03:01 UTC；两成员各 1 行 `automation_RESULT rc=0`；两节点 Ready；`openstack` 命名空间 NB/SB/northd + 2 个 ovn-controller 全部 1/1 Ready；`ovn-sbctl` 两台 Chassis（master/worker，encap 管理 IP 192.168.236.141 / .178）；VM 内 OVS 3.3.9、`br-int`、`br-ex`。
- **首次实跑踩坑与修复**：
  - Ubuntu `archive.ubuntu.com` 在 254 guest 反复 read reset → `UBUNTU_MIRROR=mirrors.nju.edu.cn`。
  - `pkgs.k8s.io` 取 `Release.key` 偶发失败 → `KUBE_APT=mirrors.aliyun.com/kubernetes-new/...`。
  - 92MB Kubernetes 包下载很慢（~50-100KB/s，1200s 超时）→ profile 把 `TIMEOUT_APT_INSTALL` 提到 2400s、`GLOBAL_BUDGET_SECONDS` 5400s；本次验证在 254 并行下载并临时预置 5 个 `.deb` 到 guest apt cache、提前切 apt 源（非仓库逻辑），所以启动耗时不是纯脚本耗时。
  - OVN 24.03 controller 要 OpenFlow 1.5；初始 `br-int` 固定 `protocols=OpenFlow13` → `br-int.mgmt` 报 `peer supports version 0x04`、controller 永不 Ready；改为清空桥协议（现场执行并写回脚本）。
  - chart 默认 `ovn-bridge-mappings=external:br-ex`，缺 br-ex 会持续告警 → 在 VM 内建空 `br-ex`。
  - controller Pod 在修协议前 liveness 失败重启 1 次；修后 Ready。下次用修复后的 main 重建应不再重启。
- 已知/待定：OVN DB 为 emptyDir（重启丢失逻辑配置）；OVN geneve 默认走管理网卡（chart `network.interface.tunnel: null`），未改为 overlay；`ovn-*` 版本/镜像源若变化需重新渲染清单；OVN 未接成 CNI，未创建逻辑交换机/端口。

## 10. postgresql profile（2026-12-20）

- [env.postgresql.json](env.postgresql.json) 启动三个 Ubuntu 24.04 成员，按顺序填写
  `postgresql=true` 和 `index=1` 至 `index=3`，统一执行 `postgresql/auto`。
  私网为 `10.79.0.0/24`，MTU 1450，VNI 示例 10003。脚本校验地址 `.2`、`.3`、`.4`。
- [引导逻辑](postgresql/bootstrap.py) 直接使用 VM 中的 PostgreSQL 16、Patroni 和 etcd。
  首次签发节点证书依赖隔离私网。三端 etcd 健康、一个主库和两个流复制备库就绪、
  两台备库读到探测数据后，各成员才输出成功标记。引导总预算 3600 秒。
- `node-254` 实测 `6cac8a7`，任务 `ct-7e18a4bd1f6fc725`。控制台使用 `u24c4g-1`、TTL 1 天、
  VNI 10003 和本次登录公钥。建机请求 15:47:41 UTC，最后一台于 15:51:20 UTC 完成。
  三台均为 `stage=post-create state=done rc=0`，各一条 `automation_RESULT rc=0`。
- PostgreSQL 16.16，三个 etcd 端点健康。停止初始主库 pg1 的 `polar-patroni` 后，
  约 8.5 秒确认 pg3 可写。pg1 重启后以备库身份重新加入。pg1、pg2 均为 streaming，
  切换前后写入均在三台读回，测试表已删除。此轮未模拟宿主机宕机。
- 离线测试 `python3 -B tests/test_postgresql.py`，端口、证书和诊断见
  [PostgreSQL 文档](postgresql/README.md)。

## 11. Redis、Harbor、Ceph（2026-12-21，UTC+8）

三套环境分别创建于 `node-254`。各 VM 使用 `u24c4g-1`，Ubuntu 24.04 amd64，
4 vCPU、4 GiB 内存、40 GiB 磁盘。控制台 TTL 1 天，登录公钥通过表单单独添加。
三份 JSON 默认 TTL 4 小时，不附带任何登录公钥。集群成员均在同一宿主机。
另用 README 的临时请求脚本分别读取六份样例，核对结果只增加顶层 `sshKeys`。
在 redis-dev、ceph-check 和 harbor-final 的七台 VM 上核对 ubuntu 用户的
`authorized_keys`，每台均只有本次选择的那把公钥。K8s 和 OVN 未重建集群。

### Redis

- `redis-dev`，任务 `ct-2efc5d5a6d46a898`，`dcd43b0`，`10.80.0.0/24`，VNI 10004。
  00:21:23 创建，00:24:16 三台均完成 post-create，各有唯一 `automation_RESULT rc=0`。
- Redis 7.0.15。写入第一笔探测数据，两个从库读回后停止 redis1 的 `polar-redis`，
  保持本机 Sentinel 在线。约 12.1 秒后观察到三个 Sentinel 一致指向 redis3，
  且 redis2 已连接新主库。再次写入并读回，恢复 redis1 后确认其以从库身份加入。
  三端读回新值，删除测试键。三台 `CKQUORUM` 均确认 3 个可用 Sentinel。
- 三台 Redis 和 Sentinel 均拒绝匿名命令，口令文件属主 root、权限 0600，
  临时分发端口 18082 已关闭。此次停服切换由验收人员在引导成功后单独触发。

### Harbor

- 首轮 `harbor-dev` 用 `dcd43b0` 下载离线包时连接中断。`70f1c7d` 改为分段重试，
  校验整个归档的 SHA-256 后再解包。在 `harbor-check` 上下载成功，组件健康，登录成功，
  但推送时 Docker 请求 `/service/token` 报证书不受信任，post-create 失败。
- 现场为 Docker 守护进程补充专用 CA 目录后，重新执行镜像推拉检查通过。
  `272e892` 在加载镜像前配置该目录并重启 Docker，无需关闭 TLS 校验。
- 用 `272e892` 全新创建 `harbor-final`，任务 `ct-2504501f5f6c2c6b`，
  `10.81.0.0/24`，VNI 10025。00:49:46 创建，01:06:09 自动完成 post-create，
  仅一条 `automation_RESULT rc=0`。引导中完成 HTTPS 登录、推送、删除本地镜像、
  重新拉取和镜像 ID 比对，全程无需手工干预。
- 复查 Harbor v2.16.0，健康接口报告的 7 个组件和 Docker 的 9 个容器均为 healthy。
  nginx 仅在 `10.81.0.2` 发布 80 和 443，匿名访问 `/v2/` 返回 401。
  再次登录并拉取 `library/polar-probe:latest`，仓库 API 与本地清单摘要一致。

### Ceph

当前样例通过 `dataDisks` 为每台 VM 添加一块 8 GiB 数据盘。引导只使用序列号为
`polar-data-1` 的空白整盘。这一版仅做本地测试。以下实测对应之前的文件型 OSD。

- 首轮 `ceph-dev` 用 `dcd43b0` 引导。Ceph 19.2.3 遇到非空 MON 目录时跳过初始化，
  命令仍返回 0。另有 MGR 备用数量在状态 JSON 中使用 `num_standbys` 的差异。
  首轮现场修复后仅用于调试。`70f1c7d` 将临时输入移至独立目录，检查实际生成的
  MON 数据库和 keyring，同时关闭不安全的 global ID reclaim，兼容两种 MGR 计数。
- 以 `70f1c7d` 创建全新的 `ceph-check`，任务 `ct-a2b130bc8ad4a2bf`，
  `10.82.0.0/24`，VNI 10016。00:30:03 创建，00:34:20 三台全部完成 post-create，
  每台各一条 `automation_RESULT rc=0`。三个 MON 达成 quorum，一个 active 和两个
  standby MGR，三个 OSD up/in。确认每台 OSD 使用一个 8 GiB 普通文件，分发端口 18083 已关闭。
- `polar` 池三副本，最小副本数 2。三端 RADOS 探测通过。在 ceph1 导入 1 MiB 随机
  RBD 镜像，ceph2、ceph3 分别导出，内容逐字节一致。测试镜像已删除。
- 引导完成后停止 ceph3 上的 osd.0，确认 PG 降级时旧对象可读且可覆盖写入。
  恢复 osd.0 后 33 个 PG 全部 active+clean，三端 `HEALTH_OK`，读回新值后删除探测对象。
  未模拟宿主机宕机或磁盘损坏。

## 12. VM 开发机（待实机验证）

[env.vm.json](env.vm.json) 在 `node-254` 使用 `u24c4g-1`，单成员 `vm1`，标签
`vm=true`，TTL 4 小时。只用管理网，沿用模板的 apt 源。`vm/auto` 总预算 1800 秒，
更新 apt 索引和安装软件分别限时 300 秒、1200 秒。登录用户在 `~/src` 下完成编译和
虚拟环境检查。日志及复查方法见 [VM 开发机说明](vm/README.md)。

## 13. 维护

- 维护者：daniel
- 最近验证在 2026-12-21 的 node-254 上进行，各环境的提交、范围和现场处理见第 8 至 11 节。
- 设计依据：lightstar 仓库 `docs/k8s-env.md`（含 spike 清单、验收清单 A1–A10、风险）
- 复跑前按 [Create Env 填写步骤](README.md#create-env-填写步骤) 确认目标节点、模板、VNI 和项目 ref。
