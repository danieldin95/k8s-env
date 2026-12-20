# AGENTS.md

本文件定义本仓库内 coding agent 的全局约束。开始改动前先读 `README.md` 和
`PROJECT.md`；涉及 OVN 时再读 `ovn/README.md`。

## 仓库边界

- 本仓库提供 PolarStar ENV 的三个 `postCreate` profile：`k8s`（1 master + 1–15 worker，
  kubeadm + containerd + Flannel）、`ovn`（同一 k8s 集群 + VM 内 OVS + k8s 上独立的
  OVN 控制面）及独立的 `postgresql`。
- `ovn` 仍由 Flannel 作为唯一 CNI；OVN 不是 CNI，不得在用户未要求时改造集群网络。
- 平台契约（bootstrap、postCreate、结果判定）见 lightstar 仓库的
  `docs/automation/SKILL.md`，总体设计见其 `docs/k8s-env.md`。本仓库只维护 profile
  实现、环境样例和实测记录。

## 修改与验证

- 默认只做本地静态检查；创建/删除 PolarStar ENV、SSH 登录节点、调用远端管理 API
  都需要用户明确要求。
- 按改动范围运行静态检查：

  ```bash
  git diff --check
  for f in k8s/*.sh k8s/config.env ovn/*.sh ovn/config.env postgresql/*.sh postgresql/config.env; do
    bash -n "$f" || exit 1
  done
  python3 -c 'import ast, pathlib; ast.parse(pathlib.Path("k8s/k8s_env.py").read_text())'
  python3 -m json.tool env.json >/dev/null
  python3 -m json.tool env.ovn.json >/dev/null
  python3 -m json.tool env.postgresql.json >/dev/null
  ```
- 引导脚本保持不依赖 `jq`；`k8s/k8s_env.py` 只使用 Python 标准库。
- 所有长命令和等待都必须有 `timeout` 或全局 deadline。不要把 join token、CA 私钥、
  云凭据或 `LIGHTSTAR_TOKEN` 写入日志、终端输出、仓库或提交。
- 修改版本、apt/镜像源、CIDR/MTU/VNI、超时、端口或成员命名时，同步检查
  `k8s/config.env`、`ovn/config.env`、`postgresql/config.env`、kubeadm 模板、Flannel 清单、`env*.json`
  及对应 README/PROJECT 记录。
- 保持 `ovn` 对基础 `k8s` profile 的向后兼容；复用基础引导时使用
  `K8S_BOOTSTRAP_DEFER_RESULT=1`，保证每个成员成功时只输出唯一一行
  `automation_RESULT rc=0`。
- `ovn/manifests/ovn.yaml` 是 OpenStack-Helm `ovn` chart 渲染后的静态快照，部分
  改动（如 headless Service、Namespace）是在渲染后手工补充的；修改清单时同步检查
  `manifests/values.yaml` 与 `ovn/README.md` 中的来源和改动说明。
- 只有真实创建 ENV 并拿到对应日志或命令结果后，才能把“已验证/实跑通过”写入文档；
  离线渲染、语法检查或 dry-run 只能标注为静态验证。

## 提交说明（update-it）

- 创建或 amend 提交前，先读取 `update-it` 技能并查看 `HEAD` 的实际补丁；提交说明以
  补丁为准，不凭记忆。
- 写具体的 subject 描述实际变更；不要使用 `update it`、`update`、`wip` 等占位描述。
- subject 总长度不超过 **80 个 UTF-8 字节**，不是 80 个字符。
- subject 与 body 之间空一行；body 每行不超过 **80 个字符**，超长时手动折行，不要
  依赖终端自动换行。
- `Co-authored-by` 等 trailer 放在最后，其后不再添加内容。
- 改进最近一次提交说明时，只执行 `git commit --amend` 修改 `HEAD`：不要 `git add`，
  不要带入无关的暂存/未暂存改动，不要修改更早提交；用户未明确要求时不要 push。
- amend 前先检查 `git status --short`。暂存区已有内容时先停下，因为普通 `--amend`
  可能把暂存改动并入上一提交；merge、rebase、cherry-pick、revert 进行中时也不要 amend。
- 完成前验证 subject 字节数和 body 行宽：

  ```bash
  git log -1 --format='%h %s'
  git log -1 --format=%s | tr -d '\n' | wc -c
  git log -1 --format=%b | awk 'length > 80 {print NR": "length}'
  ```

  macOS 的 `awk` 按字节计长，中文正文会被判得更严，属偏保守结果。

## 历史重写

- 用户未明确要求批量改写历史时，不要重写更早提交。
- 获得授权的批量重写必须保留每个提交的 tree、parents、author、committer 元数据
  以及 annotated tag 元数据；先保留备份 ref，并确认只改了预期消息后再更新分支或标签。
