# Ceph 三节点测试集群

[env.ceph.json](../env.ceph.json) 使用三台全新 Ubuntu 24.04 VM，入口 `ceph/auto`。
按 ceph1、ceph2、ceph3 顺序添加，标签 `ceph=true` 和 `index=1` 至 `index=3`。
三台加入隔离私网 `10.82.0.0/24`，MTU 1450，地址依次为 .2、.3、.4。
每台通过 Ubuntu 软件包和 systemd 运行一个 MON、一个 MGR 和一个 BlueStore OSD。

## 磁盘要求

先升级 PolarStar 管理面和节点，确认目标节点已上报 `environment-data-disks`。
在 Create Env 的每台实例下点击一次 **添加数据盘**，默认 8 GiB。模板提供系统盘。
[JSON 样例](../env.ceph.json) 在顶层配置 `"dataDisks": [{"sizeGiB": 8}]`，
三台 VM 分别获得一块新盘。成员的 `dataDisks` 会整体覆盖默认值。
克隆 ENV 时生成空白盘，原集群的数据不会复制。

- 每台 VM 的一个 [BlueStore OSD](https://docs.ceph.com/en/squid/rados/configuration/bluestore-config-ref/)
  使用 `/dev/disk/by-id/virtio-polar-data-1` 整盘。设备通常为 `/dev/vdb`。
  仅使用第一块数据盘，额外数据盘留空。最小容量由 `config.env` 中的 `OSD_MIN_SIZE_GIB` 指定。
- 引导核对序列号、设备类型、容量和占用情况，逐字节确认全盘为零（最多 300 秒）。
  缺盘、重号、只读、存在分区、挂载、文件系统或非零数据时停止。脚本不会擦盘，
  也不会在系统盘上新建 OSD 后备文件。udev 规则在重启时恢复 ceph 用户的访问权限。
- `polar` 三副本池支持 RBD。各 VM 的虚拟盘可能共用宿主机存储，
  此布局适合功能验证，不能代表独立物理磁盘性能或宿主机容灾能力。
  新版多盘引导尚待实机验证，之前 254 的记录使用文件型 OSD。

## 检查集群

ceph1 临时监听 TCP 18083，在独占私网通过 TLS 分发初始 keyring。
首次连接依赖网络隔离，没有预置对端身份。三台均有管理员权限。MON 使用 TCP 3300、6789，
集群内部需允许 Ceph 守护进程的动态端口。请勿向外分发管理员密钥。
引导检查三台 MON 的 quorum、一个 active 和两个 standby MGR、三个 up/in OSD、
HEALTH_OK 和 active+clean PG，写入并读回随机对象，检查三份映射后删除对象。

```bash
timeout 10 lsblk -o NAME,SIZE,TYPE,SERIAL,MOUNTPOINTS
sudo -n timeout 10 bash -c 'readlink -e /var/lib/ceph/osd/ceph-*/block'
sudo -n timeout 20 ceph -s
sudo -n timeout 20 ceph osd tree
sudo -n timeout 20 ceph osd pool get polar size
sudo -n timeout 20 rbd -p polar ls
```

安装日志为 `/var/log/polar-ceph.log`，全局预算 3600 秒。ENV 回收时数据一并删除。
