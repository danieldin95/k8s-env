# 单台 VM 开发机

[env.vm.json](../env.vm.json) 在 `node-254` 创建 `vm-dev`，只有一个成员 `vm1`，
标签为 `vm=true`。模板 `u24c4g-1` 使用 Ubuntu 24.04、4 vCPU、4 GiB 内存和
40 GiB 系统盘。沿用管理网和系统 apt 源，Networks 留空，无需分配 VNI。

## 创建和登录

1. 在 Create Env 中按样例添加成员，按[项目配置](../README.md#4-项目密钥与-post-create-commands)
   选择包含 `vm/auto` 的 Git ref，Post-create commands 填 `vm/auto`。
2. 在 SSH public keys 中选择自己的公钥。使用 API 时按[临时请求示例](../README.md#给本次请求添加-ssh-公钥)
   添加 `sshKeys`。部署密钥 `go` 只用于克隆 polar-env。
3. 确认引导日志中有 `stage=post-create state=done` 和唯一一行 `automation_RESULT rc=0`。
   从能访问管理网的机器使用 `ubuntu` 账号登录，在 `~/src` 下放置自己的代码。

**JSON 样例默认 4 小时后整机回收。** 需要更长时间时请在创建前修改 `ttl`，
并在到期前把代码和数据保存到 VM 外。

## 工具和检查

引导通过 apt 安装 Git、curl、rsync、tmux、Vim、build-essential、pkg-config 和
python3-venv。以登录用户检查 Git，用 Make 编译运行一个 C 程序，再创建 Python
虚拟环境检查 pip。临时检查目录会自动清理。重新引导保留 `~/src` 里的已有文件。

登录后可运行以下命令复查，并在项目目录内使用独立的 Python 环境。

```bash
cd ~/src
git --version
cc --version
g++ --version
timeout 60 python3 -m venv .venv
.venv/bin/python -m pip --version
```

引导总时限为 1800 秒。失败时查看 `/var/log/star-bootstrap.log` 和 `~/polar-vm.log`，
核对 `/etc/polar` 中的 `nodes=1`、`vm=true`，以及管理网能否访问 Ubuntu 软件源。
