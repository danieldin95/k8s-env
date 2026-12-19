# k8s-env 自动化档案

> 只记录本项目相关事实与实测结论；平台契约（bootstrap、postCreate、结果判定）见
> [../../docs/automation/SKILL.md](../../docs/automation/SKILL.md)。设计见
> [../../docs/k8s-env.md](../../docs/k8s-env.md)。
>
> **当前状态：目录骨架（2026-12-19），尚未在真实 ENV 上实测；标注 `<TBD>` 的项在 Phase 0 Spike 后填写。**

## 1. 标识

| 项 | 值 |
| --- | --- |
| 项目 / 仓库 | `k8s-env`（本目录；独立成库时把此仓库 URL 填在这里） |
| 自动化脚本目录 | `.star/k8s/`（自定义 `postCreate` 入口，不使用 `.star/auto/`） |
| 入口 | `project.postCreate = "bash .star/k8s/postcreate.sh"` |
| 默认 ref | `main`（TBD：按实际仓库分支） |
| 环境名 | `k8s-dev`（`.star/env.json`；可按批次改名） |
| 模板 | `<TBD>`：Ubuntu 24.04，建议 ≥2 vCPU / 4 GiB / 40 GiB，登录用户可 sudo |
| 部署密钥 | `<TBD>`：节点上已存在的 deploy key secret 名（示例 `k8s-env-read`） |
| Token | `<TBD>`：`env-automation`（`catalog:r` + `env:rw`），明文不入库 |
| ENV TTL | 默认 `4h`（`.star/env.json` 的 `ttl`；CLI 无 `--ttl`） |

## 2. 参数

默认值在 [k8s/config.env](k8s/config.env)；在 Phase 0 实测后固定：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `K8S_VERSION` | `v1.38.0` | kubeadm/kubelet/kubectl 同版本；以实际稳定版为准 |
| `KUBE_APT` | `https://pkgs.k8s.io/core:/stable:/v1.38/deb/` | 可换内网/镜像站 |
| `IMAGE_REPO` | `registry.k8s.io` | 写入 `ClusterConfiguration.imageRepository`；与 containerd sandbox/pause 对齐 |
| `POD_CIDR` | `10.244.0.0/16` | 与 vendored Flannel 的 `Network` 一致 |
| `SERVICE_CIDR` | `10.96.0.0/12` | 避开 overlay 与管理网段 |
| `OVERLAY_SUBNET` / `OVERLAY_MTU` | `10.77.0.0/24` / `1450` | 与 ENV 私有 VXLAN 一致；Flannel `Backend.MTU` 为 1450（pod MTU 1400） |
| `JOIN_PORT` | `18080` | master 临时 rendezvous，仅绑 overlay IP |
| `JOIN_TOKEN_TTL` | `60m` | join token；join 后由 master 删除 |
| `WAIT_JOIN_SECONDS` | `1800` | worker 等 join.json 上限 |
| `WAIT_READY_SECONDS` | `1200` | master 从 token 创建起等两节点 Ready 上限 |

## 3. 入口与超时

- 模式：自定义命令 `bash .star/k8s/postcreate.sh`（平台不运行内置阶段 runner）。
- 就绪：脚本退出 0 = bootstrap `post-create done`；成功时每个成员输出唯一 `automation_RESULT rc=0`。
- 自定义命令没有平台内置超时：所有长步骤（apt、镜像拉取、`kubeadm init/join`）必须套 `timeout`，脚本设置全局 deadline。
- 预算：worker 等 join 30 分钟；master 等 Ready 20 分钟；整体约 30–50 分钟（TBD 实测后校准）。
- 失败：输出诊断到 `~/k8s-env-logs/` 并退出非 0；ENV 保留现场，由 TTL 或手动删除回收。

## 4. 网络与环境特化

只在**实测确认**后填写；未确认的保持“无”。

