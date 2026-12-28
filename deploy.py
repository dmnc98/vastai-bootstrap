#!/usr/bin/env python3
"""Provision a vast.ai GPU machine that serves an LLM at https://$HOSTNAME.

Configuration comes from .env (see .env.example); real environment variables win.
Needs Python 3.9+ and the `vastai` CLI, no other dependencies.
"""
import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLOUDFLARE_API = os.environ.get("CLOUDFLARE_API_URL", "https://api.cloudflare.com/client/v4")
PROXY_URL = "http://localhost:8000"  # where Caddy listens inside the container
CUDA_VERSION = "13.2"  # required by the vLLM image, keep in step with the Dockerfile
USER_AGENT = "vastai-bootstrap/1.0"  # Cloudflare may block Python's default one
TOKENS_PATTERN = r"[A-Za-z0-9_-]{24,}(,[A-Za-z0-9_-]{24,})*"
DEFAULTS = {"NUM_GPUS": "1", "MIN_VRAM_GB": "24", "MAX_PRICE": "0.60", "DISK_GB": "80", "WAIT_MINUTES": "45"}


def die(message):
    sys.exit(f"error: {message}")


def confirm(question, assume_yes):
    if assume_yes:
        return
    if not sys.stdin.isatty():
        die("not a terminal, pass --yes to confirm")
    if input(f"{question} [y/N] ").strip().lower() not in ("y", "yes"):
        sys.exit("Aborted.")


# --- configuration ---------------------------------------------------------------------


