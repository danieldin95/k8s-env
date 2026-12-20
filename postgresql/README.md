# PostgreSQL 三节点环境

在三台全新的 Ubuntu 24.04 VM 中直接安装 PostgreSQL 16、Patroni 和 etcd。
三台都有独立数据目录。Patroni 借助 etcd 选主，另外两台用物理流复制跟随主库。
无需 Kubernetes、容器、HAProxy 或 VIP。[查看部署拓扑](../README.md#postgresql)。

**状态**　2026-12-20 在 `node-254` 通过三节点部署、复制、停服切换和原主库重新加入验证。
详见[实测记录](../PROJECT.md#10-postgresql-profile2026-12-20)。仅用于隔离的临时测试环境。
默认异步复制，故障切换可能丢失未复制的事务。ENV 到期会回收本地数据，流复制不能替代备份。

## Create Env

按 [资源清单](../README.md#create-env-前要准备什么) 准备每台宿主机，复制
[env.postgresql.json](../env.postgresql.json) 或按下表填写。默认样例不含登录公钥，
需要 SSH 时添加自己的 `sshKeys`。Git ref 必须包含本目录。

| 字段 | 值 |
| --- | --- |
| Name / 模板 | `postgresql-dev` / `u24c4g`（Ubuntu 24.04，4 vCPU、4 GiB、40 GiB） |
| Node | 样例均为 `node-254`，测试宿主机故障时应分在三台不同宿主机 |
| Network | 新建专用 `postgresql-net`，`10.79.0.0/24`，MTU 1450，勾选全部三台。VNI 10003 需确认空闲 |
| Post-create commands | `postgresql/auto`，三台共用 |
| 超时 | JSON 的 TTL 为 4 小时，引导全局上限 3600 秒。软件源和预算见 [config.env](config.env) |

| 顺序 | 实例 | Labels | 预期私网地址 |
| --- | --- | --- | --- |
| 1 | pg1 | `postgresql=true, index=1` | `10.79.0.2` |
| 2 | pg2 | `postgresql=true, index=2` | `10.79.0.3` |
| 3 | pg3 | `postgresql=true, index=3` | `10.79.0.4` |

平台将环境名和 `nodes=3` 一同写入 `/etc/polar`。角色从标签读取，服务成员名为
`pg<index>`。例如第二台 VM 应收到以下内容。

```ini
index=2
lightstar.io/cluster-environment=postgresql-dev
nodes=3
postgresql=true
```

成员顺序决定 IP。`index` 必须与顺序一致。脚本在安装前检查标签、地址、掩码和 MTU，
拒绝已有数据库目录的 VM。请勿直接重跑初始化脚本或删除已有数据目录，日常重启由 systemd 接管。

## 引导和信任范围

1. 管理网卡负责出网。Ubuntu 需要启用 `universe`，默认使用南京大学镜像。
   脚本屏蔽发行版的默认 etcd、Patroni 和 PostgreSQL 服务，关闭 `16/main` 自动创建。
2. 每台在本机为 PostgreSQL/Patroni 和 etcd 分别生成私钥。pg1 在私网 TCP 18081
   临时接收 pg2、pg3 的证书请求，按环境名、编号和来源地址签发，随后关闭监听并清理临时 CA 私钥。
   **首次签发依赖私网隔离**。没有预置身份凭据，无法抵御同网主动冒充或中间人攻击。
   请勿接入共享网段或不受信任的实例。证书有效期 397 天，无自动轮换。
3. 启动 `polar-etcd.service`，使用私网 TCP 2380 组成三成员集群。三个 TCP 2379 客户端端点
   全部健康后启动 `polar-patroni.service`。etcd 和 Patroni REST API（TCP 8008）均要求双向 TLS。
4. Patroni 选出初始主库并拉起 PostgreSQL（私网 TCP 5432）。pg1 只负责首次签发，
   不固定为主库。数据库节点间使用证书认证，普通业务账号需另建，使用 TLS 和 SCRAM。
5. 每台检查一个主库、两个备库、主库的两个 streaming 对端，创建独立探测表写入随机值，
   在两个只读备库均读到该值后删除表。最终复查通过才输出一行 `automation_RESULT rc=0`。

数据目录为 `/var/lib/postgresql/polar` 和 `/var/lib/polar-etcd`。服务配置及节点密钥位于
`/etc/polar-postgresql/`，私钥仅服务用户可读。不要把节点密钥分发给应用。

## 查看状态与连接

在任一成员上查看集群和本地数据库。管理员通过 Unix socket 使用本机 postgres 用户身份。

```bash
sudo -n -u postgres timeout 20 patronictl -c /etc/polar-postgresql/patroni.yml list
sudo -n -u postgres timeout 15 /usr/lib/postgresql/16/bin/psql -X -h /run/polar-patroni -d postgres \
  -c 'SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn()'
```

在 Leader 上查看流复制状态，应看到两个不同的私网地址，`state` 都为 `streaming`。

```bash
sudo -n -u postgres timeout 15 /usr/lib/postgresql/16/bin/psql -X -h /run/polar-patroni -d postgres \
  -c 'SELECT application_name, client_addr, state, sync_state FROM pg_stat_replication'
```

应用需能访问私网，并准备好业务数据库、账号和可信的 `ca.crt`。libpq 可用下列连接参数选择可写节点。
示例中的 `app` 用户和库不会自动创建。切换后，客户端需要重新建立连接。

```text
host=10.79.0.2,10.79.0.3,10.79.0.4 port=5432 user=app dbname=app target_session_attrs=read-write connect_timeout=3 sslmode=verify-full sslrootcert=/path/to/ca.crt
```

失败时先看三个成员的 bootstrap 最后阶段。安装问题检查 `/var/log/polar-postgresql.log`。
若卡在签发，核对实例顺序和 TCP 18081。若卡在服务就绪，检查以下日志。

```bash
sudo -n timeout 15 journalctl --no-pager -n 100 -u polar-etcd -u polar-patroni
```

从仓库根目录运行 `python3 -B tests/test_postgresql.py` 可离线测试标签、配置、证书交换和就绪判定。
测试需要 Python 3 和 OpenSSL 3 或更新版本，不启动数据库。
