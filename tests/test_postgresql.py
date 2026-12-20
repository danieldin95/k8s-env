"""Offline profile checks. No apt, systemd, real ENV, or external sockets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import queue
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from postgresql import bootstrap as pg, enroll
from common.runtime import Runtime

SPEC = json.loads((ROOT / "env.postgresql.json").read_text())
PREFIX = SPEC["networks"][0]["prefix"]
IPS = ["10.79.0.2", "10.79.0.3", "10.79.0.4"]
LABELS = "lightstar.io/cluster-environment=test\nnodes=3\npostgresql=true\nindex=2\n"


class Profile(unittest.TestCase):
    def test_inputs(self):
        self.assertEqual(SPEC["project"]["postCreate"], "postgresql/postcreate.py")
        conf = dict(line.split("=", 1) for line in (ROOT / "postgresql/config.env").read_text().splitlines()
                    if line and not line.startswith("#"))
        self.assertEqual(conf["OVERLAY_SUBNET"], PREFIX)
        self.assertEqual(int(conf["OVERLAY_MTU"]), SPEC["networks"][0]["mtu"])
        self.assertEqual(len(SPEC["members"]), 3)
        for i, member in enumerate(SPEC["members"], 1):
            text = "nodes=3\nlightstar.io/cluster-environment=test\n"
            text += "\n".join(f"{k}={v}" for k, v in member["labels"].items())
            self.assertEqual(pg.topology(text, PREFIX), ("test", i, IPS))
        for bad in ("nodes=2", "postgresql=false", "index=0", "index=4",
                    "lightstar.io/cluster-environment=../bad"):
            key = bad.split("=")[0]
            rest = "\n".join(line for line in LABELS.splitlines() if not line.startswith(key+"="))
            for text in (rest, rest+"\n"+bad, LABELS+bad):
                with self.assertRaises(ValueError):
                    pg.topology(text, PREFIX)
        with self.assertRaises(ValueError):
            pg.topology(LABELS+"master=true", PREFIX)
        nic = [{"mtu": 1450, "addr_info": [{"family": "inet", "local": IPS[1], "prefixlen": 24}]}]
        self.assertTrue(pg.network_ready(nic, PREFIX, 1450, IPS[1]))
        self.assertFalse(pg.network_ready([], PREFIX, 1450, IPS[1]))
        for interfaces, mtu, ip in [(nic, 1500, IPS[1]), (nic, 1450, IPS[0]), (nic*2, 1450, IPS[1])]:
            with self.assertRaises(ValueError):
                pg.network_ready(interfaces, PREFIX, mtu, ip)

    def test_render(self):
        for i, ip in enumerate(IPS, 1):
            cfg = pg.patroni_config("test", IPS, i, PREFIX)
            self.assertEqual(cfg["postgresql"]["listen"], f"{ip}:5432")
            self.assertEqual(cfg["restapi"]["listen"], f"{ip}:8008")
            self.assertEqual(cfg["restapi"]["verify_client"], "required")
            self.assertEqual(cfg["etcd3"]["hosts"], [x+":2379" for x in IPS])
            self.assertNotIn('"password"', json.dumps(cfg))
            db = cfg["postgresql"]
            self.assertEqual(db["authentication"]["replication"]["sslmode"], "verify-full")
            self.assertNotIn("trust", " ".join(db["pg_hba"]))
            env = dict(row.split("=", 1) for row in pg.etcd_config("test", IPS, i).splitlines())
            self.assertEqual(env["ETCD_NAME"], cfg["name"])
            self.assertEqual(env["ETCD_LISTEN_CLIENT_URLS"], f"https://{ip}:2379")
            self.assertEqual(env["ETCD_PEER_CLIENT_CERT_AUTH"], "true")
            for j, addr in enumerate(IPS, 1):
                self.assertIn(f"pg{j}=https://{addr}:2380", env["ETCD_INITIAL_CLUSTER"])
                self.assertIn(f"node{j} pg{j} replicator", db["pg_ident"])

    def test_enrollment(self):
        # Use Unix socket pairs with simulated source IPs. Only public CSRs and
        # certificates may cross the wire, even on first boot.
        incoming = queue.Queue()

        class Listener:
            def settimeout(self, value):
                self.timeout = value

            def accept(self):
                try:
                    return incoming.get(timeout=self.timeout)
                except queue.Empty:
                    raise socket.timeout()

            def close(self):
                pass

        def connect(address, timeout, source_address):
            server, client = socket.socketpair()
            incoming.put((server, source_address))
            return client

        original_send = enroll.send

        def checked_send(sock, message):
            self.assertNotIn("PRIVATE KEY", json.dumps(message))
            original_send(sock, message)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(socket, "create_server", return_value=closing(Listener())), \
                patch.object(socket, "create_connection", connect), patch.object(enroll, "send", checked_send):
            dirs = [Path(tmp) / str(i) for i in range(3)]
            with ThreadPoolExecutor(max_workers=3) as pool:
                for d in dirs:
                    d.mkdir(mode=0o700)
                futures = [pool.submit(enroll.enroll, "test", IPS, i, 18081, d, 25)
                           for i, d in enumerate(dirs, 1)]
                for task in futures:
                    task.result(timeout=45)
            self.assertEqual(len({(d/"ca.crt").read_bytes() for d in dirs}), 1)
            self.assertFalse(list(Path(tmp).rglob("ca.key")))
            for i, d in enumerate(dirs, 1):
                for role in ("pg", "etcd"):
                    leaf = d / (role+".crt")
                    for purpose in ("sslclient", "sslserver"):
                        enroll.openssl("verify", "-x509_strict", "-CAfile", dirs[0]/"ca.crt",
                                       "-purpose", purpose, leaf)
                    subject = enroll.openssl("x509", "-in", leaf, "-noout", "-subject")
                    self.assertIn(f"{role}{i}", subject)
                    with self.assertRaises(ssl.SSLError):
                        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(
                            leaf, dirs[i % 3]/(role+".key"))

    def test_enrollment_rejects_wrong_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, client = socket.socketpair()
            with client, server, patch.object(socket, "create_server") as create:
                create.return_value.__enter__.return_value.accept.return_value = (server, (IPS[1], 0))
                enroll.send(client, ["foreign", 2, {}])
                with self.assertRaisesRegex(ValueError, "ENV or index mismatch"):
                    enroll.enroll("test", IPS, 1, 18081, Path(tmp), 10)
                self.assertFalse(list(Path(tmp).rglob("ca.key")))

    def test_readiness(self):
        with patch.object(pg, "patroni_role") as check, patch.object(pg, "sql") as sql:
            for roles in (["primary"]*3, ["primary", "replica", None], ["replica"]*3):
                check.side_effect = roles
                self.assertIsNone(pg.cluster_ready(None, IPS, None))
            for streams in (IPS[0], IPS[0]+"\n"+IPS[0], IPS[0]+"\n"+IPS[1]):
                check.side_effect = ["replica", "primary", "replica"]
                sql.return_value = streams
                self.assertIsNone(pg.cluster_ready(None, IPS, None))
            check.side_effect = ["replica", "primary", "replica"]
            sql.return_value = IPS[0]+"\n"+IPS[2]
            self.assertEqual(pg.cluster_ready(None, IPS, None), IPS[1])

    def test_probe(self):
        with patch.object(pg.secrets, "token_hex", return_value="abcdef"), \
                patch.object(pg, "sql") as sql, patch("common.runtime.time.sleep"), \
                redirect_stdout(io.StringIO()):
            sql.side_effect = ["", "", "abcdef", "abcdef", ""]
            pg.verify_replication(Runtime(15), IPS, IPS[2])
            self.assertEqual([c.args[1] for c in sql.call_args_list], [IPS[i] for i in (2, 0, 0, 1, 2)])
            self.assertIn("DROP TABLE", sql.call_args.args[2])
            with patch.object(Runtime, "wait", side_effect=TimeoutError):
                sql.side_effect = ["", ""]
                with self.assertRaises(TimeoutError):
                    pg.verify_replication(Runtime(15), IPS, IPS[2])
                self.assertIn("DROP TABLE", sql.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
