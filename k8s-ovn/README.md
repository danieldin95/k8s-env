# k8s-ovn profile（k8s + OVS + OVN）

在 k8s-env 的 `1 master + 1 worker` 基础上增加一套独立的 OVS/OVN：

- **OVS 安装在 VM 内**：每个成员的 VM 用 apt 安装 `openvswitch-switch`，启动 `ovsdb-server` / `ovs-vswitchd`，并建 `br-int`。OVS 不在 Pod 内。
- **OVN 部署在 k8s 上**：`ovn-ovsdb-nb`、`ovn-ovsdb-sb`、`ovn-northd`、`ovn-controller` 都作为 Kubernetes 工作负载运行。
- **OVN 不是 k8s 的 CNI**：Pod/Service 网络仍由 Flannel（`10.244.0.0/16` / `10.96.0.0/12`）负责；OVN 是独立部署在 k8s 上的控制面/转发组件，供 OVN 功能测试使用。
- **namespace 默认 `openstack`**：`OVN_NAMESPACE=openstack`（OpenStack-Helm 约定）；NB/SB/northd/ovn-controller 及清单中的 RBAC、Service 都在这个 namespace。

> 状态：脚本与清单已加入仓库，**尚未在 254 新建 ENV 实测**（按要求先只写脚本）。
> 已做的离线验证：渲染 OpenStack-Helm `ovn` chart、确认镜像内 OVN/OVS 版本、从 254 与 guest 验证镜像源连通、用现有 k8s 节点的 `kubectl --dry-run=client` 校验清单。

## 为什么是 OpenStack-Helm，而不是 Kube-OVN

对「OVN 自己有 k8s 部署方式」的调研结论：OpenStack 社区用 **OpenStack-Helm** 部署 OVN，而不是只能靠 Kube-OVN。

