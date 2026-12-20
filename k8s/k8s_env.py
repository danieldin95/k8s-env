#!/usr/bin/env python3
"""k8s-env 引导脚本的 Python 助手（只用标准库；Ubuntu 24.04 自带 python3）。

供 Python 引导流程直接导入，同时保留原有 CLI：
  - 从 `ip -4 -o addr show` 里选 overlay 地址、校验 CIDR/IP；
  - worker 发现并校验 master 发布的 join.json（HTTP 拉取 / overlay 子网并发扫描）；
  - 解析 kubeadm token list JSON、节点 Ready/InternalIP；
  - 修改 containerd 1.x/2.x 的 config.toml（SystemdCgroup、sandbox/pause 镜像）。

约定：
  - join token 只出现在写入 --output 的文件里（0600），不打印到 stdout/stderr；
  - 错误信息只描述类别（"token has an unexpected format"），不回显 JSON 字段值；
  - 脚本中的 overlay 地址都按 IPv4 处理。
"""

import argparse
import concurrent.futures
import ipaddress
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_RE = re.compile(r"^[a-z0-9]{6}\.[a-z0-9]{16}$")
CA_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
JOIN_JSON_MAX_BYTES = 64 * 1024


class JoinInfoError(RuntimeError):
    """join.json 不可用 / 不合法的原因；消息不得包含 token 等字段值。"""


class ContainerdConfigError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def parse_network(value):
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise ValueError("invalid IPv4 CIDR") from exc


def parse_ipv4(value):
    try:
        return ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, ValueError) as exc:
        raise ValueError("invalid IPv4 address") from exc


def parse_endpoint(value):
    """把 apiServerEndpoint ("host:port") 拆成 (host, port)；错误不带值。"""
    if not isinstance(value, str) or ":" not in value:
        raise JoinInfoError("apiServerEndpoint is missing or malformed")
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise JoinInfoError("apiServerEndpoint is missing or malformed")
    return host, int(port)


# ---------------------------------------------------------------------------
# overlay 地址 / CIDR
# ---------------------------------------------------------------------------

def cmd_overlay_ip(args):
    net = parse_network(args.subnet)
    found = []
    for line in sys.stdin:
        fields = line.split()
        if "inet" not in fields:
            continue
        idx = fields.index("inet")
        if idx + 1 >= len(fields):
            continue
        try:
            iface = ipaddress.ip_interface(fields[idx + 1])
        except ValueError:
            continue
        if iface.version != 4 or iface.ip not in net:
            continue
        ip = str(iface.ip)
        if ip not in found:
            found.append(ip)

    if args.pin:
        if args.pin in found:
            print(args.pin)
            return 0
        print(
            "configured NODE_IP %s is not assigned on this host" % args.pin,
            file=sys.stderr,
        )
        return 1
    if not found:
        print(
            "no IPv4 address in %s is assigned on this host" % args.subnet,
            file=sys.stderr,
        )
        return 1
    if len(found) > 1:
        print(
            "multiple IPv4 addresses in %s: %s" % (args.subnet, ", ".join(found)),
            file=sys.stderr,
        )
        return 2
    print(found[0])
    return 0


def cmd_default_master(args):
    net = parse_network(args.subnet)
    if net.version != 4 or net.prefixlen > 30:
        print("subnet %s is too small to allocate .2" % args.subnet, file=sys.stderr)
        return 1
    addr = ipaddress.IPv4Address(int(net.network_address) + 2)
    if addr not in net or addr == net.broadcast_address:
        print("cannot derive default master address from %s" % args.subnet, file=sys.stderr)
        return 1
    print(addr)
    return 0


def cmd_validate_ip(args):
    try:
        net = parse_network(args.subnet)
        ip = parse_ipv4(args.ip)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if ip not in net:
        print("%s is not inside %s" % (args.ip, args.subnet), file=sys.stderr)
        return 1
    return 0