| 症状 | 本环境处置 |
| --- | --- |
| 容器/节点 DNS（systemd-resolved stub） | `<TBD>：是否设 KubeletConfiguration.resolvConf=/run/systemd/resolve/resolv.conf` |
| Flannel 选卡 | 已 vendored `FLANNELD_IFACE=status.hostIP`；`<TBD>：实测生效，subnet.env FLANNEL_MTU=1400` |
| 镜像仓库 | `<TBD>：镜像站地址；替换 flannel.yaml 内 ghcr.io 镜像；containerd pause/sandbox 来源` |
| 包仓库 | `<TBD>：Ubuntu archive / KUBE_APT 镜像站` |
| 工具链下载 | `<TBD>：是否需要离线预置（ctr images import / imagePullPolicy）` |
| 子模块 | 无 |

## 5. 产物与成功判据

| 项 | 值 |
| --- | --- |
| 日志 | bootstrap 输出进入串口与 `/var/log/star-bootstrap.log`（平台自动） |
| 诊断目录 | `~/k8s-env-logs/`（TBD：最终脚本采集清单） |
| 控制台摘要行 | `automation_RESULT rc=0`（每个成员唯一一行，仅成功时） |
| 就绪判据 | 两成员 `stage=post-create state=done` 且各出现唯一 `automation_RESULT rc=0` |
| 集群判据 | `kubectl get nodes -o wide` 两节点 Ready 且 INTERNAL-IP 为 overlay |

## 6. 时间线（实测，单次全量）

| 阶段 | 耗时 |
| --- | --- |
| 建机（ct- 任务） | `<TBD>` |
| 主机准备 + apt | `<TBD>` |
| kubeadm init + CNI + 等 Ready | `<TBD>` |
| worker join | `<TBD>` |
| 合计 | `<TBD>` |

## 7. 已知坑与待验证项

| 现象/风险 | 原因 | 处置 / 状态 |
| --- | --- | --- |
| Flannel 走默认路由网卡 | `--iface` 默认取默认路由接口 | vendored 清单注入 `FLANNELD_IFACE=status.hostIP`；**待实测** |
| pod 大包丢失 | overlay 1450 + Flannel VXLAN 封装 | `Backend.MTU: 1450` → pod MTU 1400；**待实测** `FLANNEL_MTU=1400` |
| kubelet/node IP 变管理 IP | 未设 `node-ip` / `advertiseAddress` | 模板经 `kubeletExtraArgs` 与 `localAPIEndpoint` 固定 overlay IP；**待实测** |
| containerd 2.x 配置差异 / sandbox 不一致 | Ubuntu 24.04 为 containerd 2.x | `containerd config default` 后修改；与 pause 对齐；**待实测** |
| CoreDNS 解析异常 | systemd-resolved stub `127.0.0.53` | 视实测设置 `resolvConf`；**待实测** |
| apiserver 在管理网卡 6443 可达 | kubeadm 默认 bind 0.0.0.0 | 至少管理网卡 deny 6443；或实测后 bind-address 收紧 |
| join token 进日志 | `kubeadm init` 打印默认 join 命令 | `--skip-token-print` + root-only 日志 + 清理默认 token；**待实测** |
| worker 先于 master 启动 | 成员串行创建、bootstrap 并发 | worker 轮询 + 总超时；**待实测** |
| 外部 SSH 地址不可达 | `/ssh` 的 IP 来自 guest-agent，双网卡可能是管理或 overlay | 从可路由宿主访问或平台控制台；不在 MVP 保证 |
| 单独删成员致 ENV degraded | 成员删除语义 | 不单独删成员；整 ENV 删除重建 |

## 8. 维护

- 维护者：`<TBD>`
- 最后验证：尚未验证（仅设计/骨架）；LightStar 2.1.0，2026-12-19
- 设计依据：`../docs/k8s-env.md`（含 spike 清单、验收清单 A1–A10、风险）
