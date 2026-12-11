# atun server

atun's coding agent as a private service on the GPU server: **Ollama** (the model, private network) + the **atun API** (login required), exposed only through the host **nginx** at `https://atun.example.com`.

## Where things live (and what is NOT in this repository)

| What | Where |
|---|---|
| The templates: `docker-compose.yml`, `Dockerfile`, `nginx.example.conf`, `scripts/` | this `server/` folder (nothing specific to any deployment) |
| **Your settings**: host name, model, limits, secrets for MCP servers | **`~/.atun/server/.env`** (owner-only) |
| **Your MCP servers** (tools the server's agent may use) | **`~/.atun/server/mcp.json`** |
| Users (tokens, stored as hashes), saved sessions, the model, the workspace | Docker volumes / host folders on the server, never in the repository |

`atun server ...` creates `~/.atun/server/` the first time and passes it to Docker Compose for you. If an older checkout kept a `server/.env` or `server/config/mcp.json`,
they are **copied** there once and left in place. `ATUN_SERVER_HOME=/other/folder` moves the whole thing. Never commit `~/.atun/server/`.

## Start

```bash
atun server config set ATUN_ALLOWED_HOSTS atun.your-domain.com       # YOUR public host name (default: localhost only)
atun server check                                                    # Docker, NVIDIA runtime, disk, port: what is missing and how to fix it
atun server up -d                                                    # builds, downloads the model (first time only), starts everything in the background
atun server token create me --scope model --scope read               # your user: copy the token, it is shown once
```

The same without the `atun` command, from a checkout of the repository (`cd server`):

```bash
mkdir -p ~/.atun/server && cp .env.example ~/.atun/server/.env && echo '{"mcpServers": {}}' > ~/.atun/server/mcp.json   # then edit .env: at least ATUN_ALLOWED_HOSTS
export ATUN_SERVER_HOME=~/.atun/server
docker compose --env-file ~/.atun/server/.env up -d --build
docker compose exec atun atun token create me
```

That's all. Check it is alive and protected (nginx must be set up, see below):

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://atun.example.com/mcp     # 401 = up and asking for a login
```

- The first `up` downloads the model (about 23 GB) into **`/atun/models`** and keeps it there: rebuilds, `down -v` and code updates never download it again. Watch it with `docker compose logs -f model-init`. If SSH drops, run `docker compose up -d` again.
- Until the first user exists the API rejects every request. Users can be added while it runs.
- Needs on the host: Docker with the NVIDIA runtime, ~25 GB free in `/atun`, and the nginx block (below).

## Use it from your PC ("Atun model")

The model runs on the server; atun on your PC keeps working on your own files, shell and browser, and only sends its conversation to the server's model.

1. **On the server, create your login:**
   `docker compose exec atun atun token create alice` (scopes `model` + `read` by default). Copy the token, it is shown once.
2. **On your PC, start `atun`** and in *"Where should the model run?"* choose **Atun model**. Enter the server address (`https://atun.example.com`) and paste the token (it is hidden). atun checks both against the running server and saves them only if the server accepts them. Or in one command: `atun setup-provider atun-model --url https://atun.example.com` (it asks for the token hidden; `ATUN_REMOTE_TOKEN` also works).
3. **From then on** the menu shows **Atun model (qwen3.8)** as your default. `atun setup-provider atun-model --logout` forgets the login on this PC.

If the login fails (certificate wrong, server down, token expired or revoked) atun says why and asks again at once: a new token when the old one was refused, or retry / another address otherwise. The address you typed is remembered as the default even then. If the token expires in the middle of a session, the next failed request offers the login again and `continue` picks the work up.

What atun checks when you log in (and what it tells you if it fails):

| Problem | Message |
|---|---|
| address typed with `http://` | refused: the token would travel unencrypted |
| wrong, expired or revoked token | "did not accept this token ... create a new one with `atun server token create`" |
| token without the `model` scope | "no 'model' scope: ... `atun server token create NAME --scope model`" |
| not an atun server at that address | "not an atun server (nothing at /ollama)" |
| certificate does not match the address | "the server's certificate is not valid for this address" |
| too many wrong tokens | "locked this address out ... wait up to 15 minutes" |
| model still downloading | "the model is not answering yet: `atun server logs -f model-init`" |

Where the login is kept on your PC: the token in `~/.config/atun/keys.env` (owner-only, never printed or logged), the address and model name in `~/.config/atun/state.json`. Every request carries `Authorization: Bearer <token>` over HTTPS to `/ollama/...`.

The server only lets a `model` token chat with **its configured model** (`ATUN_MODEL`): it cannot pull, delete or create models, cannot use other models on the box, and the context size, reply length and keep-alive are capped by the server.

To also let your atun use the server's *agent tools* (`list_projects`, `project_agent`, sessions) add it as a tool server in `~/.config/atun/mcp.json` (a token with the `read` scope):
`{"mcpServers": {"atunbox": {"url": "https://atun.example.com/mcp", "headers": {"Authorization": "Bearer ${ATUN_REMOTE_TOKEN}"}}}}`. Pass the returned `session` back to `project_agent` to continue or resume a conversation (`task="continue"`).

## Manage it

| I want to | Command (in the `server/` folder, with `ATUN_SERVER_HOME` set as above; or use the `atun server ...` equivalent) |
|---|---|
| see status | `docker compose ps` |
| follow logs (one JSON line per call, login failure, lockout) | `docker compose logs -f atun` |
| stop / start again | `docker compose down` / `docker compose up -d` (models, users, sessions are kept) |
| update after changing the code | `docker compose up -d --build` |
| add a user | `docker compose exec atun atun token create NAME` (default scopes `model` and `read`; add `--scope exec` to also edit files and run code, if `ATUN_REMOTE_EXEC=1`) |
| list / remove users | `docker compose exec atun atun token list` / `... token revoke NAME` |
| change the model | `atun server config set ATUN_HF_MODEL hf.co/<user>/<repo>:<QUANT>`, then `atun server up -d` |
| re-download the model | `FORCE=1 docker compose run --rm model-init` |
| check it uses the GPU | `docker compose exec ollama ollama ps` (should say `100% GPU`) |

With the `atun` command installed on the host, the same things are `atun server up -d`, `status`, `logs -f`, `down`, `token create|list|revoke`, and `atun serve --docker -d` (= `up -d`).

## Settings (`.env`, all optional)

Set a value with `atun server config set KEY VALUE` (it goes into `~/.atun/server/.env`), or edit that file; `atun server config` shows what is in effect. Defaults are already right for a first try; the one you must set for a real deployment is `ATUN_ALLOWED_HOSTS`.

| Variable | Default | Meaning |
|---|---|---|
| `ATUN_HF_MODEL` | `hf.co/huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF:Q6_K` | the weights, any Hugging Face GGUF (`hf.co/<user>/<repo>:<QUANT>`); official instead: `hf.co/unsloth/Qwen3.8-27B-GGUF:UD-Q6_K` |
| `ATUN_MODEL` | `atun-qwen3.8` | the name atun talks to; `model-init` derives it from the weights and adds the tool-call renderer/parser |
| `ATUN_MODELS_DIR` | `/atun/models` | host folder where the model is kept |
| `ATUN_NUM_CTX` | `32768` | context window; raise it if `ollama ps` still says `100% GPU` |
| `ATUN_PRELOAD` | `1` | the API loads the model into the GPU at startup and checks every minute that it is still loaded (after an Ollama restart it loads it again), so the first user never waits for it. `0` = load on the first request |
| `ATUN_MAX_PREDICT` | `0` | the longest reply one request may produce. `0` = up to the context window (nothing longer fits anyway), so a client that asks for "no limit" (`num_predict -1`) gets the window, never an endless generation. Set a number for a hard limit |
| `ATUN_ALLOWED_HOSTS` | `localhost,127.0.0.1` | host names the API accepts: **set it to your public name** (comma separated) |
| `ATUN_REMOTE_EXEC` | `0` | `1` lets `exec` tokens edit files and run code |
| `OLLAMA_KEEP_ALIVE` | `24h` | how long an idle model stays in VRAM; use `5m` if another service shares the GPU |
| `OLLAMA_BASE_URL` | the private `ollama` container | the model URL |
| MCP servers | `~/.atun/server/mcp.json` | tools the agent may use; secrets go in `~/.atun/server/.env` as `${NAME}` |

### How big a window fits

The window costs VRAM for the KV cache, and the model decides how much. Read it from the load log (`docker compose logs ollama | grep llama_kv_cache`): the line `llama_kv_cache: size = 1088.00 MiB ( 32768 cells, 16 layers ...)` says this model needs about 33 KiB per token with the `q8_0` cache, because only 16 of its 64 layers keep a cache. Measured on an RTX PRO 4500 Blackwell (31.4 GiB), with the 27B model at 32k: 23.0 GiB used, 9.4 GiB free. So 131072 (128k) costs about 3.2 GiB more and leaves about 6 GiB; 196608 leaves about 4 GiB; the model's own limit is 262144, which would leave only about 2 GiB (not recommended: images and long prompts need headroom). A bigger window slows a prompt that is not in the cache yet (about 1,500 tokens per second on that card), not the writing. Set `ATUN_NUM_CTX` here and run `atun setup-provider atun-model` on the client once so it learns the new window.

## nginx (once, on the host)

`nginx.example.conf` is an example config: replace `atun.example.com` with YOUR host name in it (and in `ATUN_ALLOWED_HOSTS`) (TLS 1.2/1.3, HSTS, redirect to HTTPS, rate limits, streaming). The certificate comes from certbot.

```bash
sudo cp nginx.example.conf /etc/nginx/sites-available/atun
sudo ln -sf /etc/nginx/sites-available/atun /etc/nginx/sites-enabled/atun
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d atun.example.com --force-renewal   # renewal works with nginx running
sudo certbot renew --cert-name atun.example.com --dry-run
```

## How a login works

There are no passwords. `token create` prints a random token once and stores only its SHA-256 hash (with name, scope, expiry: 90 days). The client sends it as `Authorization: Bearer ...` over HTTPS on every request; the server hashes it, compares in constant time, checks expiry, and loads the scope (`model`: use the server's model from another atun; `read`: ask about a project in plan mode; `exec`: also edit and run). Five refused tokens from one address lock it out (15 min, doubling up to 24 h); requests with no token at all (probes, health checks) are just refused and never count. Each call is logged with the token's *name*, never its value or your prompt. A saved session belongs to its token: no other token can list or resume it. `token revoke NAME` ends access on the next request.

## What is enforced

- **Network:** only `127.0.0.1:8765` is published, for nginx; Ollama has no published port and no internet; the security group should allow only 80/443 (and 22 from your address), never 8765 or 11434.
- **HTTPS:** the API refuses any request nginx did not mark `X-Forwarded-Proto: https`, so a token can never travel in clear text (`/healthz` is exempt and says only `ok`). The client address comes from the proxy's own `X-Forwarded-For` entry, so it cannot be spoofed.
- **Access:** valid token, right Host header, 1 MB body limit, per-address lockout. Projects are confined to `/workspace` (no absolute paths, `..` or symlinks out). Read-only unless the server switch and the token scope both allow more.
- **Container:** non-root, read-only filesystem, no Linux capabilities, `no-new-privileges`, memory/CPU/PID limits.
- **Model:** the default is an abliterated (refusal-free) Qwen3.8. None of the layers above depend on the model's own refusals, so they apply whichever weights you run. Residual risk: the API container can reach the internet through the `edge` network (needed to publish its port); with `ATUN_REMOTE_EXEC=0` nothing a client sends can run code.

## If something looks wrong

| You see | It means / do |
|---|---|
| `502` from nginx | the stack is not up yet: `docker compose ps`, `docker compose logs atun` |
| `401` | missing or wrong token (or no user created yet) |
| `403 https required` | the request skipped nginx, or nginx lacks `proxy_set_header X-Forwarded-Proto https;` |
| `400` | Host header not in `ATUN_ALLOWED_HOSTS` |
| `429` | too many refused tokens from that address: wait up to 15 minutes, or clear it at once with `atun server restart atun` |
| model download stopped | run `docker compose up -d` again; it resumes |
| `ollama ps` shows a CPU/GPU split | lower `ATUN_NUM_CTX` (`atun server config set ATUN_NUM_CTX 24576`), then `atun server up -d` |
| tool calls come back as text | the renderer/parser names do not match this model: `ATUN_RENDERER` / `ATUN_PARSER` in `~/.atun/server/.env`, then `FORCE=1 docker compose run --rm model-init` |
| GPU not found | `docker run --rm --gpus all --entrypoint nvidia-smi ollama/ollama:0.40.18` must list the card; otherwise fix the NVIDIA container runtime first |

The Ollama image is pinned (`0.40.18`, bundles CUDA 12.8 and 13 runtimes; your driver 595 / CUDA 13.2 is compatible). Update it deliberately by changing the tag in `docker-compose.yml`.