def cmd_validate_cidrs(args):
    try:
        overlay = parse_network(args.overlay)
        pod = parse_network(args.pod)
        service = parse_network(args.service)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    pairs = [
        ("OVERLAY_SUBNET", overlay, "POD_CIDR", pod),
        ("OVERLAY_SUBNET", overlay, "SERVICE_CIDR", service),
        ("POD_CIDR", pod, "SERVICE_CIDR", service),
    ]
    for name_a, net_a, name_b, net_b in pairs:
        if net_a.overlaps(net_b):
            print("%s (%s) overlaps %s (%s)" % (name_a, net_a, name_b, net_b), file=sys.stderr)
            return 1
    return 0


# ---------------------------------------------------------------------------
# join.json：拉取、校验、发现
# ---------------------------------------------------------------------------

def validate_join(data, environment, net, api_port):
    """校验 master 发布的 join.json；失败抛 JoinInfoError，消息不含字段值。"""
    if not isinstance(data, dict):
        raise JoinInfoError("join.json is not a JSON object")
    schema = data.get("schema")
    if schema is not None and schema != 1:
        raise JoinInfoError("unsupported join.json schema")
    if data.get("environment") != environment:
        raise JoinInfoError("environment does not match this host")
    host, port = parse_endpoint(data.get("apiServerEndpoint"))
    try:
        ip = parse_ipv4(host)
    except ValueError as exc:
        raise JoinInfoError("apiServerEndpoint host is not an IPv4 address") from exc
    if ip not in net:
        raise JoinInfoError("apiServerEndpoint host is outside the overlay subnet")
    if port != api_port:
        raise JoinInfoError("apiServerEndpoint port does not match")
    token = data.get("token")
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise JoinInfoError("token has an unexpected format")
    hashes = data.get("caCertHashes")
    if not isinstance(hashes, list) or not hashes or len(hashes) > 4:
        raise JoinInfoError("caCertHashes is missing or malformed")
    for item in hashes:
        if not isinstance(item, str) or not CA_HASH_RE.fullmatch(item):
            raise JoinInfoError("caCertHashes entry has an unexpected format")
    master_hostname = data.get("masterHostname")
    if master_hostname is not None:
        if not isinstance(master_hostname, str) or len(master_hostname) > 63:
            raise JoinInfoError("masterHostname is malformed")
        if not DNS_LABEL_RE.fullmatch(master_hostname):
            raise JoinInfoError("masterHostname is malformed")


