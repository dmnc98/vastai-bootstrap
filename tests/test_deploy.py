"""Tests deploy.py against a fake vastai CLI and a fake Cloudflare API. No accounts needed."""
import base64
import contextlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import deploy

FAKE_VASTAI = """#!%s
import json, os, sys
path = os.environ["FAKE_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state["calls"].append(args)
command = " ".join(args[:2])
out = []
if command == "search offers":
    out = [{"id": i, "num_gpus": 1, "gpu_name": "RTX 4090", "gpu_total_ram": 24576, "dph_total": 0.3,
            "inet_down": 900.0, "geolocation": "DE"} for i in state["offers"]]
elif command == "create instance":
    if int(args[2]) in state["taken"]:
        out = {"error": True, "status_code": 410, "msg": "offer is gone"}
    else:
        state["instances"] = [{"id": 77, "num_gpus": 1, "gpu_name": "RTX 4090", "dph_total": 0.3,
                               "actual_status": state["status"]}]
        out = {"success": True, "new_contract": 77}
elif command == "show instances":
    out = state["instances"]
elif command == "show instance":
    out = state["instances"][0]
elif command == "destroy instance":
    state["instances"] = []
    out = {"success": True}
json.dump(state, open(path, "w"))
print(json.dumps(out))
""" % sys.executable


