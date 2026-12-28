#!/usr/bin/env bash
# Builds the real Dockerfile on a small base image, with vLLM replaced by a stub, and
# tests the container end to end up to (not including) the Cloudflare connection.
set -euo pipefail
cd "$(dirname "$0")/.."

image=vastai-bootstrap-test
name="$image-$$"
base="$(awk '/^FROM vllm\//{print $2}' Dockerfile)"
docker build -q -t "$image" --build-context "$base=docker-image://python:3.12-slim" . >/dev/null
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

run() { docker run --name "$name" -v "$PWD/tests:/tests:ro" -v "$PWD/tests/fake_vllm.py:/usr/local/bin/vllm:ro" "$@"; }

a="$(printf 'a%.0s' {1..24})"
b="$(printf 'b-_%.0s' {1..10})"
good=(-e VLLM_MODEL=org/model -e "API_TOKENS=$a,$b" -e CLOUDFLARE_TUNNEL_TOKEN=not-a-real-token)

echo "# refuses to start when misconfigured"
for bad in VLLM_MODEL= API_TOKENS= CLOUDFLARE_TUNNEL_TOKEN= API_TOKENS=short "API_TOKENS=$a,.*" "VLLM_ARGS=--x 'y"; do
    if out="$(run --rm "${good[@]}" -e "$bad" "$image" 2>&1)"; then echo "not ok - started with $bad"; exit 1; fi
    grep -q '\[bootstrap\] ERROR' <<<"$out" || { echo "not ok - $bad: $out"; exit 1; }
    echo "ok - $bad"
done

echo "# serves requests"
args_b64="$(printf %s "--max-model-len 8192 --hf-overrides '{\"a\": \"b c\"}'" | base64 | tr -d '\n')"
run -d "${good[@]}" -e "VLLM_ARGS_B64=$args_b64" -e GPU_COUNT=2 -e HF_TOKEN=hf_x -e CONTAINER_API_KEY=x "$image" >/dev/null
docker exec "$name" python3 /tests/check_api.py || { docker logs "$name"; exit 1; }

echo "# minimal configuration"
docker rm -f "$name" >/dev/null
run -d "${good[@]}" "$image" >/dev/null
for _ in {1..40}; do
    if docker exec "$name" python3 -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8000/health")' 2>/dev/null; then ready=1; break; fi
    sleep 0.5
done
[[ -n "${ready:-}" ]] || { echo "not ok - does not start without VLLM_ARGS"; docker logs "$name"; exit 1; }
echo "ok - starts without VLLM_ARGS"

logs="$(docker logs "$name" 2>&1)"
grep -q '\[tunnel\] .*token is not valid' <<<"$logs" || { echo "not ok - cloudflared did not read the token"; echo "$logs"; exit 1; }
echo "ok - cloudflared is started with the token, and its failure does not take down the API"
if grep -qE "$a|$b|not-a-real-token" <<<"$logs"; then echo "not ok - secrets in logs"; exit 1; fi
echo "ok - no secrets in the logs"

started=$SECONDS
docker stop -t 20 "$name" >/dev/null
if [[ "$(docker inspect -f '{{.State.ExitCode}}' "$name")" != 0 ]] || ((SECONDS - started >= 15)); then echo "not ok - unclean shutdown"; exit 1; fi
echo "ok - clean shutdown"
