#!/usr/bin/env bash
# The platform runner owns the result marker. This stage only prints help.
set -eu

cat <<'GUIDE'
polar-env 使用说明
Post-create commands 留空时只显示本说明，未部署集群。
部署时每个 ENV 选择下列一套配置，所有成员共用同一个入口。

Create Env 公共设置
  Image 选 ubuntu-24.04，示例模板 u24c4g（4 vCPU、4 GiB 内存、40 GiB 磁盘）。
  初始用户需能执行 sudo -n，预装 Python 3、Bash 和 timeout。
  管理网负责 DNS 和出网。新建私有 vxlan-mesh，勾选全部成员，MTU 1450。
  下列 VNI 仅为示例，请选空闲值或让平台分配。nodes 标签由平台写入。

1. k8s  ·  Kubernetes + containerd + Flannel  ·  env.json
  Post-create commands  k8s/auto
  私网  k8s-net  10.77.0.0/24  VNI 10001
  成员  master  master=true  10.77.0.2
        worker  worker=true  10.77.0.3
  可添加 worker，每台填 worker=true。共 1 个 master 和 1–15 个 worker。
  在 master 上检查所有节点均为 Ready，InternalIP 应为私网地址。
    kubectl --request-timeout=15s get nodes -o wide

2. ovn  ·  Kubernetes + VM 内 OVS + 独立 OVN  ·  env.ovn.json
  Post-create commands  ovn/auto
  私网  ovn-net  10.78.0.0/24  VNI 10002
  成员  master  master=true  10.78.0.2
        worker  worker=true  10.78.0.3
  入口会部署 Kubernetes，Flannel 仍是唯一 CNI。每台 VM 运行一个 ovn-controller Pod。
  在 master 上检查 OVN Pod 就绪，在各 VM 上检查 br-int 和 br-ex。
    kubectl --request-timeout=15s -n openstack get pods -o wide
    sudo -n timeout 10 ovs-vsctl show

3. PostgreSQL  ·  PostgreSQL 16 + Patroni + etcd  ·  env.postgresql.json
  Post-create commands  postgresql/auto
  私网  postgresql-net  10.79.0.0/24  VNI 10003
  成员  pg1  postgresql=true, index=1  10.79.0.2
        pg2  postgresql=true, index=2  10.79.0.3
        pg3  postgresql=true, index=3  10.79.0.4
  无需 Kubernetes。使用三台全新 VM 和隔离私网，按上述顺序添加，主库由 Patroni 选出。
  在任一成员上检查 1 个 Leader 和 2 个 Replica。
    sudo -n -u postgres timeout 20 patronictl -c /etc/polar-postgresql/patroni.yml list

完整配置、部署拓扑和验证步骤见 README.md、ovn/README.md 和 postgresql/README.md。
GUIDE
