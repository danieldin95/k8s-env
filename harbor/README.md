# Harbor HTTPS 镜像仓库

[env.harbor.json](../env.harbor.json) 使用一台 Ubuntu 24.04 amd64 VM，标签
`harbor=true, index=1`，入口 `harbor/auto`。连接专用私网 `10.81.0.0/24`，MTU 1450。
脚本在私网 `10.81.0.2` 发布 TCP 443 和重定向端口 80。管理网仅用于出网和 SSH。

使用 Ubuntu Docker 和 Compose v2，下载并核对
[Harbor v2.16.0 离线包](https://github.com/goharbor/harbor/releases/tag/v2.16.0)。
引导需访问 `api.github.com` 和 `release-assets.githubusercontent.com`。
下载按 8 MiB 分段，失败的分段单独重试。升级时一同核对 `config.env` 中的版本、
资产 ID、字节数和 SHA-256。至少保留 12 GiB 可用空间。脚本生成独立的临时环境 CA 和服务证书，
签发后删除 CA 私钥。将 CA 安装到本机 Docker 的专用信任目录，通过 systemd 的
`SSL_CERT_DIR` 让 Docker 守护进程请求授权令牌时也信任该目录，保留系统默认信任目录。
使用随机管理员口令登录，推送小型测试镜像，
删除本地副本后重新拉取，比较镜像 ID。仓库保留 `library/polar-probe:latest` 供检查。

```bash
sudo -n timeout 15 curl -fsS --cacert /opt/polar-harbor/ca.crt https://10.81.0.2/api/v2.0/health
sudo -n timeout 20 docker compose -f /opt/polar-harbor/harbor/docker-compose.yml ps
sudo -n timeout 120 bash <<'CHECK'
set -eu
config=$(mktemp -d /run/harbor-client.XXXXXXXX)
trap 'rm -rf "$config"' EXIT
docker --config "$config" login 10.81.0.2 -u admin --password-stdin < /opt/polar-harbor/admin.password
docker --config "$config" pull 10.81.0.2/library/polar-probe:latest
CHECK
```

从可访问该私网的客户端使用 `https://10.81.0.2`。通过受信任的渠道取得 `ca.crt` 并验证证书。
初始管理员口令只保存在 VM 的 root 可读目录中。单机数据在 `/opt/polar-harbor/data`，
随 ENV 一起回收。安装日志为 `/var/log/polar-harbor.log`，全局预算 5400 秒。