- 仓库：[openstack/openstack-helm](https://github.com/openstack/openstack-helm)，`ovn` chart（2026.2.0，`appVersion: v23.3.0`；本轮基于 commit `4a7bb31`）。
- chart 自带：`ovn-ovsdb-nb` / `ovn-ovsdb-sb` StatefulSet、`ovn-northd` Deployment、`ovn-controller` DaemonSet、NB/SB Service。
- chart 的 ovn-controller 使用**宿主机的 `/run/openvswitch` hostPath**，与「OVS 在 VM 内」的边界天然一致；上游 chart 还要求宿主机有 OVS（原 chart 通过 `dependencies` 等待 openvswitch Pod，本 profile 把等待去掉，因为 OVS 直接在 VM 内）。
- OVN 官方镜像 `quay.io/airshipit/ovn:ubuntu_noble` 实测为 **Ubuntu 24.04 / OVN 24.03.8 / OVS 3.3.9**，与 Ubuntu 24.04 VM 里 apt 的 `openvswitch-switch 3.3.9`、`ovn-* 24.03.8` 版本对齐。
- 不采用 `ovn-kubernetes` / Kube-OVN 的 CNI 模式：它们会把 OVN 绑定为 k8s 网络实现，和本 profile 的「OVN 不是 CNI」目标不同。

## 实现

入口：`project.postCreate = "bash k8s-ovn/postcreate.sh"`。

1. 每个成员先在 VM 内安装并启动 OVS、建 `br-int`、确保 OVS `system-id`。
2. 复用 `k8s/postcreate.sh` 完成 k8s（kubeadm + Flannel）；本 profile 把基础结果行延后（`K8S_BOOTSTRAP_DEFER_RESULT=1`），最终只输出一行 `automation_RESULT rc=0`。
3. master 给节点打 `openstack-network-node=enabled`、`openvswitch=enabled`，`kubectl apply -n openstack -f k8s-ovn/manifests/ovn.yaml`。
4. master 等待 NB/SB/northd/ovn-controller Rollout 完成，并通过 `ovn-sbctl show` 等待两个 chassis 注册；worker 在 OVS 安装并加入 k8s 后结束。
5. 失败时诊断写到 `~/k8s-ovn-logs/`（基础 k8s 仍在 `~/k8s-env-logs/`）。

### 基础 k8s 脚本的两个向后兼容扩展

- `k8s/config.env`：`OVERLAY_SUBNET` / `OVERLAY_MTU` 支持环境变量覆盖，默认值仍是 `10.77.0.0/24` / `1450`；本 profile 用 `10.78.0.0/24`，避免两个 ENV 同时存在时网段重叠。
- `k8s/postcreate.sh`：`K8S_BOOTSTRAP_DEFER_RESULT=1` 时基础 k8s 成功但不打印结果行，由调用方在所有步骤成功后输出一次；未设置时行为不变。

### 清单来源与改动

`manifests/ovn.yaml` 由 OpenStack-Helm `ovn` chart 用 helm 3.16.3 渲染，chart 默认值之外调整：

- 镜像统一为 `quay.nju.edu.cn/airshipit/...`：254 guest 直连 `quay.io` 不稳定，`m.daocloud.io` 没有 `airshipit` 白名单；`quay.nju.edu.cn` 从 254 与 guest 都可访问。镜像中 OVN/OVS 版本见上。
- `ovn-controller` 的 `dependencies` 去掉 `openvswitch` Pod（`requireSameNode`）等待：本 profile 的 OVS 在 VM 内，不存在该 Pod。
- `ovn-ovsdb-nb` / `ovn-ovsdb-sb` Service 改成 `clusterIP: None`（headless）：chart 用 StatefulSet Pod FQDN `ovn-ovsdb-*-0.ovn-ovsdb-*.<ns>.svc.cluster.local` 作为 DB 成员地址，headless Service 才能让该 FQDN 解析。
- 关闭 PVC（`volume.ovn_ovsdb_nb/sb.enabled=false`，DB 数据用 emptyDir）：测试 ENV 无 StorageClass，OVN DB 可随 Pod 重启丢弃；生产/持久化场景应提供 PVC 或 hostPath。
- `ovn_controller` / `ovn_ovsdb_*` / `ovn_northd` 打开 control-plane taint toleration，使 `openvswitch=enabled` 的 master 也能跑 ovn-controller，并允许 OVN 控制面调度到 master。
- `pod.use_fqdn.compute=false`：controller 使用短 hostname，不依赖 guest 的 DNS `hostname -f`。
- `get-gw-enabled` init 容器改用 ovn 镜像（镜像自带 `/usr/local/bin/kubectl`），不再依赖额外的 `ceph-config-helper` 镜像。
- 文件头追加了 `Namespace/openstack`；其余资源来自 chart。

渲染用的 values 覆盖保留在 `manifests/values.yaml`。如需重新渲染：在 openstack-helm 仓库的 `ovn/` 目录执行 `helm dependency build .`，再 `helm template ovn . --namespace openstack -f k8s-ovn/manifests/values.yaml`，然后按上述改动补 `clusterIP: None`、Namespace 和镜像替换等。当前 `manifests/ovn.yaml` 是可直接 `kubectl apply` 的静态快照。

### 网络与存储默认值

- 环境私有 VXLAN：`env.ovn.json` 用 `10.78.0.0/24`、VNI **10002**（10001 是 `k8s-dev` 在用，10000 是 node-254 共享网络 `v1`）。
- OVN 的 geneve 封装默认走 chart 的 `network.interface.tunnel: null`，即 VM 默认路由网卡（管理网卡，`192.168.236.x`）。这与 k8s Flannel 使用的 `10.78.0.0/24` overlay 相互独立；如需 OVN 走 overlay，可在 chart values 里设置隧道网卡后重新渲染（尚未实测）。
- OVN DB、northd、controller 全部在 **k8s 上**；OVS 内核/用户态进程在 **VM 内**。
- Ubuntu apt 源默认切到 `http://mirrors.nju.edu.cn/ubuntu`（`UBUNTU_MIRROR`）：254 guest 访问 `archive.ubuntu.com` 经常 read reset / 超时（本轮首次实跑即因此 apt update 失败）；设为空可保持镜像源。
- Kubernetes apt 源默认用 `https://mirrors.aliyun.com/kubernetes-new/core/stable/v1.38/deb/`（`KUBE_APT`）：guest 从 `pkgs.k8s.io` 取 `Release.key` 偶发失败（本轮 worker 实测）；Aliyun 镜像仍提供 `1.38.0-1.1`。

## 使用

1. 用 `env.ovn.json` 创建（`name=k8s-ovn-dev`；不要与已有环境重名，VNI 10002 未被占用）：

   ```bash
   POLARSTAR_URL=https://100.100.5.254:10011 LIGHTSTAR_TOKEN=... \
     python3 ../docs/automation/polarstar-env/scripts/run_env.py run env.ovn.json --timeout 3600
   ```

2. 查看成员日志：`GET /api/v1/cluster/environments/k8s-ovn-dev/log?member=master` / `?member=worker`；master 应在 OVN 就绪后才输出结果行。
3. master 上验证：

   ```bash
   kubectl get nodes -o wide                 # 两节点 Ready；带 openstack-network-node/openvswitch 标签
   kubectl -n openstack get pods -o wide     # nb/sb/northd/controller 都 Running
   POD=$(kubectl -n openstack get pod -l component=ovn-controller -o jsonpath='{.items[0].metadata.name}')
   kubectl -n openstack exec "$POD" -- ovn-sbctl --db=tcp:ovn-ovsdb-sb.openstack.svc.cluster.local:6642 show
   # 期望看到两台 Chassis（k8s-ovn-dev-master / k8s-ovn-dev-worker）
   sudo ovs-vsctl show                       # VM 内 OVS 存在 br-int
   ```

`ovn-nbctl` / `ovn-sbctl` 也可以从 northd/controller Pod 里直接执行；`ovn-nb` / `ovn-sb` 的 ClusterIP Service 只用于集群内访问（未暴露 NodePort）。

## 未验证 / 注意

- 本轮未创建 `k8s-ovn-dev` ENV；首次实跑需要验证：镜像拉取、chart 的 NB/SB FQDN、controller 通过 hostPath 访问 VM OVS、chassis 数量与等待时间。
- `quay.nju.edu.cn` 是外部镜像源；如不可用，需要将清单里的镜像改到一个 guest 可达的 registry 再 apply。
- OVN DB 使用 emptyDir；删 Pod 会丢失 OVN 逻辑网络配置。
- 未能确认 OpenStack-Helm chart 的 `ovn-controller` 在「OVS 在 VM、但 controller 在 Pod」下所有 init 行为（例如 `kubectl annotate node`、OVS system-id 同步）；首次实测如失败，优先看 `~/k8s-ovn-logs/ovn-diagnostics.txt` 与 `kubectl -n openstack describe pod`。
- 这里只部署 OVN 控制面/控制器，**没有**把 OVN 接成 k8s CNI，也没有创建逻辑交换机/端口；需要业务侧用 `ovn-nbctl` 等自行创建。
