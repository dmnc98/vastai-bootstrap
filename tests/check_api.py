"""Runs inside the test container and checks the proxy, supervision and argument handling."""
import json
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
TOKEN_A, TOKEN_B = "a" * 24, "b-_" * 10


def get(path, **headers):
    request = urllib.request.Request(BASE + path, headers={k.replace("_", "-"): v for k, v in headers.items()})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def wait_for(path, status, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if get(path)[0] == status:
                return
        except urllib.error.URLError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"{path} did not return {status} within {seconds}s")


def expect(name, actual, wanted):
    assert actual == wanted, f"{name}: expected {wanted!r}, got {actual!r}"
    print(f"ok - {name}")


wait_for("/health", 503)
status, body = get("/v1/models", Authorization=f"Bearer {TOKEN_A}")
expect("503 while the model loads", (status, json.loads(body)["error"]["code"]), (503, 503))
expect("401 also while the model loads", get("/v1/models")[0], 401)
wait_for("/health", 200)
print("ok - /health is open and turns 200")

for path in ("/v1/models", "/metrics", "/tokenize", "/", "/health/", "/healthx", "/health/../v1/models"):
    expect(f"401 without token on {path}", get(path)[0], 401)
for path in ("//health", "/v1/models/../../health", "/v1/%2e%2e/health"):
    status, body = get(path)
    expect(f"{path} cannot reach anything but /health", status == 401 or json.loads(body)["path"] == "/health", True)
expect("401 body is JSON", json.loads(get("/v1/models")[1])["error"]["code"], 401)
bad = {
    "wrong token": f"Bearer {'c' * 24}",
    "token prefix": f"Bearer {TOKEN_A[:-1]}",
    "token with suffix": f"Bearer {TOKEN_A}x",
    "both tokens joined": f"Bearer {TOKEN_A}|{TOKEN_B}",
    "missing scheme": TOKEN_A,
    "wrong scheme": f"Basic {TOKEN_A}",
    "empty bearer": "Bearer ",
}
for name, value in bad.items():
    expect(f"401 with {name}", get("/v1/models", Authorization=value)[0], 401)
expect("401 with wrong x-api-key", get("/v1/models", X_Api_Key=f"{TOKEN_A}x")[0], 401)

expect("200 with first token", get("/v1/models", Authorization=f"Bearer {TOKEN_A}")[0], 200)
expect("200 with second token", get("/v1/models", Authorization=f"Bearer {TOKEN_B}")[0], 200)
expect("200 with lowercase scheme", get("/v1/models", Authorization=f"bearer {TOKEN_A}")[0], 200)
expect("200 with x-api-key", get("/v1/models", X_Api_Key=TOKEN_A)[0], 200)

seen = json.loads(get("/v1/models", Authorization=f"Bearer {TOKEN_A}")[1])
expect("vLLM arguments", seen["argv"], [
    "serve", "org/model", "--max-model-len", "8192", "--hf-overrides", '{"a": "b c"}',
    "--tensor-parallel-size", "2", "--host", "127.0.0.1", "--port", "8001"])
leaked = {"API_TOKENS", "API_TOKEN_REGEX", "CLOUDFLARE_TUNNEL_TOKEN", "TUNNEL_TOKEN", "CONTAINER_API_KEY"} & set(seen["env"])
expect("no secrets in vLLM's environment", leaked, set())
expect("HF_TOKEN reaches vLLM", "HF_TOKEN" in seen["env"], True)
expect("startup limit reaches vLLM", "VLLM_ENGINE_READY_TIMEOUT_S" in seen["env"], True)
expect("API token is not forwarded", "Authorization" in seen["headers"], False)

request = urllib.request.Request(BASE + "/v1/stream", headers={"Authorization": f"Bearer {TOKEN_A}"})
with urllib.request.urlopen(request, timeout=10) as response:
    first = response.readline()
    started = time.time()
    response.read()
expect("streaming is not buffered", (first, time.time() - started > 1), (b"data: 0\n", True))

get("/v1/crash", Authorization=f"Bearer {TOKEN_A}")
wait_for("/health", 503)
wait_for("/health", 200)
print("ok - vLLM is restarted after a crash")
