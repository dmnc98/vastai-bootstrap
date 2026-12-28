# syntax=docker/dockerfile:1
#
# The final stage only uses COPY --link, on purpose: BuildKit then never unpacks the ~10 GB
# vLLM base image when pushing, which keeps the build within the disk space of a standard
# GitHub runner. RUN and COPY --chmod both break that. File modes come from git.

FROM cloudflare/cloudflared:2026.12.2 AS cloudflared
FROM caddy:2.11.9 AS caddy

FROM vllm/vllm-openai:v0.36.0
COPY --link --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared
COPY --link --from=caddy --chown=0:0 /usr/bin/caddy /usr/local/bin/caddy
COPY --link --chown=0:0 rootfs/opt/bootstrap/ /opt/bootstrap/

# Model weights are cached here. Mount a vast.ai volume at /workspace to keep them.
ENV HF_HOME=/workspace/huggingface

# The first start on a machine may compile GPU kernels for longer than vLLM's default limit
# of 600 seconds, which would make it give up and start over.
ENV VLLM_ENGINE_READY_TIMEOUT_S=3600

# No EXPOSE: vast.ai would map it to a public port. All traffic comes in through the tunnel.
ENTRYPOINT ["/opt/bootstrap/entrypoint.sh"]