class FakeCloudflare(BaseHTTPRequestHandler):
    tunnels, records, config = [], [], None

    def reply(self, result, status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps({"result": result, "errors": [] if status == 200 else [{"code": 1, "message": "no"}]}).encode())

    def handle_request(self):
        cls = FakeCloudflare
        if self.headers["Authorization"] != "Bearer cf-token":
            return self.reply(None, 403)
        url = urlparse(self.path)
        name = parse_qs(url.query).get("name", [""])[0]
        length = int(self.headers["Content-Length"] or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        route = (self.command, re.sub(r"(T|R)\d", r"\1", url.path))
        if route == ("GET", "/zones"):
            return self.reply([{"id": "Z", "name": name, "account": {"id": "A"}}] if name == "example.com" else [])
        if route == ("GET", "/accounts/A/cfd_tunnel"):
            return self.reply([t for t in cls.tunnels if t["name"] == name])
        if route == ("POST", "/accounts/A/cfd_tunnel"):
            cls.tunnels.append({"id": "T1", "name": body["name"]})
            return self.reply(cls.tunnels[-1])
        if route == ("PUT", "/accounts/A/cfd_tunnel/T/configurations"):
            cls.config = body
            return self.reply({})
        if route == ("GET", "/accounts/A/cfd_tunnel/T/token"):
            return self.reply("tunnel-token=")
        if route == ("DELETE", "/accounts/A/cfd_tunnel/T"):
            cls.tunnels.clear()
            return self.reply({})
        if route == ("GET", "/zones/Z/dns_records"):
            return self.reply(cls.records)
        if route == ("POST", "/zones/Z/dns_records"):
            cls.records.append(dict(body, id="R1"))
            return self.reply({})
        if route == ("DELETE", "/zones/Z/dns_records/R"):
            cls.records.clear()
            return self.reply({})
        self.reply(None, 404)

    do_GET = do_POST = do_PUT = do_DELETE = handle_request

    def log_message(self, *args):
        pass


class DeployTest(unittest.TestCase):
    def setUp(self):
        FakeCloudflare.tunnels, FakeCloudflare.records, FakeCloudflare.config = [], [], None
        server = HTTPServer(("127.0.0.1", 0), FakeCloudflare)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        cli = self.dir / "vastai"
        cli.write_text(FAKE_VASTAI)
        cli.chmod(0o755)
        self.save(calls=[], offers=[1, 2, 3], taken=[], instances=[], status="running")
        self.env_file = self.dir / ".env"
        self.write_env()

        self.api = {"/health": (200, ""), "anonymous": (401, ""), "authorized": (200, '{"data":[{"id":"org/model"}]}')}
        for patch in (
            mock.patch.dict(os.environ, {"PATH": f"{self.dir}:/usr/bin:/bin", "FAKE_STATE": str(self.dir / "state")}, clear=True),
            mock.patch.object(deploy, "CLOUDFLARE_API", f"http://127.0.0.1:{server.server_port}"),
            mock.patch.object(deploy, "request_api", self.fake_api),
            mock.patch.object(deploy.time, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_api(self, config, path, token=None, **kwargs):
        return self.api[path if path == "/health" else "authorized" if token else "anonymous"]

    def write_env(self, **overrides):
        values = {"HOSTNAME": "llm.example.com", "VLLM_MODEL": "org/model", "CLOUDFLARE_API_TOKEN": "cf-token",
                  "VLLM_ARGS": """--hf-overrides '{"a": 1}'""", "IMAGE": "ghcr.io/me/img:1", "API_TOKENS": "", **overrides}
        self.env_file.write_text("# comment\n\n" + "".join(f"{k}={v}\n" for k, v in values.items()))

    def save(self, **state):
        (self.dir / "state").write_text(json.dumps(state))

    def update(self, **changes):
        self.save(**{**self.state(), **changes})

    def state(self):
        return json.loads((self.dir / "state").read_text())

    def calls(self, command):
        return [c for c in self.state()["calls"] if " ".join(c[:2]) == command]

    def run_cli(self, *args):
        """Returns (error message or None, output)."""
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["deploy.py", "--env-file", str(self.env_file), *args]):
            with contextlib.redirect_stdout(output):
                try:
                    deploy.main()
                except SystemExit as error:
                    return str(error.code), output.getvalue()
        return None, output.getvalue()

    def test_up_then_down(self):
        self.update(taken=[1])  # the cheapest offer is snatched away
        error, output = self.run_cli("up", "--yes")
        self.assertIsNone(error)
        self.assertIn("https://llm.example.com/v1", output)

        create = self.calls("create instance")
        self.assertEqual([c[2] for c in create], ["1", "2"])
        self.assertEqual(create[1][-1], "--args")
        self.assertIn("ghcr.io/me/img:1", create[1])
        env = dict(re.findall(r'-e (\w+)="([^"]*)"', create[1][create[1].index("--env") + 1]))
        self.assertEqual(base64.b64decode(env["VLLM_ARGS_B64"]).decode(), """--hf-overrides '{"a": 1}'""")
        self.assertEqual(env["CLOUDFLARE_TUNNEL_TOKEN"], "tunnel-token=")
        self.assertNotIn("HF_TOKEN", env)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", env)

        self.assertIn(f"API_TOKENS={env['API_TOKENS']}\n", self.env_file.read_text())
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertNotIn(env["API_TOKENS"], output)

        self.assertEqual(FakeCloudflare.records[0]["content"], "T1.cfargotunnel.com")
        self.assertTrue(FakeCloudflare.records[0]["proxied"])
        self.assertEqual(FakeCloudflare.config["config"]["ingress"][0], {"hostname": "llm.example.com", "service": "http://localhost:8000"})

        error, _ = self.run_cli("up", "--yes")
        self.assertIn("already serves", error)

        self.assertIsNone(self.run_cli("down", "--yes")[0])
        self.assertIn("--yes", self.calls("destroy instance")[0])
        self.assertEqual(len(FakeCloudflare.tunnels), 1)  # kept for the next `up`

        self.assertIsNone(self.run_cli("up", "--yes")[0])  # reuses tunnel, record and API token
        self.assertEqual((len(FakeCloudflare.tunnels), len(FakeCloudflare.records)), (1, 1))
        self.assertIn(env["API_TOKENS"], " ".join(self.calls("create instance")[-1]))

        self.assertIsNone(self.run_cli("down", "--yes", "--purge")[0])
        self.assertEqual((FakeCloudflare.tunnels, FakeCloudflare.records), ([], []))

    def test_never_touches_foreign_dns_records(self):
        FakeCloudflare.records = [{"id": "R9", "type": "A", "name": "llm.example.com", "content": "192.0.2.1"}]
        error, _ = self.run_cli("up", "--yes")
        self.assertIn("already has a DNS record", error)
        self.assertEqual((FakeCloudflare.tunnels, self.calls("create instance")), ([], []))

    def test_does_not_rent_when_unattended_without_yes(self):
        with mock.patch.object(sys, "stdin", io.StringIO()):
            error, _ = self.run_cli("up")
        self.assertIn("--yes", error)
        self.assertEqual((FakeCloudflare.tunnels, self.calls("create instance")), ([], []))

    def test_failures_say_that_billing_continues(self):
        self.update(status="exited")
        self.assertIn("being billed", self.run_cli("up", "--yes")[0])
        self.update(status="running", instances=[])
        self.write_env(WAIT_MINUTES="0")
        self.assertIn("being billed", self.run_cli("up", "--yes")[0])

    def test_reports_missing_authentication(self):
        self.api["anonymous"] = (200, "")
        self.assertIn("WITHOUT a token", self.run_cli("up", "--yes")[0])

    def test_no_offers_and_all_offers_taken(self):
        self.update(taken=[1, 2, 3])
        self.assertIn("nothing is running", self.run_cli("up", "--yes")[0])
        self.update(offers=[])
        self.assertIn("MAX_PRICE", self.run_cli("up", "--yes")[0])

    def test_rejects_bad_configuration(self):
        for bad in ({"HOSTNAME": "https://llm.example.com"}, {"HOSTNAME": "llm.example.org"}, {"API_TOKENS": "short"},
                    {"MAX_PRICE": "cheap"}, {"VLLM_MODEL": ""}, {"HF_TOKEN": 'a"b'}, {"CLOUDFLARE_API_TOKEN": "wrong"}):
            with self.subTest(bad):
                self.write_env(**bad)
                self.assertIsNotNone(self.run_cli("up", "--yes")[0])
                self.assertEqual(self.calls("create instance"), [])

    def test_ssh_and_private_registry(self):
        self.write_env(VAST_SSH="1", REGISTRY_USER="me", REGISTRY_TOKEN="ghp_x")
        self.assertIsNone(self.run_cli("up", "--yes")[0])
        create = self.calls("create instance")[0]
        self.assertEqual(create[create.index("--login") + 1], "-u me -p ghp_x ghcr.io")
        self.assertEqual(create[create.index("--onstart-cmd") + 1], "/opt/bootstrap/entrypoint.sh")
        self.assertNotIn("--args", create)


if __name__ == "__main__":
    unittest.main()
