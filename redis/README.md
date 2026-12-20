# Redis 和 Sentinel

[env.redis.json](../env.redis.json) 在三台全新的 Ubuntu 24.04 VM 上执行 `redis/auto`。
按 redis1、redis2、redis3 顺序添加，标签 `redis=true` 和 `index=1` 至 `index=3`。
三台加入独立的 `10.80.0.0/24` 私网，MTU 1450，地址依次为 .2、.3、.4。

从 Ubuntu 安装 Redis 7。每台的 `polar-redis` 和 `polar-sentinel` 分别监听本机和
私网 TCP 6379、26379。初始主库为 redis1，Sentinel 组名 `polar`，quorum 为 2。
引导检查三台 Sentinel 一致、两条复制链路在线，并在两台从库读回临时键。
故障切换后用 Sentinel 查询当前主库。复制是异步的，可能丢失最近的写入。

```bash
sudo -n timeout 15 bash -c 'export REDISCLI_AUTH=$(cat /etc/polar-redis.password)
redis-cli -p 26379 SENTINEL get-master-addr-by-name polar
redis-cli -p 26379 SENTINEL ckquorum polar
redis-cli INFO replication'
```

redis1 生成随机口令，通过私网 TCP 18082 临时 TLS 连接分发。首次连接依赖网络隔离，
无预置对端身份。Redis 与 Sentinel 共用口令，业务链路为明文，仅供独占的临时测试网络。
口令文件只允许 root 读取。AOF 和服务可重写的配置在 `/var/lib/polar-redis`。
安装日志为 `/var/log/polar-redis.log`，全局预算 3600 秒。
