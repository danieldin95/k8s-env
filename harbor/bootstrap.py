"""Install the pinned Harbor bundle and exercise its HTTPS registry."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import ssl
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit

from common.guest import prepare, write
from common.runtime import entry, log

ROOT = Path("/opt/polar-harbor")
BUNDLE = ROOT / "harbor"
CA = ROOT / "ca.crt"


def render(template, ip, admin, database):
    fields = {"hostname": ip, "  certificate": ROOT / "server.crt",
              "  private_key": ROOT / "server.key", "harbor_admin_password": admin,
              "  password": database, "data_volume": ROOT / "data"}
    for key, value in fields.items():
        template, count = re.subn(rf"^{key}: .*", f"{key}: {value}", template, flags=re.M)
        if count != 1:
            raise ValueError(f"unexpected Harbor template field: {key}")
    return template


def private_ports(compose, ip):
    for pair in ("80:8080", "443:8443"):
        compose, count = re.subn(rf"^      - {pair}\s*$", f'      - "{ip}:{pair}"',
                                 compose, flags=re.M)
        if count != 1:
            raise ValueError("unexpected nginx port mapping")
    return compose


def certificates(rt, ip):
    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        key, csr, ext = (Path(tmp) / f for f in ("ca.key", "server.csr", "server.ext"))
        ext.write_text(f"subjectAltName=IP:{ip}\nbasicConstraints=CA:FALSE\n"
                       "extendedKeyUsage=serverAuth\nkeyUsage=digitalSignature,keyEncipherment\n")
        rt.run("openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "398",
               "-subj", "/CN=Polar Harbor CA", "-addext", "basicConstraints=critical,CA:TRUE",
               "-keyout", key, "-out", CA, sensitive=True)
        rt.run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={ip}",
               "-keyout", ROOT / "server.key", "-out", csr, sensitive=True)
        rt.run("openssl", "x509", "-req", "-in", csr, "-CA", CA, "-CAkey", key, "-days", "397",
               "-extfile", ext, "-out", ROOT / "server.crt", sensitive=True)
    trust = Path("/etc/docker/certs.d") / ip
    trust.mkdir(parents=True)
    shutil.copyfile(CA, trust / "ca.crt")
    # The registry's token endpoint uses dockerd's default CA pool.
    dropin = Path("/etc/systemd/system/docker.service.d")
    dropin.mkdir(exist_ok=True)
    write(dropin / "polar-harbor.conf",
          f"[Service]\nEnvironment=SSL_CERT_DIR=/etc/ssl/certs:{trust}\n", mode=0o644)
    rt.service("daemon-reload")
    rt.service("enable", "docker.service")
    rt.service("restart", "docker.service", timeout=90)


def download(rt, cfg, archive):
    # Resolve once. Keep the temporary signed URL out of argv and logs.
    asset = int(cfg["HARBOR_ASSET_ID"])
    size = int(cfg["HARBOR_BYTES"])
    url = f"https://api.github.com/repos/goharbor/harbor/releases/assets/{asset}"
    options = ["curl", "-fsS", "--proto", "=https", "--retry", "5",
               "--retry-all-errors", "--connect-timeout", "10", "--max-time", "100"]
    with rt.limit(1800), tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        location = rt.run(*options, "-H", "Accept: application/octet-stream", "-o", "/dev/null",
                          "-w", "%{redirect_url}", url, timeout=180, sensitive=True)
        if (urlsplit(location).hostname != "release-assets.githubusercontent.com"
                or not location.startswith("https://") or any(c in location for c in '"\\\r\n')):
            raise ValueError("unexpected GitHub release redirect")
        request = f'url = "{location}"\n'.encode()
        chunk = 8 * 2**20

        def fetch(start):
            end = min(start + chunk, size)
            path = Path(tmp) / str(start)
            code = rt.run(*options, "--config", "-", "-r", f"{start}-{end-1}",
                          "--max-filesize", end-start, "-o", path, "-w", "%{response_code}",
                          data=request, timeout=680, sensitive=True)
            if code != "206" or path.stat().st_size != end-start:
                raise ValueError(f"unexpected Harbor range response at byte {start}")
            return path

        with ThreadPoolExecutor(max_workers=6) as pool, archive.open("wb") as dest:
            for part in pool.map(fetch, range(0, size, chunk)):
                with part.open("rb") as stream:
                    shutil.copyfileobj(stream, dest)
                part.unlink()


def install(rt, cfg, ip, admin):
    version = cfg["HARBOR_VERSION"]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("invalid Harbor version")
    archive = ROOT / "installer.tgz"
    log(f"downloading {version} offline installer")
    download(rt, cfg, archive)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != cfg["HARBOR_SHA256"]:
            raise ValueError("Harbor installer checksum mismatch")
    rt.run("tar", "-xzf", archive, "--no-same-owner", "-C", ROOT, timeout=180)
    archive.unlink()
    os.chdir(BUNDLE)
    images, = BUNDLE.glob("harbor*.tar.gz")
    rt.run("docker", "load", "-i", images, timeout=600)
    images.unlink()
    write(BUNDLE/"harbor.yml", render(Path("harbor.yml.tmpl").read_text(), ip, admin,
                                      secrets.token_hex(16)))
    rt.run("./prepare", timeout=180, sensitive=True)
    compose = BUNDLE/"docker-compose.yml"
    write(compose, private_ports(compose.read_text(), ip))
    rt.run("docker", "compose", "up", "-d", "--pull", "never", timeout=300)


def healthy(ip, context):
    conn = http.client.HTTPSConnection(ip, context=context, timeout=5)
    try:
        conn.request("GET", "/api/v2.0/health")
        response = conn.getresponse()
        return response.status == 200 and json.load(response).get("status") == "healthy"
    finally:
        conn.close()


def verify(rt, ip, admin):
    context = ssl.create_default_context(cafile=str(CA))
    rt.wait("Harbor API and components", 600, lambda: healthy(ip, context))
    # Exercise both directions with a tiny local image, independent of Docker Hub.
    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        def docker(*args, data=None):
            return rt.run("docker", "--config", tmp, *args, data=data, sensitive=True, timeout=120)

        docker("login", ip, "-u", "admin", "--password-stdin", data=(admin+"\n").encode())
        image = f"{ip}/library/polar-probe:latest"
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            marker = tarfile.TarInfo("polar-probe")
            marker.size = len(ip)
            archive.addfile(marker, io.BytesIO(ip.encode()))
        docker("import", "-", image, data=payload.getvalue())
        before = docker("image", "inspect", "--format", "{{.Id}}", image)
        docker("push", image)
        docker("image", "rm", image)
        docker("pull", image)
        if docker("image", "inspect", "--format", "{{.Id}}", image) != before:
            raise RuntimeError("pulled image ID mismatch")
    log(f"Harbor healthy, push and pull verified at https://{ip}")


def main():
    if platform.machine() != "x86_64":
        raise RuntimeError("Harbor installer requires amd64")
    rt, node, cfg = prepare("harbor", [ROOT, "/data", "/var/lib/docker", "/etc/docker"],
                            ["ca-certificates", "curl", "docker.io", "docker-compose-v2"])
    if shutil.disk_usage("/opt").free < 12 * 2**30:
        raise RuntimeError("need 12 GiB free for Harbor")
    ROOT.mkdir(mode=0o700)
    admin = "Aa1" + secrets.token_hex(12)
    write(ROOT / "admin.password", admin + "\n")
    certificates(rt, node.ip)
    install(rt, cfg, node.ip, admin)
    verify(rt, node.ip, admin)


if __name__ == "__main__":
    sys.exit(entry(main))
