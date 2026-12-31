---
title: atun
subtitle: Technical Documentation — Architecture, Deployment, Configuration, Security & Skills
author: atun Engineering Team
date: 2026-12-31
label: Technical documentation
template: technical
logo: assets/atun-logo.png
toc: true
theme: corporate
cover: band
cards: outline
tables: striped
font: sans
density: normal
---

::: pagebreak
# 1. Overview

atun is an open-source, local-first **agentic coding terminal**. It plans, writes code, executes it in a sandboxed workspace, reads the real errors and iterates until the tests pass. It runs on a **local model** (Ollama — nothing leaves your machine), or on **Claude, ChatGPT, Gemini, DeepSeek**, or **your own atun server**: you choose where your code goes. The agent, tools, safety rules and documents are identical on every provider.

The project ships in two repositories: **atun-code** (the Python/Perl agentic terminal, this document's main subject) and **atun-web** (the static documentation site that publishes the same material, with architecture diagrams, model guides and a live browser demo).

::: frame title="atun at a glance — one loop, one gate, any provider"
![atun layered architecture](diagrams/atun_layers.png)
:::

::: grid cols=3
::: card icon=target color=blue title="What it is"
An agentic coding terminal: plan, write, run, read the real errors, fix, repeat — until the tests pass.
:::
::: card icon=shield color=gray title="How it stays safe"
Every side effect passes one permission gate: layered policy, a filesystem jail, secret redaction and an audit trail.
:::
::: card icon=cloud color=blue title="Where it runs"
Local Ollama by default; Claude, ChatGPT, Gemini, DeepSeek or your own atun server when you choose.
:::
:::
::: stat value="313" label="Tracked files" color=blue icon=code
:::
::: stat value="150" label="Python modules" color=gray icon=terminal
:::
::: stat value="118" label="Test files" color=blue icon=check
:::
::: stat value="6" label="Model providers" color=gray icon=cloud
:::
::: stat value="Apache 2.0" label="License" color=blue icon=shield
:::
::: stat value="3.14+" label="Python required" color=gray icon=cpu
:::
::: chart type=hbar title="Python modules by layer" unit="modules"
Layer, Modules
tools, 40
core, 20
ui, 14
llm, 14
security, 12
cli, 11
code, 10
runtime, 8
server, 4
:::

## 1.1 Key capabilities

::: grid cols=2
::: card icon=rocket color=blue title="Agentic coding loop"
Plan → generate → pre-flight → test → reflect. Reads the project before writing, runs tests after every change, fixes failures until they pass.
:::
::: card icon=terminal color=gray title="Multi-language"
First-class Python and Perl; run_code supports bash, go, rust, c, cpp, java, javascript, ruby, php. Detects installed versions and project style before generating.
:::
::: card icon=cloud color=blue title="Provider-agnostic LLM"
Local Ollama, Claude, ChatGPT, Gemini free tier, or your own atun server. Switch any time with `/model`; the agent and tools never change.
:::
::: card icon=settings color=gray title="Skills: folder-based extension"
A skill is a folder (SKILL.md + optional Python tools + slash commands). Teams share workflows — code review, release notes, migrations — without touching atun's core.
:::
::: card icon=globe color=blue title="Web & browser tools"
`web` (search + robots-aware reads), `browse`/`browse_save` (one-shot headless scraping with a real browser), `browser` (visible window: click, type, upload, screenshot).
:::
::: card icon=file color=gray title="Designed documents"
`doc_write` produces PDF, DOCX, XLSX and HTML with cover pages, cards, callouts, charts and diagrams from a single markdown source.
:::
::: card icon=lock color=blue title="Sandboxed execution"
Time, memory, output and process-count bounds (Linux), optional network jail (`ATUN_NO_NETWORK`), permission modes (plan / auto) and an audit trail.
:::
::: card icon=server color=gray title="MCP + network server"
`atun serve` exposes the same engine as an MCP server (stdio or HTTP with tokens, scopes and rate limits), usable from any MCP client.
:::
:::

::: callout type=info title="Document scope"
This document is the single technical reference for atun and its companion site atun-web. It covers the software architecture, the two deployment forms (single-host Docker Compose and enterprise AWS), configuration, the skills extension system, packaging on PyPI, and a recommended local topology. Source of truth: the code in `atun/` and the markdown in `docs/md/` and `../atun-web/md/`.
:::

## 1.2 The loop

The whole product is one loop, repeated until the task passes:

::: flow dir=LR look=rounded
User request -> Plan: read the project, state the approach -> Generate: write/edit code -> Pre-flight: lint, types, quick run -> Test: run_tests / build -> Reflect: read real errors, fix, repeat
:::

Read-only questions never enter the loop: the agent inspects and answers. `atun --plan` forces plan mode (investigate and propose, change nothing); `atun ask` is a one-shot, read-only question.

## 1.3 Repository map

| Repository | What it is | Key contents |
|---|---|---|
| **atun-code** | The agentic terminal (this document) | `atun/` package, `tests/`, `server/` (Docker Compose templates), `evals/`, `install.sh`, `pyproject.toml` |
| **atun-web** | Static documentation site | `src/*.html` + built pages, `assets/logos/` (brand kit), `diagrams/` (architecture PNG/SVG/JSON), `md/` (the source markdown this document consolidates) |

The atun-web brand kit (logos, colours, diagrams) is the visual identity used throughout this document.

::: pagebreak
# 2. Software Architecture

atun is a single Python package (`atun/`, 166 files) with clean layering: the CLI owns arguments and sessions, `core/` runs the agent loop, `tools/` is everything the model can call, `llm/` hides the provider behind one interface, `security/` gates every side effect, and `server/` re-exposes the same engine over MCP.

::: frame title="Layered architecture — from the CLI to the provider"
![atun layered architecture](diagrams/atun_layers.png)
:::

## 2.1 Package layout

| Layer | Path | Responsibility |
|---|---|---|
| CLI / entry | `atun/cli/` (main, doctor, mcpcmd, evalcmd) | Argument parsing, startup menus, `atun doctor`, provider setup |
| UI | `atun/ui/` | Terminal rendering: welcome banner, markdown, dock, line editing, export |
| Agent core | `atun/core/` (agent, fixloop, build, compaction, context) | Planning, tool dispatch, iteration loop, context management |
| Tools | `atun/tools/` (38 modules) | Files, search, shell, background processes, web, browser, docs, charts, diagrams, claims |
| Languages & code | `atun/code/` | Language detection, repo map, error parsing, per-language instructions, knowledge base |
| LLM | `atun/llm/` (factory, ollama, chatgpt, deepseek, catalog, usage, ratelimit) | Provider factory, Ollama bootstrap, model catalog, login flows, DeepSeek client, usage/cost log, rate limiter |
| Security | `atun/security/` (gate, policy, permissions, jail, sandbox, redact, audit, hooks, remembered, pentest, evidence) | Permission gate, layered policy, command classifier, path jail, sandbox, secret redaction, audit log, hooks, remembered approvals, scan scope |
| Runtime | `atun/runtime/` (session, procs, guard, mcphub, llmbridge) | Session state, background processes, dependency guard, MCP hub |
| Server | `atun/server/` (mcp, remote, tokens) | MCP-over-HTTP service, remote sessions, token store and scopes |
| Config | `atun/config.py`, `atun/gpu.py` | Settings dataclass, filesystem locations, GPU detection and Ollama profiles |
| Skills | `atun/skill.py` | Skill manifest parsing, discovery, trust hashing, Context API for skill code |

::: card icon=code color=blue title="Style contract"
Type hints (`X | None`, `list[str]`), `pathlib` not os.path, f-strings, dataclass/pydantic records, context managers, `subprocess.run(..., check=True)` with lists (no shell=True), no mutable defaults, no bare except, `logging` not print in libraries. CI gate: `ruff check . && mypy atun && pytest -q`.
:::

## 2.2 The agent loop (core/)

The agent is a state machine over the conversation: each turn it receives the user message plus tool results, decides (via the LLM) which tools to call, dispatches them through the security gate, appends results, and repeats until it produces an answer or hits the iteration budget. Key behaviours:

- **Fix loop** (`core/fixloop.py`): after a turn that changed code, verification runs at the level set by `ATUN_VERIFY` (off / fast / full); failures feed straight back into the next turn with the real error text.
- **Compaction** (`core/compaction.py`): when the context approaches its budget, older tool results are summarised so the loop can continue in long sessions without losing the plan.
- **Answer contract** (`ATUN_ANSWER_CONTRACT=1` by default): advice and pushback turns must propose, not silently edit — the model is reminded to ask before changing files it was only asked about.

## 2.3 Tool system

Every tool is a Python function with a JSON-schema description. The model calls tools by name; the agent executes them and feeds results back. Tools are **deferred**: the model sees an index and loads full definitions on demand (`tool_search`), which keeps the context small even with a large tool set.

::: grid cols=2
::: card icon=file color=blue title="Files & search"
`read_file`, `write_file`, `edit_file`, `replace_lines`, `apply_patch`, `multi_edit`, `search`, `glob`, `list_dir`, `repo_map`, `kb`, `find_symbol`, `read_code`, `diagnose_file`, `format_code`
:::
::: card icon=terminal color=gray title="Execution"
`run_shell`, `run_code` (any language, compiled first when needed), `run_tests`, `bg_start` / `bg_logs` / `bg_stop` (background processes), `undo_last_edit`
:::
::: card icon=globe color=blue title="Web & browser"
`web` (search + robots-aware page reads, ≥1 s between requests per host), `browse` / `browse_save` (one-shot headless Chromium, saves pdf/png/html/json/csv/docx), `browser` (visible window: click, type, scroll, upload, download, screenshot; commit-gate on send/submit/pay/delete)
:::
::: card icon=file color=gray title="Documents & diagrams"
`doc_read` (Word, PDF, Excel, PowerPoint), `doc_write` (designed PDF/DOCX/XLSX/HTML from markdown with cover, cards, charts), `diagram` (architecture/flow diagrams, official AWS icons fetched on demand), `image_read`
:::
::: card icon=cloud color=blue title="Cloud & infra"
`cloud` (whoami, plan/state, logs, explain — read-only first for mutating commands), `aws_icons`, `deps` (outdated/vulnerable dependencies), `sql` (read-only SQLite/CSV)
:::
::: card icon=settings color=gray title="Extension & meta"
`skill` (run a skill workflow in its own context), `tool_search` (load more tools), `ask_model`, `ask_user`, `todo_write`, `remember`, `delegate` (read-only research sub-agent)
:::
:::

## 2.4 LLM layer

`atun/llm/factory.py` builds one chat interface from `ATUN_PROVIDER` + `ATUN_MODEL`; the rest of atun never sees a provider name.

| Provider | `ATUN_PROVIDER` | Default model | Notes |
|---|---|---|---|
| Local (Ollama) | `ollama` | GPU-dependent (e.g. `qwen3-coder:30b` on NVIDIA 32 GB) | atun starts Ollama itself with per-GPU settings; vision via Qwen-VL / Gemma 3 / LLaVA models |
| Claude (Anthropic) | `anthropic` | `claude-sonnet-5-5` | key checked against the API, stored owner-only in `~/.config/atun/keys.env` |
| ChatGPT (OpenAI) | `openai` | `gpt-5` | also any OpenAI-compatible endpoint (LM Studio, vLLM, llama.cpp) |
| Gemini (Google) | `gemini` | Flash-Lite pool | free tier: paced requests with local fallback |
| DeepSeek | `deepseek` | `deepseek-flash` | OpenAI-compatible API at `api.deepseek.com`; key in `DEEPSEEK_API_KEY`; see §2.4.1 |
| Your atun server | `atun-model` | what the server runs | token + scope auth, see §4.2 |

Vision is capability-checked before use: a text-only model is never handed an image.

### 2.4.1 DeepSeek specifics

`atun/llm/deepseek.py` subclasses the OpenAI client (`DeepSeekChat`) because the generic client gets two things wrong for DeepSeek:

- **Reply limit name.** DeepSeek calls it `max_tokens`, not `max_completion_tokens`; the payload is rewritten before sending.
- **Thinking mode.** When thinking is on, every earlier assistant turn must carry its `reasoning_content` back when the request offers tools — otherwise DeepSeek answers HTTP 400. The client re-attaches the stored reasoning to each assistant message on the way out, and captures `reasoning_content` from both full responses and streamed chunks (chunks are concatenated, so the pieces join up).

Thinking is **off unless `ATUN_THINK=1`**: it is slower and bills more output. When thinking is off, `temperature` is passed; when on, it is omitted (DeepSeek ignores it in thinking mode). The client is built with `max_retries=2`, `stream_usage=True` and a `Recorder` callback so every request is counted.

### 2.4.2 Usage, cost and rate limits

Two modules keep cloud usage honest:

**`atun/llm/usage.py` — what DeepSeek cost.** DeepSeek's API reports only the account balance (`GET /user/balance`); the usage history on `platform.deepseek.com` needs a browser login, so atun keeps its own log: one JSON line per request in `$ATUN_STATE_DIR/usage/deepseek.jsonl` (time, model, input/cached/output tokens, estimated cost — never any text). Requests made by other programs with the same key are not in it. Prices are USD per 1M tokens off-peak (input miss, input cached, output): `deepseek-flash` 0.15 / 0.003 / 0.60, `deepseek-v4-pro` 0.66 / 0.022 / 1.98; **peak hours cost double** (weekdays 01–04 and 06–10 UTC). `balance(key, url)` returns the account balance or a plain-language error; the key goes only to DeepSeek and never into the message.

**`atun/llm/ratelimit.py` — staying under the limits.** `RateLimiter` paces requests per minute, counts input tokens per minute and requests per day, and keeps the daily count on disk (`$ATUN_USAGE_DIR` or `$ATUN_STATE_DIR/usage/<model>.json`) so every session and every command shares one budget. It sleeps just long enough to stay under the limits instead of letting the API reject the call; a warning fires at 80 % of the daily quota; `DailyLimitReached` is raised when the day's requests are spent. Daily quotas reset at **midnight Pacific time** (when Google resets them). Limits are per model (`atun/llm/providers.py`), which is why a router can stack several free-tier pools; `limits.json` in the config directory overrides the built-in table.

## 2.5 Security model (client)

Every command the agent runs passes through one permission gate (`atun/security/gate.py`), backed by layered settings, a filesystem jail, a resource-bounded sandbox, secret redaction and an audit trail. The full model — the gate's decision order, the four settings layers, the jail levels, hooks, remembered approvals and scan scope — is in **§7 Security Model**.


::: pagebreak
# 3. Deployment

atun ships in two deployment forms that share the same codebase; the difference is the infrastructure around it. A third, lighter form — running atun only as an MCP server (`atun serve`) inside another tool — reuses the single-host stack without nginx or a GPU.

## 3.1 Single-host (Docker Compose)

The default form for a team GPU box: one machine runs everything behind the host's nginx, on `https://atun.example.com`.

::: frame title="Single-host atun server"
![Single-host atun server topology](diagrams/atun_single_host.png)
:::

- **nginx** (host) terminates TLS and proxies to `127.0.0.1:8765` — the only published port.
- **atun API** (container) runs the agent engine and MCP endpoints; login required, scopes enforced.
- **Ollama** (container, private network) serves the model; no published port, no internet.
- **model-init** (one-shot container) downloads the model into a persistent volume on first start; rebuilds never re-download it.
- Templates live in `server/` (`docker-compose.yml`, `Dockerfile`, `nginx.example.conf`, `scripts/`). Your settings live in `~/.atun/server/.env` (owner-only), never in the repository.

```bash
atun server config set ATUN_ALLOWED_HOSTS atun.your-domain.com
atun server check        # Docker, NVIDIA runtime, disk, port
atun server up -d        # builds, downloads the model once, starts in background
atun server token create me --scope model --scope read
curl -s -o /dev/null -w '%{http_code}\n' https://atun.example.com/mcp   # 401 = up and asking for login
```

Host requirements: Docker with the NVIDIA runtime, ~25 GB free in `/atun`, and the nginx block from `server/nginx.example.conf` (must set `X-Forwarded-Proto https`).

## 3.2 Enterprise AWS (Terraform)

For multi-team use: multi-AZ, WAF, centralised observability, all infrastructure as code.

::: frame title="Enterprise AWS architecture"
![Enterprise AWS deployment](diagrams/atun_aws_enterprise.png)
:::

Key properties:

- **3-subnet VPC** (10.0.0.0/16): two public subnets (one per AZ) host the ALB and NAT Gateway; a private subnet spans both AZs and hosts all compute — no public IPs.
- **AWS WAF** in front of the **Application Load Balancer** filters malicious traffic before it reaches the service.
- **ECS Fargate** runs the atun service in the private subnet (no public exposure for the agent runtime).
- **EC2 GPU** instance runs Ollama for LLM inference, reachable only on port 11434 inside the VPC.
- **S3 + KMS** for checkpoints and artifacts (versioned, SSE-KMS); **Secrets Manager** for keys and tokens; **CloudWatch + CloudTrail** for logs, metrics and audit.

### 3.2.1 Terraform module structure

The deployment is fully managed via Terraform in `infra/terraform/`; each file maps to a layer of the architecture above:

| File | Resources | Purpose |
|---|---|---|
| `providers.tf` | AWS provider, region pinning | Provider configuration |
| `variables.tf` | Input variables | Region, instance types, subnet CIDRs, environment |
| `vpc.tf` | VPC, 3 subnets (2 public, 1 private), IGW, NAT GW, route tables | Multi-AZ networking |
| `ecs.tf` | ECS cluster, Fargate service, task definition, IAM roles | atun service compute |
| `load-balancer.tf` | ALB, listener, target group, AWS WAF web ACL | Ingress & routing |
| `data.tf` | S3 (versioned, SSE-KMS), DynamoDB, Secrets Manager, KMS key | Data & secrets |
| `observability.tf` | CloudWatch log group, CloudTrail trail, alarms | Logging & audit |
| `outputs.tf` | ALB DNS, S3 ARN, ECS service name | Deployment outputs |

### 3.2.2 CI/CD pipeline (GitHub Actions)

::: flow dir=LR look=rounded
Push to main -> GitHub Actions: build Docker image -> Push to ECR -> terraform plan -> Manual approval (prod) -> terraform apply -> ECS service rolling update
:::

- **Trigger:** `workflow_dispatch` (manual) or push to `main` (plan only).
- **Auth:** AWS OIDC role — no long-lived keys.
- **Rolling updates:** ECS deployment circuit breaker; new tasks must pass the `/health` check (every 30 s, 3 failures = unhealthy) before old ones terminate.

### 3.2.3 First-time deployment checklist

::: callout type=tip title="First-time deployment"
1. `cd infra/terraform && terraform init`
2. Fill in `terraform.tfvars` (region, CIDRs, instance types).
3. `terraform plan` — review the proposed resources.
4. `terraform apply` — creates VPC, ECS, ALB, WAF, S3, etc.
5. Build and push the Docker image to ECR.
6. Point the ECS task definition at the new image; verify with `aws ecs describe-service` and CloudWatch logs.
:::

## 3.3 Scaling & health

- **Horizontal:** ECS Fargate auto-scales on CPU/memory, minimum 2 tasks (one per AZ).
- **GPU:** the EC2 GPU instance is fixed-size; for multi-user, add a second GPU instance and load-balance Ollama requests.
- **Health:** ALB target-group checks on `/health`; `/healthz` on the atun API returns only `ok`.

## 3.4 Local topology recommendation

::: callout type=warning title="Recommended local topology (single GPU box)"
The pattern that works best for a small team, and what this document recommends as the default:

1. **One GPU host** (e.g. RTX PRO 4500 Blackwell, 32 GB) runs the single-host stack: atun API + Ollama in Docker Compose, model on a persistent volume.
2. **nginx on the same host** terminates TLS; only 80/443 are public. The security group (or firewall) allows 22 from your address and never 8765 or 11434.
3. **Each developer's laptop** runs atun natively (`./install.sh`) and points `ATUN_PROVIDER=atun-model` at the box, with a personal token scoped to `model` (files stay on the laptop) plus `read` for server-workspace questions. Give `exec` only to people you trust — it is code execution on your server.
4. **Private code never leaves the laptop** in this topology: only prompts and the files the agent reads go to the server, and only with the scopes you granted.
5. **No GPU on a laptop?** Use Claude or ChatGPT from the same install — nothing else changes. Free tier: Gemini Flash-Lite with local fallback.
:::

| Topology | When | Cost profile |
|---|---|---|
| Laptop only + Ollama | solo, AMD iGPU or 16 GB RAM; 8B-class models, 16K window | free, slower |
| Laptop + cloud provider | solo, no GPU; best quality | per-token / subscription |
| **Team GPU box (recommended)** | 2–10 devs sharing one NVIDIA card; 30B MoE model, 64K window | one-time hardware |
| Enterprise AWS | multi-team, compliance, HA | monthly cloud bill |

::: pagebreak
# 4. Configuration

All configuration is environment-driven and read through one `Settings` dataclass (`atun/config.py`). Precedence: **environment variable → saved state (`state.json`) → GPU-aware default**. Nothing is committed to a repository; user settings live under the home folder.

## 4.1 Where things are stored

| What | Where |
|---|---|
| Provider keys (checked against the API, owner-only) | `~/.config/atun/keys.env` |
| Remembered choices (provider, model per provider) | `~/.config/atun/state.json` |
| Your skills + trust record (`trust.json`) | `~/.atun/skills/`, `~/.atun/trust.json` |
| Server configuration (`.env`, `mcp.json`) | `~/.atun/server/` — never commit it |
| Per-project notes and generated document sources | `<project>/.atun/` |
| Managed settings (system-wide) | `/etc/atun` (Linux), overridable with `ATUN_MANAGED_DIR` |

All locations are overridable for tests and managed deployments: `ATUN_CONFIG_DIR`, `ATUN_HOME`, `ATUN_STATE_DIR`.

## 4.2 Core settings

| Variable | Default | Meaning |
|---|---|---|
| `ATUN_PROVIDER` | `ollama` | Provider: `ollama`, `anthropic`, `openai`, `gemini`, `atun-model` (aliases accepted: claude, chatgpt/gpt, google, local, atun) |
| `ATUN_MODEL` | GPU-dependent | Wins over everything; per-provider saved models otherwise |
| `ATUN_NUM_CTX` | auto by VRAM | Context window (16K / 64K / 128K scale with GPU memory) |
| `ATUN_KV_CACHE` | `q8_0` on NVIDIA | KV-cache quantization: `f16` \| `q8_0` \| `q4_0` (q8_0 ≈ half the KV memory per token, near-lossless) |
| `ATUN_GPU` | auto-detected | Force `nvidia` \| `amd` \| `none` when detection is wrong |
| `ATUN_MAX_TOKENS` | 0 (no cap) | Cap on a reply length |
| `ATUN_LLM_TIMEOUT` | 300 s | LLM request timeout |
| `ATUN_VERIFY` | `fast` | Post-change verification: off \| fast \| full |
| `ATUN_SHELL_TIMEOUT` | 120 s | Shell command bound |
| `ATUN_NO_NETWORK` | false | Network jail for sandboxed execution |
| `ATUN_FALLBACK` | — | Comma-separated fallback providers/models when the primary fails |
| `ATUN_WORKSPACE` | `./workspace` | Working directory for generated programs |
| `ATUN_RENDERER` / `ATUN_PARSER` | model defaults | Ollama tool-call renderer/parser names (fix "tool calls come back as text") |
| `ATUN_IGNORE_ROBOTS` | false | Override robots.txt refusals in the web tool |

## 4.3 GPU profiles

atun detects the GPU (`atun/gpu.py`) and picks Ollama settings for it; `atun doctor` shows what was found.

::: grid cols=2
::: card icon=cpu color=blue title="NVIDIA (CUDA)"
Started with `OLLAMA_FLASH_ATTENTION=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_KV_CACHE_TYPE=q8_0`. Default model `qwen3-coder:30b` (MoE, ~3B active per token — fast and tool-trained). Window by VRAM: 16K (22–28 GB), **64K (28–40 GB)**, 128K (40+ GB).
:::
::: card icon=cpu color=gray title="AMD Radeon iGPU (Vulkan)"
Started with `OLLAMA_VULKAN=1`, 16K window, and the model saved in `state.json` (e.g. Qwen3-8B GGUF Q4_K_M). Nothing to configure.
:::
:::

Model fit on a 32 GB card (weights + estimated KV cache at 32K):

| Choice | Weights | + 32K window | Verdict |
|---|---|---|---|
| `qwen3-coder:30b` (Q4_K_M) | 19 GB | ~23 GB | **default**: easy, fast; atun uses 64K on 32 GB (~25 GB total) |
| unsloth `Qwen3-Coder-30B-A3B:Q5_K_M` | 21.7 GB | ~26 GB | better quality; tight at 64K — set `ATUN_NUM_CTX=32768` |
| same repo, `:Q6_K` | 25.1 GB | ~30 GB | best that fits; use `ATUN_NUM_CTX=24576` |
| `qwen3-coder:30b-a3b-q8_0` | 32 GB | does not fit | spills to CPU: slow, avoid |

If Ollama runs as a systemd service, atun leaves it alone — give the service the same environment variables (`sudo systemctl edit ollama`). `ollama ps` after the first request should show 100% GPU; a CPU/GPU split means the window is too big: lower `ATUN_NUM_CTX`.

## 4.4 Server configuration (`~/.atun/server/.env`)

| Variable | Meaning |
|---|---|
| `ATUN_ALLOWED_HOSTS` | Public host names accepted (400 otherwise). Default: localhost only |
| `ATUN_NUM_CTX`, `ATUN_KV_CACHE`, `ATUN_RENDERER`, `ATUN_PARSER` | Same semantics as client-side |
| `ATUN_REMOTE_EXEC` | 1 = tokens with `exec` scope may edit and run in the server workspace |
| Ollama image tag | Pinned (`0.40.18`); update deliberately in `docker-compose.yml` |

### Tokens & scopes

Users are created on the server; tokens are shown **once** (only the hash is stored):

```bash
atun server token create alice                          # model + read, 90 days
atun server token create bob --scope model --scope read --scope exec --days 30
atun server token list && atun server token revoke alice
```

| Scope | The user can |
|---|---|
| `model` | use the server's model from their own atun (their files stay on their PC) |
| `read` | ask the server's agent about projects in the server workspace (read-only; also MCP: `project_agent`, `list_sessions`) |
| `exec` | also edit files and run code there — needs `ATUN_REMOTE_EXEC=1`; give it only to people you trust |

Five wrong tokens from one address lock it out (15 min, doubling up to 24 h). Each call is logged with the token's *name*, never its value or your prompt. A saved session belongs to its token: no other token can list or resume it.

### What the server enforces

- **Network:** only `127.0.0.1:8765` is published (for nginx); Ollama has no published port and no internet; security group allows 80/443 (and 22 from your address), never 8765 or 11434.
- **HTTPS:** the API refuses any request nginx did not mark `X-Forwarded-Proto: https`, so a token can never travel in clear text (`/healthz` exempt).
- **Host check:** requests whose Host header is not in `ATUN_ALLOWED_HOSTS` get 400.

### Server troubleshooting

| You see | It means / do |
|---|---|
| `502` from nginx | stack not up yet: `docker compose ps`, `docker compose logs atun` |
| `401` | missing/wrong token, or no user created yet |
| `403 https required` | request skipped nginx, or nginx lacks the `X-Forwarded-Proto` header |
| `429` | too many refused tokens from that address: wait, or `atun server restart atun` |
| model download stopped | `docker compose up -d` again — it resumes |
| CPU/GPU split in `ollama ps` | lower `ATUN_NUM_CTX`, then `atun server up -d` |
| tool calls come back as text | fix `ATUN_RENDERER`/`ATUN_PARSER`, re-run model-init with `FORCE=1` |

::: pagebreak
# 5. Skills: Extending atun

A **skill** is a folder. atun finds it, reads its instructions, loads its tools, and picks up changes while it runs. Code that follows the structure needs no changes to atun's core. Skills let teams share repeatable workflows — code review, release notes, diagram generation, migration steps — as named, versioned units.

## 5.1 Where skills live

| Location | Audience | Trust |
|---|---|---|
| `~/.atun/skills/<name>/` | you, in every project | trusted (your own home) |
| `<repo>/skills/<name>/` | everyone who uses the repository (commit it) | asks once, per exact content |
| `<repo>/.atun/skills/<name>/` | you, in this project only | asks once, per exact content |

A folder counts only when it contains a `SKILL.md`. Name precedence: **project beats repo beats user**. Repository skills run code from the repository, so atun asks before loading (`/skill trust <name>`); the trust record lives in `~/.atun/trust.json` and is bound to the skill's exact files — any edit asks again.

## 5.2 The structure

```
<name>/
  SKILL.md        required: frontmatter (name, description, ...) + the instructions the model follows
  skill.py        optional: `def register(api)` adding tools; runs in atun's process
  commands/*.md   optional: slash commands, each a prompt template using $ARGUMENTS
  (anything else) reference files the instructions may point at
```

The frontmatter is a small YAML subset parsed by `atun/skill.py`. Recognised keys: `name`, `description`, `mode` (`instructions` or `agent`), `mutates`, `permissions` (list), `requires` (list of Python packages), `argument-hint`. The body after the frontmatter is the instruction text the model reads when the skill runs.

## 5.3 Built-in workflows

atun ships four built-in skills that run in their own context:

| Skill | When to use it |
|---|---|
| `product` | the user wants a NEW product, app or service designed from an idea (requirements → architecture → contracts → tests; each phase checked by code and approved by the user) |
| `fix` | repair failing tests (run them, find the root cause, fix until green) |
| `build` | implement a defined feature from a plan |
| `diagrams` | redraw the project's diagrams to match the current code |

They are invoked with the `skill` tool and never for questions or small edits.

## 5.4 Skill tools (`skill.py`)

A skill's `skill.py` defines `def register(api)` and adds tools:

```python
@api.tool(summary="Count words in a document")
def word_count(ctx, path: str) -> str:
    """Return the word count of the file at `path`."""
    text = ctx.read(path)          # free: read any project file
    return f"{len(text.split())} words"
```

| Context API | Permission needed | What it does |
|---|---|---|
| `ctx.read(path)` | none | Read a project file |
| `ctx.write(path, text)` | `write-files` | Write a project file |
| `ctx.run(command)` | `run-commands` | Run a shell command in the project |
| `ctx.http_get(url)` | `network` | HTTP GET (goes through the web tool) |
| `ctx.ask_model(prompt)` | none | Call the model for a sub-task |

Undeclared permissions are refused with a `PermissionError` that the model sees as `DENIED: ...`. A skill's bug comes back to the model as text and never crashes the turn.

## 5.5 Writing a skill (step by step)

1. **Decide the boundary.** What does the skill do, and what is it *not* for? The description line is all the model sees when deciding — keep it short and specific.
2. **Write `SKILL.md`.** Frontmatter first (`name`, `description`, `mode`, `permissions`), then plain-language instructions: when to use it, the steps, what a good result looks like.
3. **Add `skill.py` only if needed.** If the workflow is pure instructions, skip it. Tools get the `<skill_name>_` prefix; clashes with built-in tools are rejected.
4. **Add slash commands** in `commands/` for the common invocations (`{"name": "review", "prompt": "Review $ARGUMENTS against ..."}`).
5. **Place it.** `~/.atun/skills/` for personal use; `<repo>/skills/` (committed) to share with the team — teammates run `/skill trust <name>` once per exact content.
6. **Test it like any code.** Put it in a temporary `ATUN_HOME`, load it with `ProjectAgent`, call its tools (see `tests/test_skill_folders.py`).

::: callout type=info title="Example"
An example skill lives in `docs/examples/skills/word-stats/`: copy it to `~/.atun/skills/` to try it.
:::

## 5.6 MCP: extending atun with external servers

Beyond skills, atun's server mode speaks **MCP (Model Context Protocol)** over HTTP, making it interoperable with any MCP-compatible client. The server's agent may use MCP servers declared in `~/.atun/server/mcp.json` for its own tools. Clients connect with:

```bash
atun mcp serve --token <token>      # expose atun as an MCP server
atun mcp add <name> <url>           # register a remote MCP server as a tool source
```

MCP is the standard for agent-to-tool communication; choosing it means atun can both consume and provide tools across process boundaries without custom glue.

::: pagebreak
# 6. Packaging and PyPI Distribution

atun is published as a standard Python package: `pyproject.toml` at the repository root, no setup.py, installable with pip. The same artifact serves developers (editable install), servers (Docker image) and end users (PyPI or git clone + `install.sh`).

## 6.1 Package metadata

| Field | Value |
|---|---|
| Name | `atun` |
| Version | 0.42.0 |
| License | Apache-2.0 (`LICENSE`, `NOTICE`) |
| Requires Python | >=3.14 (tested on 3.14, locally and in the server image) |
| Classifiers | Beta; Developers; POSIX Linux / macOS; Python 3 |
| Author | Gonzalo A. Navarro |

## 6.2 Dependencies

The runtime dependency set is pinned to major-version ranges so a fresh install always resolves:

| Dependency | Range | Role |
|---|---|---|
| `langgraph` | >=0.2,<2 | agent loop (plan → act → observe) |
| `langchain-core` | >=0.3,<2 | tool/message abstractions |
| `langchain-ollama` | >=0.2,<2 | local model client |
| `langchain-google-genai` | >=4.0,<5 | Gemini provider |
| `langchain-anthropic` | >=0.3,<2 | Claude provider |
| `langchain-openai` | >=0.3,<2 | ChatGPT / GPT provider |
| `python-dotenv` | — | `.env` loading in `config.py` |

Optional extras: `docs` (libraries for documents/PDF the agent writes) and `browser` (Chromium for the browser tools). Dev tooling (pytest, mypy, coverage) is configured in `pyproject.toml` with project-local caches under `~/.cache/atun-dev/`.

## 6.3 Install paths

::: grid cols=3
::: card icon=terminal color=blue title="From PyPI"
`pip install atun` — the canonical path once the package is released; `atun` lands on PATH, `atun doctor` verifies.
:::
::: card icon=code color=green title="From git (current)"
`git clone` + `./install.sh`: creates a private `.venv`, installs the libraries into it and puts an `atun` launcher in `~/.local/bin`. Flags: `--docs --browser` for extras, `--dev` for tests.
:::
::: card icon=server color=purple title="Docker (server)"
The `server/Dockerfile` builds the same package into the image; Ollama is a sibling container. The image is what CI pushes to ECR for enterprise deployments.
:::
:::

## 6.4 Release checklist

1. Bump `version` in `pyproject.toml`; update `NOTICE` if third-party components changed.
2. Run the full suite (`pytest`), `mypy`, and `atun doctor` on 3.14.
3. Build wheels + sdist: `python -m build`; verify metadata with `twine check`.
4. Publish to PyPI; tag the release in git with the version and a changelog entry.
5. Rebuild the Docker image from the new tag and update `docker-compose.yml` pins where relevant (Ollama is pinned separately and updated deliberately).

::: callout type=warning title="Versioning"
atun is 0.x: minor versions may change behaviour. The Ollama image pin (`0.40.18`, CUDA 12.8/13 runtimes) is independent of the package version — update it deliberately and re-run `atun doctor` after either change.
:::

# 7. Security Model

atun's security is enforced in code, in `atun/security/` (12 modules, ~2,200 lines), and in the deployment around it. The client-side model has one choke point — the permission gate — and a set of layers that can only make it stricter.

## 7.1 The permission gate

Every command the agent runs — shell, tests, `run_code`, background processes — passes through `authorize()` in `atun/security/gate.py`. It returns a denial message or `None`, plus who approved it. The decision order is fixed:

::: frame title="The permission gate — how a command is decided"
![The permission gate decision order](diagrams/atun_gate.png)
:::

The nine checks, in order — the first one that matches decides:

1. **Hard deny-list** (`permissions.classify`) — commands that are never run, whatever the settings say.
2. **Deny rules** — `policy.decide("Bash", command)`; a deny in any layer wins.
3. **Jail** — when `jail_mode != "off"`, `path_tokens()` extracts the absolute, symlink-resolved paths a command appears to touch; anything outside the allowed directories asks first (read-only commands may be granted read, others read+write).
4. **Ask rules / hook asks** — a rule or a `PreToolUse` hook can force a prompt even when the command would otherwise be allowed.
5. **Read-only policy** — commands classified `ALLOW` (safe, read-only) run without asking.
6. **Allow rules** — a matching `allow` rule runs the command, unless plan mode is on.
7. **Auto mode** — `--auto` proceeds for commands `auto_ok()` accepts; inline scripts need a session approval.
8. **Remembered approvals** — commands the user answered "always" to for this project.
9. **User prompt** — otherwise the user is asked; in plan mode the command is refused with a proposal instead; with nobody to answer (non-interactive) an ask is a denial.

Every denial and decline is logged (`shell.denied`, `shell.declined`) with its reason.

## 7.2 Layered settings and permission rules

`atun/security/policy.py` reads four layers, highest authority first:

| Layer | File | Who sets it |
|---|---|---|
| managed | `<ATUN_MANAGED_DIR or /etc/atun>/managed-settings.json` | an administrator |
| user | `<ATUN_CONFIG_DIR or ~/.config/atun>/settings.json` | you |
| project | `<root>/.atun/settings.json` | checked in; may come from a cloned repo |
| local | `<root>/.atun/settings.local.json` | private |

The format is a subset of Claude Code's settings, so existing hook and permission snippets port over: `permissions.allow / ask / deny`, `maxMode`, `defaultMode`, `hooks`, `instructionFiles`, `allowManagedPermissionRulesOnly`, `allowManagedHooksOnly`, `disableAllHooks`. Rules are `Bash(npm test:*)`, `Read(.env)`, `Edit(infra/**)` and match by glob; a compound command is split on `&&`, `||`, `;` and `|` and every segment must match.

The invariants are **tighten-only**:

- deny beats ask beats allow, whatever layer each came from;
- a lower layer can add deny/ask, but its allow can never override another layer's deny/ask;
- `maxMode` is a ceiling — the lowest one across layers wins;
- a managed file that exists but cannot be read **fails closed** (manual mode, no allow rules, no auto approvals);
- a project's own `allow` rules and hooks are ignored until you trust them — a cloned repo must not be able to pre-approve commands or run code on its own.

## 7.3 The filesystem jail

`atun/security/jail.py` has two enforcement levels, weakest first:

- **`paths`** — commands are scanned for path arguments; anything outside the allowed directories asks the user first. This is a **heuristic**: a command that builds a path at run time (`cat $(echo /et)c/passwd`) is not caught.
- **`bwrap`** — the shell runs inside bubblewrap: the rest of the filesystem is read-only, `$HOME` is hidden, only the project and granted directories are writable. The kernel enforces it. Opt-in, because it also hides credentials (`~/.aws`, `~/.config/gcloud`) that cloud CLIs need unless you bind them explicitly.

A `Scope` is the set of reachable directories: the project root, user grants, policy directories and the session's **private** temp directory — the shared `/tmp` is deliberately excluded because it holds other programs' files. Credential locations (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, `/etc/shadow`, `/etc/sudoers`, `/root`, plus atun's own config and `trust.json`) are **never granted by a prompt**; only an explicit `Read(...)`/`Edit(...)` allow rule opens them. Toolchain and system binary directories are always readable/executable but never writable.

## 7.4 The sandbox

`atun/security/sandbox.py` runs generated code in a throwaway workspace with a timeout and resource limits (`RLIMIT_CPU`, `RLIMIT_FSIZE`, `RLIMIT_AS` on Linux), kills the whole process group on timeout, and truncates output to 8,000 characters. `ATUN_NO_NETWORK=true` cuts the network. **This is a bound, not a security boundary** — it stops a buggy script from hanging or flooding the machine; for untrusted code use a container or VM.

## 7.5 Secret redaction

`atun/security/redact.py` keeps secrets out of what the model sees and what is logged:

- `redact()` strips private keys, AWS key IDs and secret access keys, GitHub/Slack/GCP tokens, bearer tokens, credentials in database URLs and `password=...`-style assignments.
- `is_secret_file()` flags `.env`, `*.pem`, `id_rsa*`, `credentials`, `*.p12`, `*.pfx`, `*.key`, service-account JSON — content that is never shown to the model verbatim.
- `child_env()` builds the environment for a shell, script or background process **without atun's own provider keys** (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `ATUN_REMOTE_TOKEN`), so a `printenv` cannot put them in front of the model; `ATUN_PASS_ENV=NAME,NAME` hands chosen ones on.
- `scrub_output()` removes atun's own key values by value, then anything shaped like a provider key (`sk-...`, `AIza...`, `ghp_...`, `AKIA...`).
- Web and browser content is prefixed with an explicit untrusted-data marker.

## 7.6 Audit trail

`atun/security/audit.py` writes an append-only JSONL record of every command, edit and process action to `$ATUN_STATE_DIR/audit` (default `~/.local/state/atun/audit`), one file per day, owner-only (`0600`), with secrets redacted. Disable with `ATUN_AUDIT=false`. It is a local record for your own review — **not tamper-proof**.

## 7.7 Hooks

`atun/security/hooks.py` implements Claude Code's command protocol, so existing hook scripts work unchanged. Events: `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `SessionStart`, `Stop`. A hook is a shell command receiving a JSON object on stdin (`session_id`, `cwd`, `hook_event_name`, `tool_name`, `tool_input`, `tool_response`, `prompt`). Exit code 0 = ok (stdout may be JSON or context), 2 = **block** with stderr shown to the model, other = non-blocking warning. JSON stdout can return `{"decision":"block"}` or `hookSpecificOutput.permissionDecision` of `deny`/`ask`. **Hooks can only tighten**: a hook "allow" is ignored and can never override a permission rule or a prompt.

## 7.8 Remembered approvals

`atun/security/remembered.py` stores the commands you answered "always" to and the directories outside the project you allowed, in the **user's** config directory (`approvals.json`, owner-only), keyed by the project's real path — never read from the project folder, so a cloned repository cannot ship approvals for itself. Only things safe to repeat are remembered: a command auto mode would also refuse (cloud CLIs, `rm -rf`, `git push`, global installs, in-place edits) stays "this session only", and credential directories are never stored. Writes are atomic (temp file + `os.replace`).

## 7.9 Scan scope (security tools)

`atun/security/pentest.py` guards the security-scanning tools with two tiers:

- **passive** (nmap default, nikto, nuclei default templates, ZAP baseline, gobuster/ffuf, whatweb) — the target must be a string the **user typed in their own message this turn**; never one the model read from a file, inferred from context, or reused from an earlier task. Checked fresh every call.
- **active** (sqlmap, Metasploit, ZAP active scan, nuclei intrusive/exploit tags, `nmap -A`) — the target must additionally be in the project's **confirmed scope**. Confirming is a one-time step per target, after which active actions against it run without asking again, including across restarts.

Scope lives in the user's config directory, keyed by the project's real path, never inside the project folder; entries record who/when for the audit trail and can be revoked or listed. `atun/security/evidence.py` normalizes scanner output into findings for `atun/tools/security_scan.py`.

## 7.10 Deployment-side controls

::: grid cols=2
::: card icon=lock color=blue title="Network isolation"
Server compute runs in private subnets (AWS) or behind nginx on a single host. No public IP on the agent runtime; all traffic enters through ALB + WAF or the host's nginx, which is the only TLS terminator.
:::
::: card icon=shield color=green title="Secrets management"
Provider keys live in `~/.config/atun/keys.env` (owner-only), never in the repository. Server secrets go to Secrets Manager (AWS) or `~/.atun/server/.env`. Tokens are stored as hashes; the API requires login on every request.
:::
::: card icon=users color=purple title="Token model"
API tokens are per-user, created with `atun server user add`, hashed at rest, and rate-limited per address (429 after repeated refusals). The public-address gate in the browser driver checks every request.
:::
::: card icon=search color=amber title="Observability"
CloudWatch + CloudTrail in AWS (logs, metrics, audit); on a single host, `docker compose logs` plus the host's nginx access log. Nothing is shipped to a third party.
:::
:::

The browser tool adds its own gates: send/submit/apply/post/pay/delete require approval, and downloads check every redirect hop.


# 8. Design Decisions

1. **Local-first.** The default deployment runs entirely on the developer's machine; no data leaves the host unless the user explicitly switches to a cloud provider or the atun server.
2. **Ollama as the inference engine.** Ollama provides a simple HTTP API, automatic model management and GPU detection. atun wraps it with a thin client and adds GPU-aware context sizing (`gpu.py`).
3. **Abliterated local model.** The default abliterated Qwen GGUF variant acts without hedging — critical for multi-step tool-use loops where refusal breaks the plan → generate → test cycle.
4. **MCP protocol for remote mode.** Makes atun interoperable with any MCP-compatible client as both a tool provider and consumer, instead of a custom wire format.
5. **Terraform for enterprise infrastructure.** Every AWS resource is code in `infra/terraform/`; the directory structure maps one-to-one onto the architecture layers, so the diagram, the IaC and the docs never drift apart silently.
6. **Skills as folders, not plugins.** No registration step, no API to learn: a folder with a `SKILL.md` is discoverable immediately, hot-reloadable, and testable like code. Trust is content-bound (hash), so edits re-ask.
7. **Provider switching without reconfiguration.** One `Settings` dataclass, one alias table (`google`→gemini, `chatgpt`→openai, `remote`→atun-model), and `/model` in the REPL; the agent loop does not know which provider it is talking to.
8. **Same nginx in both deployment forms.** In AWS it sits behind the ALB; on a single host it terminates TLS directly. One config to reason about, test and patch.
9. **Native context up to 262K tokens; atun uses 16K–128K by VRAM.** Sufficient for most coding tasks while keeping KV cache inside the card (`q8_0` KV on NVIDIA halves per-token memory near-losslessly).
10. **CI/CD via GitHub Actions.** AWS OIDC authentication (no long-lived keys), ECR push, manual approval for production `terraform apply`.

# 9. Appendix

## 9.1 Repository layout

| Path | Contents |
|---|---|
| `atun/` | the package: `cli/`, `core/`, `tools/`, `llm/`, `security/`, `ui/`, `config.py`, `gpu.py`, `skill.py` |
| `server/` | Docker templates: `docker-compose.yml`, `Dockerfile`, `nginx.example.conf`, `scripts/` |
| `tests/` | 118 test files; fakes and a demo MCP server for integration tests |
| `evals/` | evaluation harness for model quality |
| `docs/` | this documentation (`docs/` in the repository) |
| `../atun-web/` | the public website: static HTML, brand assets (logos, diagrams), and the source of the enterprise architecture spec |

::: frame title="Recommended local topology"
![Recommended local topology for a team](diagrams/local_topology.png)
:::

## 9.2 Where things are stored

| What | Where |
|---|---|
| Provider keys | `~/.config/atun/keys.env` |
| Remembered choices (model, provider) | `~/.config/atun/state.json` |
| Personal skills | `~/.atun/skills/` |
| Trust records | `~/.atun/trust.json` |
| Server configuration (env, MCP) | `~/.atun/server/` |
| Users, sessions, model, workspace (server) | Docker volumes / host folders |
| Per-project notes and generated docs' sources | `<project>/.atun/` |

## 9.3 Troubleshooting quick reference

| Symptom | Fix |
|---|---|
| `atun: command not found` | add `~/.local/bin` to PATH (the installer prints the exact line) |
| Ollama not reachable | `docker compose up -d ollama`, check the port in `~/.atun/server/.env` |
| GPU not found (server) | `docker run --rm --gpus all --entrypoint nvidia-smi ollama/ollama:0.40.18` must list the card; otherwise fix the NVIDIA container runtime |
| `403 https required` | request skipped nginx, or nginx lacks the `X-Forwarded-Proto` header |
| `429` | too many refused tokens from that address: wait, or `atun server restart atun` |
| model download stopped | `docker compose up -d` again — it resumes |
| CPU/GPU split in `ollama ps` | lower `ATUN_NUM_CTX`, then `atun server up -d` |
| tool calls come back as text | fix `ATUN_RENDERER`/`ATUN_PARSER`, re-run model-init with `FORCE=1` |

## 9.4 Further reading

- `README.md` — quick start and feature tour
- `server/README.md` — the single-host server, end to end
- `../atun-web/md/architecture_specification.md` — the full enterprise specification (VPC topology, Terraform modules, model quality profile)
- `../atun-web/md/SKILLS.md`, `SETUP.md`, `GPU.md` — deep dives mirrored in sections 4 and 5 here

## 9.5 About this document
This documentation was produced **with atun itself**. The agent read the base code of atun-code and the atun-web repository, mapped the architecture, deployment, configuration and skills systems, drew the local topology diagram, and wrote and generated this PDF and DOCX — a working example of atun's own plan → generate → verify loop applied to its own documentation.

**Version 2 (2026-12-31).** Reviewed against the current code base and extended with: the DeepSeek provider (§2.4.1), usage, cost and rate limits (§2.4.2), and a full security model (§7) covering the permission gate, layered settings, the filesystem jail, the sandbox, secret redaction, the audit trail, hooks, remembered approvals and scan scope. File and test counts were refreshed from the repository.
