"""A team server: where the platform listens and over what, which names MCP answers to, the certificate it
can make for itself, and its backups (docs/deployment.md)."""

import os
import ssl
import sys
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx2
from cryptography import x509

from hub import local, public
from hub.app import create_app
from scripts import backup, make_cert

INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}


@contextmanager
def settings(**values: str):
    """Exactly these AIPM_ settings, none inherited from the machine running the tests."""
    kept = {name: value for name, value in os.environ.items() if not name.startswith("AIPM_")}
    with patch.dict(os.environ, {**kept, **values}, clear=True):
        yield


class Listening(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "tls").mkdir()
        for name in ("server.pem", "server-key.pem"):
            (self.root / "tls" / name).write_text("test", encoding="ascii")
        patcher = patch.object(local, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, **values: str) -> str:
        with settings(**values), self.assertRaises(SystemExit) as stopped:
            local.serve_options()
        return str(stopped.exception)

    def test_by_default_only_this_computer_over_http(self):
        with settings():
            self.assertEqual(local.serve_options(), {"host": "127.0.0.1", "port": 18765})
        with settings(AIPM_BIND="127.0.0.2", AIPM_PORT="18800"):
            self.assertEqual(local.serve_options(), {"host": "127.0.0.2", "port": 18800})

    def test_other_computers_only_over_https_under_a_public_address(self):
        tls = {"AIPM_TLS_CERT": "tls/server.pem", "AIPM_TLS_KEY": "tls/server-key.pem"}
        self.assertIn("HTTPS", self.refused(AIPM_BIND="0.0.0.0"))
        self.assertIn("AIPM_PUBLIC_URL", self.refused(AIPM_BIND="0.0.0.0", **tls))
        with settings(AIPM_BIND="0.0.0.0", AIPM_PUBLIC_URL="https://aipm.example.lan:18765", **tls):
            self.assertEqual(local.serve_options(), {
                "host": "0.0.0.0", "port": 18765,
                "ssl_certfile": str(self.root / "tls" / "server.pem"),
                "ssl_keyfile": str(self.root / "tls" / "server-key.pem"),
            })

    def test_settings_that_cannot_work_stop_the_start(self):
        tls = {"AIPM_BIND": "0.0.0.0", "AIPM_PUBLIC_URL": "https://aipm.example.lan"}
        self.assertIn("一起", self.refused(AIPM_TLS_CERT="tls/server.pem"))
        self.assertIn("找不到", self.refused(AIPM_TLS_CERT="tls/missing.pem", AIPM_TLS_KEY="tls/server-key.pem"))
        self.assertIn("端口", self.refused(AIPM_PORT="https"))
        for address in ("http://aipm.example.lan", "https://aipm.example.lan/hub", "https://someone@aipm.example.lan",
                        "aipm.example.lan", "https://aipm.example.lan:port"):
            self.assertIn("AIPM_PUBLIC_URL", self.refused(
                AIPM_TLS_CERT="tls/server.pem", AIPM_TLS_KEY="tls/server-key.pem", **{**tls, "AIPM_PUBLIC_URL": address},
            ))

    def test_it_can_log_to_a_file_and_moves_a_big_log_aside(self):
        log = self.root / ".local" / "logs" / "platform.log"
        log.parent.mkdir(parents=True)
        log.write_bytes(b"x" * (local.LOG_ROLLOVER + 1))
        streams = sys.stdout, sys.stderr
        try:
            with settings(AIPM_LOG_FILE=".local/logs/platform.log"), patch.object(local, "_log", None):
                local.log_to_file()
                print("已启动")
                local._log.close()
        finally:
            sys.stdout, sys.stderr = streams
        self.assertEqual(log.read_text(encoding="utf-8"), "已启动\n")
        self.assertEqual(log.with_name("platform.log.1").stat().st_size, local.LOG_ROLLOVER + 1)

    def test_runtime_log_rolls_over_without_restart(self):
        log = self.root / ".local" / "logs" / "platform.log"
        log.parent.mkdir(parents=True)
        streams = sys.stdout, sys.stderr
        try:
            with settings(AIPM_LOG_FILE=".local/logs/platform.log"), patch.object(local, "_log", None), \
                 patch.object(local, "LOG_ROLLOVER", 64):
                local.log_to_file()
                for index in range(10):
                    print(f"line-{index:02d}-" + "a" * 20)
                local._log.close()
        finally:
            sys.stdout, sys.stderr = streams
        self.assertLessEqual(log.stat().st_size, 64)
        self.assertTrue(log.with_name("platform.log.1").is_file())
        self.assertLessEqual(log.with_name("platform.log.1").stat().st_size, 64)


