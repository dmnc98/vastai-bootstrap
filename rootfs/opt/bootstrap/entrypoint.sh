#!/usr/bin/env bash
# Runs vLLM, the authenticating proxy (Caddy) and the Cloudflare tunnel, and restarts
# whichever of them exits. Also works as a vast.ai on-start script (SSH/Jupyter mode).
set -euo pipefail

log() { echo "[bootstrap] $*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# --- configuration -----------------------------------------------------------------

[[ -n "${VLLM_MODEL:-}" ]] || die "VLLM_MODEL is not set (e.g. Qwen/Qwen3-8B)"
[[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]] || die "CLOUDFLARE_TUNNEL_TOKEN is not set"
[[ -n "${API_TOKENS:-}" ]] || die "API_TOKENS is not set, refusing to serve without authentication"

# The restricted character set means tokens need no escaping inside the proxy's regex.
[[ "$API_TOKENS" =~ ^[A-Za-z0-9_-]{24,}(,[A-Za-z0-9_-]{24,})*$ ]] ||
    die "API_TOKENS must be a comma-separated list of tokens, each 24+ characters of A-Z a-z 0-9 _ -"
api_token_regex="${API_TOKENS//,/|}"

# deploy.py sends the arguments base64-encoded, as the vastai CLI mangles nested quotes.
if [[ -n "${VLLM_ARGS_B64:-}" ]]; then
    VLLM_ARGS="$(base64 -d <<<"$VLLM_ARGS_B64")" || die "VLLM_ARGS_B64 is not valid base64"
fi

: "${VLLM_ARGS:=}"
# Split like a shell would (quotes respected) but without evaluating anything.
extra_args=()
if [[ -n "${VLLM_ARGS//[[:space:]]/}" ]]; then
    split="$(xargs printf '%s\n' <<<"$VLLM_ARGS")" || die "VLLM_ARGS has unbalanced quotes"
    mapfile -t extra_args <<<"$split"
fi

# Use every GPU unless told otherwise.
if [[ ! " $VLLM_ARGS" =~ \ (--(tensor|data|pipeline)-parallel-size|-tp|-dp|-pp)([ =]|$) ]]; then
    gpus="${GPU_COUNT:-$(nvidia-smi -L 2>/dev/null | grep -c '^GPU' || true)}"
    if [[ "$gpus" =~ ^[0-9]+$ ]] && ((gpus > 1)); then
        extra_args+=(--tensor-parallel-size "$gpus")
    fi
fi

model="$VLLM_MODEL"
tunnel_token="$CLOUDFLARE_TUNNEL_TOKEN"
# Each process only gets the secrets it needs.
unset API_TOKENS CLOUDFLARE_TUNNEL_TOKEN CONTAINER_API_KEY VLLM_MODEL VLLM_ARGS VLLM_ARGS_B64

mkdir -p "${HF_HOME:=/workspace/huggingface}"
export HF_HOME

# --- processes ---------------------------------------------------------------------

run_vllm() {
    exec vllm serve "$model" "${extra_args[@]}" --host 127.0.0.1 --port 8001
}
run_proxy() {
    API_TOKEN_REGEX="$api_token_regex" \
        exec caddy run --config /opt/bootstrap/Caddyfile --adapter caddyfile
}
run_tunnel() {
    TUNNEL_TOKEN="$tunnel_token" \
        exec cloudflared tunnel --no-autoupdate --metrics 127.0.0.1:20241 run
}

# supervise NAME FUNCTION: run FUNCTION forever, backing off while it keeps failing.
supervise() {
    local name="$1" delay=2 started child="" rc
    trap 'kill "$child" 2>/dev/null; wait; exit 0' TERM
    while true; do
        started=$SECONDS
        "$2" > >(sed -u "s/^/[$name] /") 2>&1 &
        child=$!
        rc=0
        wait "$child" || rc=$?
        ((SECONDS - started < 60)) || delay=2
        log "$name exited with status $rc, restarting in ${delay}s"
        sleep "$delay" &
        wait $! # unlike a plain sleep, this lets the TERM trap run immediately
        delay=$((delay < 30 ? delay * 2 : 60))
    done
}

log "Serving $model (extra arguments: ${extra_args[*]:-none})"
pids=()
supervise tunnel run_tunnel & pids+=($!)
supervise proxy run_proxy & pids+=($!)
supervise vllm run_vllm & pids+=($!)

trap 'log "Shutting down"; kill "${pids[@]}" 2>/dev/null; wait; exit 0' TERM INT
wait
