#!/usr/bin/env bash
# deploy.py filters machines by the CUDA version the vLLM image needs. Fail when they diverge.
set -euo pipefail
cd "$(dirname "$0")/.."
image="$(awk '/^FROM vllm\//{print $2}' Dockerfile)"
needed="$(docker buildx imagetools inspect "$image" --format '{{json .Image}}' | grep -oE 'NVIDIA_REQUIRE_CUDA=cuda[>=\\u0-9a-f]*[0-9]+\.[0-9]+' | head -1 | grep -oE '[0-9]+\.[0-9]+$')"
configured="$(sed -nE 's/^CUDA_VERSION = "([^"]+)".*/\1/p' deploy.py)"
echo "$image needs CUDA $needed, deploy.py asks for $configured"
[[ "$needed" == "$configured" ]]