class PublicAddress(unittest.IsolatedAsyncioTestCase):
    def test_the_address_is_reduced_to_its_origin_and_host(self):
        for raw, expected in (
            ("https://AIPM.example.lan:18765/", ("https://aipm.example.lan:18765", "aipm.example.lan")),
            ("https://aipm.example.lan", ("https://aipm.example.lan", "aipm.example.lan")),
            ("https://[fd00::5]:8443", ("https://[fd00::5]:8443", "[fd00::5]")),
            ("http://127.0.0.1:18765", ("http://127.0.0.1:18765", "127.0.0.1")),
        ):
            with settings(AIPM_PUBLIC_URL=raw):
                self.assertEqual(public.public_address(), expected)
        with settings():
            self.assertIsNone(public.public_address())
            self.assertIsNone(public.transport_security())

    async def status(self, host: str, **values: str) -> int:
        with settings(AIPM_TOKEN="deploy-test-token", AIPM_ACTOR="本机测试员", **values):
            app = create_app()
        # Saving the skill files' versions at start needs a database; answering initialize does not.
        with patch("hub.skills.keep_library"):
            async with app.router.lifespan_context(app), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=f"https://{host}",
            ) as http:
                response = await http.post("/mcp", json=INITIALIZE, headers={
                    "Authorization": "Bearer deploy-test-token", "Accept": "application/json, text/event-stream",
                })
                return response.status_code

    async def test_mcp_answers_only_to_the_platforms_own_names(self):
        served = {"AIPM_PUBLIC_URL": "https://aipm.example.lan:18765"}
        self.assertEqual(await self.status("aipm.example.lan:18765", **served), 200)
        self.assertEqual(await self.status("aipm.example.lan", **served), 200)
        self.assertEqual(await self.status("127.0.0.1:18765", **served), 200)
        self.assertEqual(await self.status("rebound.example.com", **served), 421)
        # Without a public address the SDK's own rule stands: loopback names only.
        self.assertEqual(await self.status("127.0.0.1:18765"), 200)
        self.assertEqual(await self.status("aipm.example.lan:18765"), 421)


