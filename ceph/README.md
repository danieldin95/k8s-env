# Ceph 三节点测试集群

[env.ceph.json](../env.ceph.json) 使用三台全新 Ubuntu 24.04 VM，入口 `ceph/auto`。
按 ceph1、ceph2、ceph3 顺序添加，标签 `ceph=true` 和 `index=1` 至 `index=3`。
三台加入隔离私网 `10.82.0.0/24`，MTU 1450，地址依次为 .2、.3、.4。
每台通过 Ubuntu 软件包和 systemd 运行一个 MON、一个 MGR 和一个 BlueStore OSD。

每个 OSD 在 `/var/lib/ceph/osd/ceph-<id>/block` 新建 8 GiB 普通文件，
另外要求至少 6 GiB 剩余空间。无需附加数据盘。三副本池 `polar` 支持 RBD。
文件型 OSD 与虚机系统盘共享 I/O。本样例供功能验证，不能代表独立磁盘性能或宿主机容灾。

ceph1 临时监听 TCP 18083，在独占私网通过 TLS 分发初始 keyring。
首次连接依赖网络隔离，没有预置对端身份。三台均有管理员权限。MON 使用 TCP 3300、6789，
集群内部需允许 Ceph 守护进程的动态端口。请勿向外分发管理员密钥。
引导检查三台 MON 的 quorum、一个 active 和两个 standby MGR、三个 up/in OSD、
HEALTH_OK 和 active+clean PG，写入并读回随机对象，检查三份映射后删除对象。

```bash
sudo -n timeout 20 ceph -s
sudo -n timeout 20 ceph osd tree
sudo -n timeout 20 ceph osd pool get polar size
sudo -n timeout 20 rbd -p polar ls
```

安装日志为 `/var/log/polar-ceph.log`，全局预算 3600 秒。ENV 回收时数据一并删除。