def write_join_file(path, data):
    """把校验后的 join.json 以 0600 原子写入 path。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    # mkstemp 固定以 0600 创建；下面再显式 chmod，保证替换后仍是 0600。
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".join-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch_join_data(host, join_port, environment, net, api_port, timeout):
    """从 host:join_port 拉取并校验 join.json；失败抛 JoinInfoError。"""
    try:
        ip = parse_ipv4(host)
    except ValueError as exc:
        raise JoinInfoError("candidate is not an IPv4 address") from exc
    if ip not in net:
        raise JoinInfoError("candidate is outside the overlay subnet")

    url = "http://%s:%d/%s/join.json" % (
        ip,
        int(join_port),
        urllib.parse.quote(environment, safe=""),
    )
    # 显式禁用代理：overlay 是内网段，不能被 http_proxy 之类环境变量带偏。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        url,
        headers={"Connection": "close", "User-Agent": "k8s-env-worker/1"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise JoinInfoError("unexpected HTTP status")
            raw = response.read(JOIN_JSON_MAX_BYTES + 1)
    except JoinInfoError:
        raise
    except urllib.error.HTTPError as exc:
        raise JoinInfoError("HTTP %s" % exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise JoinInfoError("connection failed or timed out") from exc
    if len(raw) > JOIN_JSON_MAX_BYTES:
        raise JoinInfoError("join.json is too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JoinInfoError("join.json is not valid JSON") from exc
    validate_join(data, environment, net, api_port)
    return data


def cmd_fetch_join(args):
    try:
        net = parse_network(args.subnet)
        data = fetch_join_data(
            args.host,
            args.join_port,
            args.environment,
            net,
            args.port,
            args.timeout,
        )
        write_join_file(args.output, data)
    except (ValueError, JoinInfoError, OSError) as exc:
        print("join info from %s unavailable: %s" % (args.host, exc), file=sys.stderr)
        return 1
    print(args.host)
    return 0


def cmd_scan_join(args):
    try:
        net = parse_network(args.subnet)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if candidate_count(net, args.exclude) > args.max_hosts:
        print("too many candidate hosts; skipping scan", file=sys.stderr)
        return 2
    found = scan_join(net, args.join_port, args.environment, args.port, args.exclude,
                      args.max_hosts, args.connect_timeout, args.concurrency, args.overall_timeout)
    if not found:
        return 1
    host, data = found
    try:
        write_join_file(args.output, data)
    except OSError as exc:
        print("cannot write join info: %s" % exc, file=sys.stderr)
        return 1
    print(host)
    return 0


def candidate_count(net, exclude):
    # Count without enumerating networks that exceed the discovery limit.
    special = set() if net.prefixlen >= 31 else {str(net.network_address), str(net.broadcast_address)}
    excluded = set(exclude or []) - special
    count = net.num_addresses - len(special)
    for ip in excluded:
        try:
            count -= ipaddress.IPv4Address(ip) in net
        except ValueError:
            continue
    return count


def scan_join(net, join_port, environment, port, exclude, max_hosts,
              connect_timeout, concurrency, overall_timeout):
    excluded = set(exclude or [])
    if candidate_count(net, excluded) > max_hosts:
        return None
    hosts = [str(host) for host in net.hosts() if str(host) not in excluded]
    if not hosts or len(hosts) > max_hosts:
        return None

    timeout = max(0.2, float(connect_timeout))
    deadline = time.monotonic() + max(1.0, float(overall_timeout))

    def probe(host):
        try:
            return host, fetch_join_data(
                host, join_port, environment, net, port, timeout
            )
        except Exception:  # 扫描时任何候选失败都只代表“不是 master”
            return None

    found = None
    iterator = iter(hosts)
    pending = set()

    def submit_next(executor):
        try:
            host = next(iterator)
        except StopIteration:
            return False
        pending.add(executor.submit(probe, host))
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        for _ in range(concurrency):
            if not submit_next(executor):
                break
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, pending = concurrent.futures.wait(
                pending,
                timeout=min(0.5, remaining),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                try:
                    result = future.result()
                except Exception:
                    result = None
                if result:
                    found = result
                    break
            if found:
                break
            while len(pending) < concurrency:
                if not submit_next(executor):
                    break
        for future in pending:
            future.cancel()

    return found


def cmd_join_get(args):
    try:
        with open(args.file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        host, _ = parse_endpoint(data.get("apiServerEndpoint"))
        if args.field == "endpoint":
            print(host)
            return 0
        if args.field == "token":
            token = data.get("token")
            if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
                raise JoinInfoError("token has an unexpected format")
            print(token)
            return 0
        if args.field == "hash":
            hashes = data.get("caCertHashes")
            if not isinstance(hashes, list) or not hashes:
                raise JoinInfoError("caCertHashes is missing")
            first = hashes[0]
            if not isinstance(first, str) or not CA_HASH_RE.fullmatch(first):
                raise JoinInfoError("caCertHashes entry has an unexpected format")
            print(first[len("sha256:"):])
            return 0
    except (OSError, ValueError, json.JSONDecodeError, JoinInfoError) as exc:
        print("cannot read join info field %s: %s" % (args.field, exc), file=sys.stderr)
        return 1
    print("unknown field", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# 节点状态
# ---------------------------------------------------------------------------

def _load_nodes(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict):
        items = data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    return [item for item in items if isinstance(item, dict)]


def _node_name(item):
    metadata = item.get("metadata") or {}
    name = metadata.get("name")
    return name if isinstance(name, str) and name else "?"


def _node_ready(item):
    status = item.get("status") or {}
    for condition in status.get("conditions") or []:
        if not isinstance(condition, dict):
            continue
        if condition.get("type") == "Ready" and condition.get("status") == "True":
            return True
    return False


def cmd_nodes_ready(args):
    try:
        items = _load_nodes(args.file)
    except (OSError, ValueError, json.JSONDecodeError):
        print("nodes: unavailable")
        return 1
    expected = [name for name in args.expected.split(",") if name]
    ready, summary = nodes_ready(items, expected, args.min)
    print(summary)
    return 0 if ready else 1


def nodes_ready(items, expected, minimum):
    status = {}
    for item in items:
        status[_node_name(item)] = _node_ready(item)
    ready_count = sum(1 for value in status.values() if value)

    def describe(name):
        if name not in status:
            return "absent"
        return "Ready" if status[name] else "NotReady"

    parts = ["%s=%s" % (name, describe(name)) for name in expected]
    for name in status:
        if name not in expected:
            parts.append("%s=%s" % (name, describe(name)))
    summary = f"ready={ready_count} total={len(status)} expected={minimum} {' '.join(parts)}"
    ready = all(status.get(name) for name in expected) and ready_count == len(status) >= minimum
    return ready, summary


def cmd_nodes_verify(args):
    try:
        net = parse_network(args.subnet)
        items = _load_nodes(args.file)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("cannot read nodes: %s" % exc)
        return 1
    good, lines = verify_nodes(items, net, args.master_name, args.master_ip)
    print("\n".join(lines))
    return 0 if good else 1


def verify_nodes(items, net, master_name, master_ip):
    lines = []
    if not items:
        return False, ["no nodes registered"]
    good = True
    for item in items:
        name = _node_name(item)
        internal = None
        status = item.get("status") or {}
        for address in status.get("addresses") or []:
            if isinstance(address, dict) and address.get("type") == "InternalIP":
                internal = address.get("address")
                break
        ok = False
        if isinstance(internal, str):
            try:
                ok = parse_ipv4(internal) in net
            except ValueError:
                ok = False
        if name == master_name and internal != master_ip:
            ok = False
        if not ok:
            good = False
        lines.append(
            "%s: InternalIP=%s %s"
            % (name, internal if isinstance(internal, str) else "missing", "ok" if ok else "BAD")
        )
    return good, lines


# ---------------------------------------------------------------------------
# kubeadm token list JSON -> token id（只输出前 6 位，避免完整 token 进日志）
# ---------------------------------------------------------------------------

def _bootstrap_tokens(text):
    # kubeadm v1.38 每条记录单独输出一个 JSON 对象，无记录时 stdout 为空。
    # 同时接受旧的数组和带 items 的列表，未知形状不能当成空列表。
    decoder = json.JSONDecoder()
    items = []
    pos = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        data, pos = decoder.raw_decode(text, pos)
        if isinstance(data, list):
            items.extend(data)
        elif isinstance(data, dict) and "token" in data:
            items.append(data)
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            items.extend(data["items"])
        else:
            raise ValueError("unexpected bootstrap token response")
    return items


def cmd_token_ids(args):
    try:
        ids = token_ids(sys.stdin.read())
    except ValueError:
        print("cannot parse kubeadm token list JSON", file=sys.stderr)
        return 1
    for token_id in ids:
        print(token_id)
    return 0


def token_ids(text):
    items = _bootstrap_tokens(text)
    ids = []
    for item in items:
        token = item.get("token") if isinstance(item, dict) else None
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            raise ValueError("unexpected token entry in kubeadm token list")
        token_id = token.split(".", 1)[0]
        if token_id not in ids:
            ids.append(token_id)
    return ids


# ---------------------------------------------------------------------------
# containerd config.toml 修改（兼容 1.x config v2 与 2.x config v3）
# ---------------------------------------------------------------------------

def _section_norm(line):
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]") and not stripped.startswith("[["):
        return stripped[1:-1].replace('"', "").replace("'", "").strip()
    return None


def _find_section(lines, predicate):
    for index, line in enumerate(lines):
        norm = _section_norm(line)
        if norm is not None and predicate(norm):
            return index
    return None


def _fix_disabled_plugins(line):
    match = re.match(
        r'^(\s*)disabled_plugins\s*=\s*\[(.*?)\]\s*(#.*)?$', line
    )
    if not match:
        return line
    indent, body, comment = match.group(1), match.group(2), match.group(3) or ""
    raw_items = re.findall(r'"([^"]*)"|\'([^\']*)\'', body)
    values = [a or b for a, b in raw_items]
    if "cri" not in values:
        return line
    kept = [value for value in values if value != "cri"]
    suffix = (" " + comment) if comment else ""
    return "%sdisabled_plugins = [%s]%s" % (
        indent,
        ", ".join('"%s"' % value for value in kept),
        suffix,
    )


def patch_containerd_text(text, sandbox):
    """返回修改后的 config.toml 文本；无法识别的配置抛 ContainerdConfigError。"""
    lines = text.splitlines()
    out = []
    section = ""
    systemd_count = 0
    has_pinned = False
    has_cri = False
    has_images = False
    sandbox_done = False

    for line in lines:
        norm = _section_norm(line)
        if norm is not None:
            section = norm
            out.append(line)
            if norm.endswith("io.containerd.cri.v1.images.pinned_images"):
                has_pinned = True
            elif norm.endswith("io.containerd.cri.v1.images"):
                has_images = True
            elif norm == "plugins.io.containerd.grpc.v1.cri":
                has_cri = True
            continue

        indent_match = re.match(r"^(\s*)", line)
        indent = indent_match.group(1) if indent_match else ""

        if re.match(r"^\s*SystemdCgroup\s*=", line):
            out.append(indent + "SystemdCgroup = true")
            systemd_count += 1
            continue

        if section == "" and re.match(r"^\s*disabled_plugins\s*=", line):
            out.append(_fix_disabled_plugins(line))
            continue

        if section.endswith("io.containerd.cri.v1.images.pinned_images") and re.match(
            r"^\s*sandbox\s*=", line
        ):
            out.append(indent + 'sandbox = "%s"' % sandbox)
            sandbox_done = True
            continue

        if section == "plugins.io.containerd.grpc.v1.cri" and re.match(
            r"^\s*sandbox_image\s*=", line
        ):
            out.append(indent + 'sandbox_image = "%s"' % sandbox)
            sandbox_done = True
            continue

        out.append(line)

    if systemd_count == 0:
        index = _find_section(out, lambda name: name.endswith(".runtimes.runc.options"))
        if index is None:
            raise ContainerdConfigError(
                "no runc options section found to enable SystemdCgroup"
            )
        indent = re.match(r"^(\s*)", out[index]).group(1) + "  "
        out.insert(index + 1, indent + "SystemdCgroup = true")
        systemd_count = 1

    if not sandbox_done:
        if has_pinned:
            index = _find_section(
                out, lambda name: name.endswith("io.containerd.cri.v1.images.pinned_images")
            )
            key = "sandbox"
        elif has_cri:
            index = _find_section(out, lambda name: name == "plugins.io.containerd.grpc.v1.cri")
            key = "sandbox_image"
        elif has_images:
            # 2.x 生成了 images 段但没写 pinned_images 子表：在文件末尾追加等价子表（TOML 合法）。
            out.extend(
                [
                    "",
                    "[plugins.'io.containerd.cri.v1.images'.pinned_images]",
                    '  sandbox = "%s"' % sandbox,
                ]
            )
            index = None
            key = None
        else:
            raise ContainerdConfigError(
                "no CRI plugin sections found (neither pinned_images nor grpc.v1.cri)"
            )
        if key is not None:
            if index is None:
                raise ContainerdConfigError("cannot locate CRI sandbox section")
            indent = re.match(r"^(\s*)", out[index]).group(1) + "  "
            out.insert(index + 1, '%s%s = "%s"' % (indent, key, sandbox))

    result = "\n".join(out)
    if text.endswith("\n"):
        result += "\n"
    if "SystemdCgroup = true" not in result:
        raise ContainerdConfigError("failed to set SystemdCgroup = true")
    if ('sandbox = "%s"' % sandbox) not in result and (
        'sandbox_image = "%s"' % sandbox
    ) not in result:
        raise ContainerdConfigError("failed to set CRI sandbox image")
    return result


def cmd_containerd_patch(args):
    try:
        with open(args.config, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        print("cannot read containerd config: %s" % exc, file=sys.stderr)
        return 1
    if "io.containerd.cri.v1" not in text and "io.containerd.grpc.v1.cri" not in text:
        print(
            "unsupported containerd config: no CRI plugin sections; regenerate with 'containerd config default'",
            file=sys.stderr,
        )
        return 1
    try:
        patched = patch_containerd_text(text, args.sandbox)
    except ContainerdConfigError as exc:
        print("cannot patch containerd config: %s" % exc, file=sys.stderr)
        return 1
    try:
        with open(args.config, "w", encoding="utf-8") as handle:
            handle.write(patched)
    except OSError as exc:
        print("cannot write containerd config: %s" % exc, file=sys.stderr)
        return 1
    print(
        "containerd config patched: SystemdCgroup=true, sandbox=%s" % args.sandbox
    )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="k8s_env.py",
        description="Helper for the k8s-env bootstrap scripts (stdlib only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("overlay-ip", help="pick the overlay IPv4 from `ip -4 -o addr show` on stdin")
    p.add_argument("--subnet", required=True)
    p.add_argument("--pin", default="")
    p.set_defaults(func=cmd_overlay_ip)

    p = sub.add_parser("default-master", help="network address + 2 of the overlay subnet")
    p.add_argument("--subnet", required=True)
    p.set_defaults(func=cmd_default_master)

    p = sub.add_parser("validate-ip", help="check an IPv4 address is inside a subnet")
    p.add_argument("--ip", required=True)
    p.add_argument("--subnet", required=True)
    p.set_defaults(func=cmd_validate_ip)

    p = sub.add_parser("validate-cidrs", help="check overlay/pod/service CIDRs are valid and disjoint")
    p.add_argument("--overlay", required=True)
    p.add_argument("--pod", required=True)
    p.add_argument("--service", required=True)
    p.set_defaults(func=cmd_validate_cidrs)

    p = sub.add_parser("fetch-join", help="fetch + validate + store join.json from one host")
    p.add_argument("--host", required=True)
    p.add_argument("--join-port", required=True, type=int)
    p.add_argument("--environment", required=True)
    p.add_argument("--subnet", required=True)
    p.add_argument("--port", type=int, default=6443)
    p.add_argument("--timeout", type=float, default=2.0)
    p.add_argument("--output", required=True)
    p.set_defaults(func=cmd_fetch_join)

    p = sub.add_parser("scan-join", help="scan the overlay subnet for a matching join.json")
    p.add_argument("--subnet", required=True)
    p.add_argument("--join-port", required=True, type=int)
    p.add_argument("--environment", required=True)
    p.add_argument("--port", type=int, default=6443)
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument("--output", required=True)
    p.add_argument("--connect-timeout", type=float, default=0.7)
    p.add_argument("--concurrency", type=int, default=64)
    p.add_argument("--max-hosts", type=int, default=1024)
    p.add_argument("--overall-timeout", type=float, default=8.0)
    p.set_defaults(func=cmd_scan_join)

    p = sub.add_parser("join-get", help="print endpoint host / token / hash from a validated join.json")
    p.add_argument("--file", required=True)
    p.add_argument("--field", required=True, choices=["endpoint", "token", "hash"])
    p.set_defaults(func=cmd_join_get)

    p = sub.add_parser("nodes-ready", help="summarize node Ready status and return 0 when expected nodes are Ready")
    p.add_argument("--file", required=True)
    p.add_argument("--expected", required=True)
    p.add_argument("--min", type=int, default=2)
    p.set_defaults(func=cmd_nodes_ready)

    p = sub.add_parser("nodes-verify", help="check node InternalIPs are overlay addresses")
    p.add_argument("--file", required=True)
    p.add_argument("--subnet", required=True)
    p.add_argument("--master-name", required=True)
    p.add_argument("--master-ip", required=True)
    p.set_defaults(func=cmd_nodes_verify)

    p = sub.add_parser("containerd-patch", help="set SystemdCgroup and sandbox image in containerd config.toml")
    p.add_argument("--config", required=True)
    p.add_argument("--sandbox", required=True)
    p.set_defaults(func=cmd_containerd_patch)

    p = sub.add_parser("token-ids", help="print bootstrap token ids (6 chars) from `kubeadm token list -o json` on stdin")
    p.set_defaults(func=cmd_token_ids)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