class Certificate(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name) / "tls"

    def load(self, name: str) -> x509.Certificate:
        return x509.load_pem_x509_certificate((self.out / name).read_bytes())

    def test_a_server_certificate_signed_by_our_own_authority(self):
        made = make_cert.server_certificate(["aipm.example.lan", "10.0.0.5"], self.out, 30)
        self.assertTrue(made["new_authority"])
        self.assertEqual(made["names"], ["aipm.example.lan", "10.0.0.5", "localhost", "127.0.0.1"])
        authority, server = self.load("ca.pem"), self.load("server.pem")
        server.verify_directly_issued_by(authority)
        names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        self.assertEqual(names.get_values_for_type(x509.DNSName), ["aipm.example.lan", "localhost"])
        self.assertEqual([str(ip) for ip in names.get_values_for_type(x509.IPAddress)], ["10.0.0.5", "127.0.0.1"])
        self.assertEqual(self.handshake("aipm.example.lan"), "aipm.example.lan")
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.handshake("elsewhere.example.lan")

    def test_running_again_keeps_the_authority_members_already_trust(self):
        first = make_cert.server_certificate(["aipm.example.lan"], self.out, 30)
        old_server = (self.out / "server.pem").read_bytes()
        again = make_cert.server_certificate(["aipm.example.lan", "aipm"], self.out, 30)
        self.assertFalse(again["new_authority"])
        self.assertEqual(again["authority_sha256"], first["authority_sha256"])
        self.assertNotEqual((self.out / "server.pem").read_bytes(), old_server)
        self.assertEqual(self.handshake("aipm"), "aipm.example.lan")
        (self.out / "ca-key.pem").write_bytes((self.out / "server-key.pem").read_bytes())
        with self.assertRaises(SystemExit):
            make_cert.server_certificate(["aipm.example.lan"], self.out, 30)

    def handshake(self, name: str) -> str:
        """Run a TLS handshake in memory, the client trusting only our authority; returns the server's common name."""
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(self.out / "server.pem", self.out / "server-key.pem")
        client = ssl.create_default_context(cafile=self.out / "ca.pem")
        pipes = [ssl.MemoryBIO() for _ in range(4)]
        talking = client.wrap_bio(pipes[0], pipes[1], server_hostname=name)
        answering = server.wrap_bio(pipes[2], pipes[3], server_side=True)
        for _ in range(10):
            done = 0
            for end in (talking, answering):
                try:
                    end.do_handshake()
                    done += 1
                except ssl.SSLWantReadError:
                    pass
            pipes[2].write(pipes[1].read())
            pipes[0].write(pipes[3].read())
            if done == 2:
                break
        subject = dict(item[0] for item in talking.getpeercert()["subject"])
        return subject["commonName"]


class Backups(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_only_the_newest_backups_are_kept_and_nothing_else_is_touched(self):
        names = [f"aipm-backup-202612{day:02d}-033000.zip" for day in range(1, 6)]
        for name in [*names, "notes.txt", "aipm-backup-old.zip"]:
            (self.folder / name).write_bytes(b"")
        gone = backup.prune(self.folder, 2)
        self.assertEqual([path.name for path in gone], names[:3])
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()),
                         ["aipm-backup-20261204-033000.zip", "aipm-backup-20261205-033000.zip", "aipm-backup-old.zip", "notes.txt"])

    def test_backups_older_than_seven_days_and_stale_partials_are_pruned(self):
        import datetime
        now = datetime.datetime(2026, 12, 15, 12, 0, 0)
        names = [
            "aipm-backup-20261201-033000.zip",  # 14 days old -> removed
            "aipm-backup-20261207-033000.zip",  # 8 days old -> removed
            "aipm-backup-20261209-033000.zip",  # 6 days old -> kept
            "aipm-backup-20261215-033000.zip",  # today -> kept
        ]
        for name in names:
            (self.folder / name).write_bytes(b"")
        stale_partial = self.folder / ".aipm-backup-20261210-033000.zip.partial"
        stale_partial.write_bytes(b"cut")
        old_ts = (now - datetime.timedelta(days=2)).timestamp()
        os.utime(stale_partial, (old_ts, old_ts))

        gone = backup.prune(self.folder, keep=7, keep_days=7, now=now)
        self.assertEqual([p.name for p in gone], names[:2])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), names[2:])

        # Even if all backups are older than 7 days, the single newest backup is still preserved.
        future = datetime.datetime(2026, 12, 31, 12, 0, 0)
        gone_later = backup.prune(self.folder, keep=7, keep_days=7, now=future)
        self.assertEqual([p.name for p in gone_later], [names[2]])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [names[3]])

    def test_a_backup_counts_only_with_a_finished_dump(self):
        def archive(name: str, dump: bytes) -> Path:
            path = self.folder / name
            with zipfile.ZipFile(path, "w") as packed:
                packed.writestr(backup.DUMP, dump)
            return path
        backup.check(archive("whole.zip", b"CREATE TABLE t ();\n" * 1000 + backup.DUMP_END + b"\n"))
        with self.assertRaises(SystemExit):
            backup.check(archive("cut.zip", b"CREATE TABLE t ();\n" * 1000))


if __name__ == "__main__":
    unittest.main()
