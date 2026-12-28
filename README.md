# vastai-bootstrap

Serve an LLM of your choice from a rented [vast.ai](https://vast.ai) GPU, at a fixed HTTPS address on your own domain, protected by an API token:

```console
$ ./deploy.py up
...
Ready. Billing runs until you call: ./deploy.py down

  Base URL   https://llm.example.com/v1
  Model      Qwen/Qwen3-8B
  API token  see API_TOKENS in .env
```

The address and the token stay the same when you destroy the machine and rent another one later.

## How it works

```
client ──HTTPS──> Cloudflare ──tunnel──> cloudflared ──> Caddy ──> vLLM
                                         └───── container on vast.ai ─────┘
```

- **The image** runs [vLLM](https://docs.vllm.ai) (OpenAI-compatible API), [Caddy](https://caddyserver.com) to check the API token, and `cloudflared` for the tunnel. A process that crashes is restarted. No port is opened on the machine.
- **`deploy.py`** runs on your computer. It creates the Cloudflare tunnel and DNS record, picks the cheapest machine that meets your requirements, starts the image with your settings and secrets, and waits until the API answers.
- **GitHub Actions** tests the project and publishes the image to `ghcr.io`.

**Why vLLM and not Ollama?** vLLM handles parallel requests far better: [Red Hat measured](https://developers.redhat.com/articles/2025/08/08/ollama-vs-vllm-deep-dive-performance-benchmarking) a peak of 793 tokens/s against 41 for Ollama on the same GPU. For a single user the two are close. vast.ai also maintains its own vLLM image and serverless integration.

**Why a separate token check?** vLLM's `--api-key` option [leaves many endpoints unprotected](https://docs.vllm.ai/en/latest/usage/security.html). Here every path needs the token, except `/health`.

## Setup

You do these steps once.

### 1. Cloudflare

1. Create a [Cloudflare account](https://dash.cloudflare.com/sign-up) and [add your domain](https://developers.cloudflare.com/fundamentals/manage-domains/add-site/). The free plan is enough. Wait until the domain is shown as *Active*.
2. Open [My Profile → API Tokens](https://dash.cloudflare.com/profile/api-tokens) → **Create Token** → **Create Custom Token**, and add these permissions:

   | Type | Item | Permission |
   | --- | --- | --- |
   | Account | Cloudflare Tunnel | Edit |
   | Zone | DNS | Edit |
   | Zone | Zone | Read |

   Under *Zone Resources*, restrict it to your domain. Copy the token, it is shown only once.

### 2. vast.ai

1. Create an [account](https://cloud.vast.ai) and add credit under *Billing*.
2. Create an API key under [*Keys*](https://cloud.vast.ai/manage-keys/).
3. Install the CLI, which also asks for the key and stores it:

   ```bash
   curl -fsSL https://vast.ai/install.sh | bash
   ```

### 3. GitHub: build the image

1. Create a repository from this directory and push it. With the [GitHub CLI](https://cli.github.com):

   ```bash
   git init -b main && git add . && git commit -m "Initial commit"
   gh repo create vastai-bootstrap --public --source . --push
   ```

2. Wait for the *build* workflow to finish: `gh run watch`.
3. Make the image public, so that vast.ai can download it. GitHub has no API for this: open your profile → *Packages* → *vastai-bootstrap* → *Package settings* → *Change visibility* → *Public*. The image contains no secrets.

   To keep it private instead, create a [classic token](https://github.com/settings/tokens) with `read:packages` and set `REGISTRY_USER` and `REGISTRY_TOKEN` in step 4.

### 4. Settings

```bash
cp .env.example .env && chmod 600 .env
```

Set at least `HOSTNAME`, `VLLM_MODEL` and `CLOUDFLARE_API_TOKEN` in `.env`. The file explains every setting. It is ignored by git.

Gated models such as Llama also need `HF_TOKEN`: accept the licence on the model's Hugging Face page, then create a [read token](https://huggingface.co/settings/tokens).

**Choosing `MIN_VRAM_GB`:** the weights take about 2 GB per billion parameters (1 GB for FP8, 0.5 GB for 4-bit models such as AWQ). Add at least 25% for the context. An 8B model fits in 24 GB. `DISK_GB` must be larger than the weights.

## Usage

```bash
./deploy.py offers         # list matching machines and prices, changes nothing
./deploy.py up             # rent the cheapest one after asking you, and wait for the API
./deploy.py test "Hi!"     # send a chat request
./deploy.py status         # machine, price per hour, API state
./deploy.py logs           # container log
./deploy.py down           # destroy the machine; this is what stops the billing
```

`up` takes a while, as the machine downloads the image (about 10 GB) and the model. If it fails or you interrupt it after a machine was rented, **the machine keeps running and costs money** until you call `down`.

- `up --yes` and `down --yes` skip the questions, for use in scripts.
- `down --purge` also deletes the tunnel and the DNS record.
- For a second deployment, use another file with another `HOSTNAME`: `./deploy.py --env-file .env.coder up`.

### Calling the API

```bash
curl https://llm.example.com/v1/chat/completions \
  -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "Qwen/Qwen3-8B", "messages": [{"role": "user", "content": "Hello"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="https://llm.example.com/v1", api_key="<API token>")
```

The token is also accepted in an `x-api-key` header, as used by Anthropic-style clients.

> [!IMPORTANT]
> Use streaming (`"stream": true`) for long answers. Cloudflare aborts a request with error 524 if no response arrives [within 125 seconds](https://developers.cloudflare.com/fundamentals/reference/connection-limits/), and without streaming nothing is sent until the answer is complete.

### Changing things

Settings are fixed when a machine is created. To change the model, arguments or tokens, edit `.env` and run `down`, then `up`.

To give each client its own token, list several in `API_TOKENS`, separated by commas. Generate one with `openssl rand -hex 32`.

## Security

- The owner of a vast.ai machine could technically read what is in the container: your prompts, the API tokens, the tunnel token and `HF_TOKEN`. Use a read-only Hugging Face token. For sensitive data, set `VAST_EXTRA_QUERY=datacenter=True` to rent only from data centers.
- Your Cloudflare API token and vast.ai key stay on your computer. The container only gets a token for this one tunnel.
- If a token may have leaked, change `API_TOKENS` and redeploy. For the tunnel token, use `down --purge` before the next `up`.

## Without deploy.py

The image also works from the vast.ai web console.

1. In the Cloudflare dashboard, create a tunnel of type *Cloudflared* and copy its token (the long string starting with `eyJ` in the install command). Add a public hostname to it with the service `http://localhost:8000`.
2. On vast.ai, create a [template](https://cloud.vast.ai/templates/) with your image, launch mode **docker ENTRYPOINT**, no ports, and these environment variables. Keep the template private.

   | Variable | |
   | --- | --- |
   | `VLLM_MODEL` | Required. Hugging Face model id. |
   | `API_TOKENS` | Required. Comma-separated, each at least 24 characters of `A-Z a-z 0-9 _ -`. |
   | `CLOUDFLARE_TUNNEL_TOKEN` | Required. |
   | `VLLM_ARGS` | Extra [`vllm serve` arguments](https://docs.vllm.ai/en/latest/cli/serve.html). |
   | `HF_TOKEN` | For gated or private models. |
   | `HF_HOME` | Where models are stored. Default `/workspace/huggingface`. |

3. Rent a machine whose *Max CUDA* is at least 13.2.

In the SSH and Jupyter launch modes, vast.ai replaces the image's entrypoint. Put `/opt/bootstrap/entrypoint.sh` in the *On-start script* field there.

All GPUs of the machine are used automatically, unless `VLLM_ARGS` contains a `--*-parallel-size` option.

## Troubleshooting

Start with `./deploy.py logs`. Lines are marked `[vllm]`, `[proxy]`, `[tunnel]` or `[bootstrap]`.

| Symptom | Cause |
| --- | --- |
| Stays at *loading* for more than 20 minutes | Slow machine, or the image is still private (step 3.3). Try `down` and `up`. |
| `503 Model is still loading or restarting` | Normal at first. If it stays, `[vllm]` lines show why. |
| `CUDA out of memory`, or not enough memory for the KV cache | Lower `--max-model-len` in `VLLM_ARGS`, or raise `MIN_VRAM_GB`. |
| `401` | Missing or wrong API token. |
| `403` with *error 1010* | Cloudflare blocks the client's user agent. Turn off *Browser Integrity Check* for this hostname. |
| `524` | No response within 125 seconds. Use streaming. |
| `530` with *error 1033* | The tunnel is not connected: no machine is running, or it is still starting. |
| TLS error | `HOSTNAME` is more than one level below your domain. |

## Development

```bash
python3 tests/test_deploy.py   # deploy.py against fake vast.ai and Cloudflare APIs
tests/smoke.sh                 # the container with a stub instead of vLLM, needs Docker
```

Every push to `main` publishes `latest` and `sha-<commit>`; a git tag `v1.2.3` publishes `1.2.3`. Machines may have an old `latest` cached, so set `IMAGE` to a fixed tag if you need a certain version.

Dependabot proposes updates of vLLM, Caddy, cloudflared and the actions. If a new vLLM image needs a newer CUDA version, the tests fail until `CUDA_VERSION` in `deploy.py` is raised.