class Config:
    def __init__(self, path):
        self.path = path
        self.values = dict(DEFAULTS)
        if not path.exists():
            die(f"{path} not found, create it with: cp .env.example .env")
        for number, line in enumerate(path.read_text().splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator:
                die(f"{path}:{number}: expected KEY=value")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if value:
                self.values[key.strip()] = value
        # HOSTNAME is set by many shells, so for that one only the file counts.
        self.values.update({k: v for k, v in os.environ.items() if v and k != "HOSTNAME"})

    def get(self, key):
        return self.values.get(key, "")

    def need(self, key):
        return self.get(key) or die(f"{key} is not set in {self.path}")

    def number(self, key):
        try:
            return float(self.need(key))
        except ValueError:
            die(f"{key} must be a number, not {self.get(key)!r}")

    @property
    def hostname(self):
        hostname = self.need("HOSTNAME").lower()
        if not re.fullmatch(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", hostname):
            die(f"HOSTNAME must be a plain hostname like llm.example.com, not {hostname!r}")
        return hostname

    @property
    def label(self):
        """Identifies our instance on vast.ai and our tunnel on Cloudflare."""
        return f"vast-llm-{self.hostname}"

    @property
    def image(self):
        if self.get("IMAGE"):
            return self.get("IMAGE")
        git = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"], capture_output=True, text=True)
        match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?/?$", git.stdout.strip())
        if not match:
            die("IMAGE is not set and there is no GitHub remote to derive it from")
        return f"ghcr.io/{match.group(1).lower()}:latest"

    def api_tokens(self):
        tokens = self.get("API_TOKENS")
        if not tokens:
            tokens = secrets.token_urlsafe(32)
            text = self.path.read_text()
            if re.search(r"^API_TOKENS=.*$", text, re.M):
                text = re.sub(r"^API_TOKENS=.*$", f"API_TOKENS={tokens}", text, count=1, flags=re.M)
            else:
                text = f"{text.rstrip()}\nAPI_TOKENS={tokens}\n"
            self.path.write_text(text)
            self.path.chmod(0o600)
            self.values["API_TOKENS"] = tokens
            print(f"Generated an API token and saved it as API_TOKENS in {self.path}")
        if not re.fullmatch(TOKENS_PATTERN, tokens):
            die("API_TOKENS must be comma-separated, each 24+ characters of A-Z a-z 0-9 _ -")
        return tokens


# --- vast.ai ---------------------------------------------------------------------------


class VastError(Exception):
    pass


class Vast:
    def __init__(self, config):
        if not shutil.which("vastai"):
            die("the vastai CLI is not installed: curl -fsSL https://vast.ai/install.sh | bash")
        self.env = dict(os.environ)
        if config.get("VAST_API_KEY"):
            self.env["VAST_API_KEY"] = config.get("VAST_API_KEY")

    def text(self, *args):
        result = subprocess.run(["vastai", *args], capture_output=True, text=True, env=self.env)
        return (result.stdout + result.stderr).strip()

    def json(self, *args):
        """Run a command that has --raw among its arguments. Never prints them: they hold secrets."""
        result = subprocess.run(["vastai", *args], capture_output=True, text=True, env=self.env)
        output = result.stdout.strip() or result.stderr.strip()
        try:
            data = json.loads(output)
        except ValueError:
            raise VastError(output or f"exit status {result.returncode}")
        # The CLI exits with 0 even when the API call failed.
        if isinstance(data, dict) and (data.get("error") is True or data.get("success") is False):
            hint = " (check VAST_API_KEY)" if data.get("status_code") in (401, 403) else ""
            raise VastError(f"{data.get('msg') or json.dumps(data)}{hint}")
        return data

    def instances(self, label):
        return self.json("show", "instances", "--label", label, "--raw")

    def instance(self, instance_id):
        data = self.json("show", "instance", str(instance_id), "--raw")
        return None if "instances" in data and data["instances"] is None else data

    def offers(self, config):
        query = [
            f"num_gpus={config.number('NUM_GPUS'):.0f}",
            f"gpu_total_ram>={config.number('MIN_VRAM_GB'):g}",
            f"dph<={config.number('MAX_PRICE'):g}",
            f"disk_space>={config.number('DISK_GB'):g}",
            f"cuda_vers>={CUDA_VERSION}",
            "gpu_arch=nvidia",
            "compute_cap>=800",  # Ampere or newer; older GPUs lack bf16, the usual model format
            "cpu_arch=amd64",
            "reliability>0.98",
            "inet_down>=500",
        ]
        if config.get("GPU_NAME"):
            query.append(f"gpu_name={config.get('GPU_NAME').replace(' ', '_')}")
        query.append(config.get("VAST_EXTRA_QUERY"))
        # Limit the list here instead of with a small --limit: the CLI applies some filters
        # (e.g. geolocation) only after the limit, which would hide matching machines.
        return self.json("search", "offers", " ".join(query).strip(), "-o", "dph", "--limit", "500",
                         "--storage", f"{config.number('DISK_GB'):g}", "--raw")[:10]

    def create(self, offer, config, env):
        options = []
        for key, value in env.items():
            if re.search(r"['\"\n]", value):  # the CLI would silently mangle these
                die(f"{key} must not contain quotes or line breaks")
            if value:
                options.append(f'-e {key}="{value}"')
        command = ["create", "instance", str(offer["id"]), "--image", config.image, "--label", config.label,
                   "--disk", f"{config.number('DISK_GB'):g}", "--env", " ".join(options), "--cancel-unavail", "--raw"]
        if config.get("REGISTRY_TOKEN"):
            registry = config.image.split("/")[0]
            command += ["--login", f"-u {config.need('REGISTRY_USER')} -p {config.get('REGISTRY_TOKEN')} {registry}"]
        if config.get("VAST_SSH") in ("1", "true", "yes"):
            command += ["--ssh", "--direct", "--onstart-cmd", "/opt/bootstrap/entrypoint.sh"]
        else:
            command += ["--args"]  # nothing after it: run the image's own entrypoint
        return self.json(*command)["new_contract"]


def show_offers(offers):
    for offer in offers:
        print(f"  {offer['num_gpus']}x {offer['gpu_name']:<18} {offer['gpu_total_ram'] / 1024:>4.0f} GB"
              f"  ${offer['dph_total']:.3f}/h  {offer['inet_down']:>5.0f} Mbit/s  {offer.get('geolocation') or '?'}")


# --- Cloudflare ------------------------------------------------------------------------


class Cloudflare:
    def __init__(self, config):
        self.token = config.need("CLOUDFLARE_API_TOKEN")
        self.hostname = config.hostname
        self.name = config.label
        self.zone = self.find_zone()
        self.tunnels = f"/accounts/{self.zone['account']['id']}/cfd_tunnel"
        self.records = f"/zones/{self.zone['id']}/dns_records"

    def call(self, method, path, body=None, **query):
        url = f"{CLOUDFLARE_API}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        request = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {self.token}", "User-Agent": USER_AGENT,
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)["result"]
        except urllib.error.HTTPError as error:
            text = error.read().decode(errors="replace")
            try:
                text = "; ".join(f"{e['message']} ({e['code']})" for e in json.loads(text)["errors"]) or text
            except (ValueError, KeyError, TypeError):
                pass
            raise RuntimeError(f"Cloudflare {method} {path}: HTTP {error.code}: {text}")
        except urllib.error.URLError as error:
            raise RuntimeError(f"Cloudflare {method} {path}: {error.reason}")

    def find_zone(self):
        labels = self.hostname.split(".")
        for start in range(len(labels) - 1):
            zones = self.call("GET", "/zones", name=".".join(labels[start:]))
            if zones:
                if start > 1:
                    print(f"warning: {self.hostname} is more than one level below {zones[0]['name']}; HTTPS will fail"
                          " unless you have an Advanced Certificate for it")
                return zones[0]
        die(f"no Cloudflare zone for {self.hostname} is visible to CLOUDFLARE_API_TOKEN"
            " (is the domain in this account, and does the token have Zone/Zone/Read on it?)")

    def find_tunnel(self):
        found = self.call("GET", self.tunnels, name=self.name, is_deleted="false")
        return next((tunnel["id"] for tunnel in found if tunnel["name"] == self.name), None)

    def ensure_tunnel(self):
        """Create or update tunnel, routing and DNS record. Returns the token cloudflared needs."""
        records = self.call("GET", self.records, name=self.hostname)
        tunnel = self.find_tunnel()
        target = f"{tunnel}.cfargotunnel.com"
        foreign = [r for r in records if r["type"] in ("A", "AAAA", "CNAME") and r["content"] != target]
        if foreign:
            die(f"{self.hostname} already has a DNS record ({foreign[0]['type']} {foreign[0]['content']}) that was not"
                " created for this deployment. Remove it in the Cloudflare dashboard or choose another HOSTNAME.")
        if not tunnel:
            tunnel = self.call("POST", self.tunnels, {"name": self.name, "config_src": "cloudflare"})["id"]
            target = f"{tunnel}.cfargotunnel.com"
        self.call("PUT", f"{self.tunnels}/{tunnel}/configurations", {"config": {"ingress": [
            {"hostname": self.hostname, "service": PROXY_URL}, {"service": "http_status:404"}]}})
        if not any(r["content"] == target for r in records):
            self.call("POST", self.records, {"type": "CNAME", "name": self.hostname, "content": target, "proxied": True,
                                             "comment": "Created by vastai-bootstrap"})
        return self.call("GET", f"{self.tunnels}/{tunnel}/token")

    def purge(self):
        tunnel = self.find_tunnel()
        if not tunnel:
            print("No Cloudflare tunnel to delete.")
            return
        for record in self.call("GET", self.records, name=self.hostname):
            if record["content"] == f"{tunnel}.cfargotunnel.com":
                self.call("DELETE", f"{self.records}/{record['id']}")
        for attempt in range(12):  # refused until the destroyed machine's connections are gone
            try:
                self.call("DELETE", f"{self.tunnels}/{tunnel}")
                break
            except RuntimeError as error:
                if attempt == 11:
                    raise
                print(f"  waiting for the tunnel to disconnect ({error})")
                time.sleep(10)
        print("Deleted the Cloudflare tunnel and DNS record.")


# --- API checks ------------------------------------------------------------------------


def request_api(config, path, token=None, body=None, timeout=15):
    """Returns (status, text); status 0 means the hostname could not be reached."""
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"https://{config.hostname}{path}", headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")
    except OSError as error:
        return 0, str(error)


def wait_until_ready(vast, config, instance_id):
    """Block until the API answers. Exits with an explanation when that is not going to happen."""
    still_billed = (f"Instance {instance_id} still exists and is being billed."
                    " Look at ./deploy.py logs, or remove it with ./deploy.py down")
    deadline = time.time() + config.number("WAIT_MINUTES") * 60
    previous = None
    while time.time() < deadline:
        try:
            instance = vast.instance(instance_id)
        except VastError as error:  # a hiccup in the vast.ai API is not a failed deployment
            instance = {"actual_status": "unknown", "status_msg": str(error)}
        if instance is None:
            die(f"instance {instance_id} no longer exists")
        status = instance.get("actual_status") or "provisioning"
        if status in ("exited", "offline"):
            print(vast.text("logs", str(instance_id), "--tail", "30"))
            die(f"the machine is {status}. {still_billed}")
        health, _ = request_api(config, "/health")
        if status == "running":
            if health == 200:
                return
            message = "loading the model" if health == 503 else f"starting (HTTP {health or 'unreachable'})"
        else:
            message = " ".join((instance.get("status_msg") or "").split())[:100]
        if (status, message) != previous:
            print(f"  {time.strftime('%H:%M:%S')} {status}: {message}")
            previous = (status, message)
        time.sleep(15)
    print(vast.text("logs", str(instance_id), "--tail", "30"))
    die(f"the API was not ready after {config.get('WAIT_MINUTES')} minutes. {still_billed}")


# --- commands --------------------------------------------------------------------------


def cmd_offers(config, args):
    offers = Vast(config).offers(config)
    show_offers(offers)
    if not offers:
        print("No machine matches. Raise MAX_PRICE or relax the other limits in .env.")


def cmd_up(config, args):
    vast = Vast(config)
    model, image = config.need("VLLM_MODEL"), config.image
    config.number("WAIT_MINUTES")
    existing = vast.instances(config.label)
    if existing:
        die(f"instance {existing[0]['id']} already serves {config.hostname}. Remove it first: ./deploy.py down")
    offers = vast.offers(config)
    if not offers:
        die("no machine matches. Raise MAX_PRICE or relax the other limits in .env")
    print("Cheapest matching machines, tried in this order:")
    show_offers(offers[:5])
    confirm(f"Rent one to serve {model} at https://{config.hostname}?", args.yes)

    env = {
        "VLLM_MODEL": model,
        "VLLM_ARGS_B64": base64.b64encode(config.get("VLLM_ARGS").encode()).decode(),
        "HF_TOKEN": config.get("HF_TOKEN"),
        "API_TOKENS": config.api_tokens(),
        "CLOUDFLARE_TUNNEL_TOKEN": Cloudflare(config).ensure_tunnel(),
    }
    print(f"Tunnel and DNS record for {config.hostname} are in place.")

    instance_id = None
    for offer in offers[:5]:
        try:
            instance_id = vast.create(offer, config, env)
        except VastError as error:
            print(f"  offer {offer['id']} failed: {error}")
            # The request may have gone through even though the response got lost.
            created = vast.instances(config.label)
            instance_id = created[0]["id"] if created else None
        if instance_id:
            break
    if not instance_id:
        die("none of the machines could be rented, nothing is running. Run `up` again for fresh offers.")
    print(f"Rented instance {instance_id} (${offer['dph_total']:.3f}/h). Starting {image}, this takes a while:")
    wait_until_ready(vast, config, instance_id)

    if request_api(config, "/v1/models")[0] == 200:
        die("the API answers requests WITHOUT a token. Shut it down: ./deploy.py down")
    status, text = request_api(config, "/v1/models", token=config.api_tokens().split(",")[0])
    if status != 200:
        die(f"the API rejects its own token: HTTP {status}: {text[:300]}")
    print(f"""
Ready. Billing runs until you call: ./deploy.py down

  Base URL   https://{config.hostname}/v1
  Model      {json.loads(text)['data'][0]['id']}
  API token  see API_TOKENS in {config.path}""")


def cmd_status(config, args):
    instances = Vast(config).instances(config.label)
    if not instances:
        print("No machine is running.")
        return
    for instance in instances:
        print(f"Instance {instance['id']}: {instance.get('actual_status') or 'provisioning'},"
              f" {instance['num_gpus']}x {instance['gpu_name']}, ${instance['dph_total']:.3f}/h")
    health, _ = request_api(config, "/health")
    print(f"https://{config.hostname}: " + {200: "ready", 503: "loading the model"}.get(health, f"not reachable (HTTP {health or '-'})"))


def cmd_logs(config, args):
    vast = Vast(config)
    for instance in vast.instances(config.label) or die("no machine is running"):
        print(vast.text("logs", str(instance["id"]), "--tail", str(args.tail)))


def cmd_test(config, args):
    token = config.api_tokens().split(",")[0]
    status, text = request_api(config, "/v1/models", token=token)
    if status != 200:
        die(f"HTTP {status}: {text[:300]}")
    body = {"model": json.loads(text)["data"][0]["id"], "messages": [{"role": "user", "content": args.prompt}], "max_tokens": 512}
    status, text = request_api(config, "/v1/chat/completions", token=token, body=body, timeout=130)
    if status != 200:
        die(f"HTTP {status}: {text[:300]}")
    message = json.loads(text)["choices"][0]["message"]
    print(message.get("content") or message.get("reasoning") or text)


def cmd_down(config, args):
    vast = Vast(config)
    instances = vast.instances(config.label)
    if instances:
        names = ", ".join(f"{i['id']} ({i['num_gpus']}x {i['gpu_name']})" for i in instances)
        confirm(f"Destroy instance {names} and all data on it?", args.yes)
        for instance in instances:
            vast.json("destroy", "instance", str(instance["id"]), "--yes", "--raw")
        for _ in range(12):
            if not vast.instances(config.label):
                break
            time.sleep(5)
        else:
            die("the machine is still listed after a minute, check https://cloud.vast.ai/instances/")
        print("Destroyed. Nothing is being billed for this deployment any more.")
    else:
        print("No machine is running.")
    if args.purge:
        Cloudflare(config).purge()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env", help="default: .env next to this script")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, function, help):
        command = commands.add_parser(name, help=help)
        command.set_defaults(function=function)
        return command

    add("offers", cmd_offers, "list matching machines, changes nothing")
    add("up", cmd_up, "set up tunnel and DNS, rent a machine, wait for the API").add_argument("-y", "--yes", action="store_true")
    add("status", cmd_status, "show machine and API state")
    add("logs", cmd_logs, "show the container's log").add_argument("--tail", type=int, default=200)
    add("test", cmd_test, "send a chat request").add_argument("prompt", nargs="?", default="Say hello in one short sentence.")
    down = add("down", cmd_down, "destroy the machine, which stops billing")
    down.add_argument("-y", "--yes", action="store_true")
    down.add_argument("--purge", action="store_true", help="also delete the Cloudflare tunnel and DNS record")
    args = parser.parse_args()
    try:
        args.function(Config(args.env_file), args)
    except VastError as error:
        die(f"vast.ai: {error}")
    except RuntimeError as error:
        die(error)
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. A machine that was already rented keeps running, see ./deploy.py status")


if __name__ == "__main__":
    main()
