<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/atun-mark-on-dark.svg">
    <img src="assets/atun-mark-on-light.svg" alt="atun logo" width="72">
  </picture>
</p>

# atun

Open-source agentic coding terminal (Python, Perl and many other languages). It plans, writes code, executes it in a
sandboxed workspace, reads the real errors and iterates until it passes. Runs on a **local model** (Ollama / Qwen: nothing leaves
your machine) or on **Claude, ChatGPT or Gemini**, or on your own atun server: you choose where your code goes
(see *Choosing the model* below). Loop: plan -> generate -> pre-flight -> test -> reflect.

## Quick start (Linux, macOS)
From PyPI (Python 3.14+; `pipx` keeps it in its own environment):
```bash
pipx install atun               # or: pip install atun   (extras: atun[docs], atun[browser])
atun doctor                     # checks everything and says what to fix
```
From source (private `.venv`, optional extras installed for you):
```bash
git clone https://github.com/atun/atun-code.git atun-code && cd atun-code
./install.sh                    # private .venv + the `atun` command (add --docs --browser for documents/PDF/browser extras, --dev for tests)
atun doctor                     # checks everything and says what to fix
cd ~/my-project && atun         # asks where the model runs (local, Claude, ChatGPT, Gemini, your server), then opens the terminal
atun --auto                     # auto mode;  atun --plan = read-only;  atun -C /path/to/project
atun ask "why does the login test fail?"     # one-shot, read-only
atun run "word counter from stdin" -l perl   # one-shot single-file program
atun serve                      # same engine as an MCP server (stdio)
```
Full setup guide (choosing the model, local Ollama, API keys, running your own server and creating its users): **[docs/md/SETUP.md](docs/md/SETUP.md)**.
Windows: `py -m venv .venv`, `.venv\Scripts\activate`, install Python (+ Strawberry Perl, etc. for those languages).

## Choosing the model: local, Claude, ChatGPT, Gemini or your own server
atun runs on any of these; the agent, tools, safety rules and documents are the same on all of them.

| Provider | Setup (checks the key against the provider, stores it owner-only) | Model (`ATUN_MODEL`) | Sees images |
|---|---|---|---|
| **Local** (Ollama) | nothing: the first run offers to load a model | `qwen3:14b`, `qwen3-coder:30b`, any Ollama model | Qwen-VL, Qwen 3.x, Gemma 3/4, LLaVA... |
| **Claude** (Anthropic) | `atun setup-provider claude` | `claude-sonnet-5-5` (default), `claude-opus-5-5`, `claude-haiku-5-5` | yes |
| **ChatGPT** (OpenAI) | `atun setup-provider openai` | `gpt-5` (default), `gpt-5-mini`, `gpt-4.1`, any id your account can use | yes |
| **Gemini** (Google) | `atun setup-provider gemini` | a pool of Flash-Lite models (free tier, paced and with local fallback) | yes |
| **DeepSeek** | `atun setup-provider deepseek` | `deepseek-flash` (default), `deepseek-v4-pro`; 1M-token context; switch with `/model`; thinking is off unless `/think on|low|high|max` or `ATUN_THINK=1` | `deepseek-flash` only |
| **Your atun server** | `atun setup-provider atun-model --url https://your-server` | what the server runs | yes |

In the terminal, **`/model`** lists every option (local models, Claude, ChatGPT, Gemini, your server) with where it runs and its limits; pick one by number or name
(`/model claude`, `/model gpt`, `/model local`, or any id: `/model claude:<id>`, `/model gpt:<id>`). Picking a cloud model without a key sets the key up first.
The startup menu offers the same choice. Each provider remembers its own model, so going back to local finds your local model again. `ATUN_PROVIDER` and
`ATUN_MODEL` in the environment or `.env` do the same without the menu (`.env.example` lists them). For ChatGPT, `OPENAI_BASE_URL` points at `api.openai.com` or at a
local OpenAI-compatible server (LM Studio, llama.cpp, vLLM), which needs no key.

DeepSeek processes and stores data in China, and its privacy policy allows training on your input (opt out by writing to privacy@deepseek.com): do not send it private or client code unless that is acceptable.

Claude, ChatGPT and Gemini send your prompts **and the file contents the agent reads** to the provider, and Claude and ChatGPT bill your account; use a local model or your own
server for private code. `atun doctor` checks the key of the provider in use, and a rejected key, an unknown model or a rate limit comes back with what to do about it.

## In the terminal
Ask in plain language. The agent explores the project, analyzes, proposes, edits (exact replacements),
runs tests/builds, reads the failures and debugs; it can ask you questions and use `aws`/`gcloud`/`bq`/`gsutil`/`kubectl`/`terraform`.

| Mode | Behaviour |
|---|---|
| `manual` (default) | asks before every edit (shows the diff) and every non-read-only command |
| `auto-edit` | edits apply automatically; risky commands still ask |
| `auto` | edits and local commands run freely; **cloud changes, secret reads and destructive commands ask**. In this mode one `[y]es` to a cloud/deploy question (`gcloud run deploy`, `aws ecs update-service`, `docker compose up`) is remembered for the session, so you are asked once and then you work. Deleting (`delete`, `terminate`, `destroy`, `purge`, `rm`), secret reads, `terraform apply`, `git push`, `rm -rf`, `sed -i` and system/global installs are asked **every time**, and an approval of a deploy never covers a delete under the same words |
| `/plan` | read-only: investigate and propose |

Commands: `/mode` `/plan` `/fix [cmd]` `/test` `/status` `/cd` `/reset` `/script <task>` `/lang` `/help` `/exit`.
Approvals are remembered per project. At a command prompt: `[y]es` once, `[s]ession`, `[a]lways in this project` (that kind of command: `pytest -q` also covers `pytest tests/`, `git commit` never covers `git push`), or `[p]rogram` (every `pytest ...`, `make ...`, `git ...`, `npm ...`; plain file utilities `touch mkdir cp mv chmod` are program-wide by default). `/approvals add pytest` pre-approves without waiting for a prompt; `/approvals` lists, `/approvals forget <x|all>` removes. For folders outside the project, one `[s]ession` or `[a]lways` answer covers every folder, reading and writing (credential locations stay blocked); `/revoke outside` ends it. With the `bwrap` jail it covers only the folder asked about.
They live in your own config (`~/.config/atun/approvals.json`, owner-only), never in the repo. Limits that no answer can change: interpreters, shells, wrappers (`python`, `bash`, `env`, `xargs`, `timeout`), network and cloud tools (`curl`, `aws`, `kubectl`, `docker`), scripts (`./deploy.sh`) and dangerous forms (`rm -rf`, `git push`, `chmod -R`, global installs) can never be approved program-wide; credential folders are never remembered; a locked managed policy ignores the memory. **Pipelines and lists** (`a | b`, `a && b`, `a; b`, `2>/dev/null`) are judged part by part: if every part is read-only (`ls | head`, `find … | head`, `grep … | wc -l`) it just runs; otherwise it asks, and `[a]lways` remembers each non-read-only part (a redirect to a log/output file or `/tmp`, `nohup … &` and leading `VAR=value` are understood and remembered with the command, so `cd app && FOO=1 nohup npm run dev > /tmp/dev.log 2>&1 &` is approved once; a redirect over another file such as `src/index.ts`, `$(…)`, backticks or a subshell is asked every time, and the prompt says so). `cd`, `sleep`, `--version`, `sed -n …` and `curl` to localhost never ask. A dangerous part (`sudo`, `curl … | sh`, `rm -rf /`) is blocked wherever it sits.
Read-only inspection (`aws ec2 describe-*`, `ecs list-*`, `git status`, `terraform plan`, ...) never asks. `sudo`, `rm -rf /` are always blocked.

Recommended models (all local): `qwen3:14b`, `qwen3-coder:30b` (set `ATUN_MODEL`); the 8B default works but is weaker at tool use.

## The terminal layout
On a real terminal atun fills the window like Claude Code: the conversation scrolls in the upper area (the terminal's own scrollback still works) and the input stays in a box at the bottom, with a footer showing the mode, the model and the folder, plus key hints (`Shift+Tab` mode, `Ctrl+D` exit). Messages you send stay in the conversation as `❯ ...`, and the box follows a window resize. `Ctrl+O` shows the last steps' output; `Ctrl+U` (or `/usage`) opens DeepSeek usage and balance, `Ctrl+U` again closes it. It is turned on only when stdin and stdout are terminals (at least 14 rows, not `TERM=dumb`, not Windows); everywhere else, and with `ATUN_UI=classic`, you get the plain inline prompt. The terminal is always restored on exit.

## Working while the agent works
In a real terminal the input box **stays usable while a task runs**; you never have to wait for it:
- **Type any time.** What you write is queued and passed to the agent before its next step (`↳ queued for the agent`). A short question about progress ("what are you doing?", "status", "how long?") is answered at once from its live activity record instead.
- **Its steps appear as they happen**, even while you type. The footer moves several times a second: `● working ⠹ 2m10s · ↑48k ↓3.9k · ~14 tok/s · writing`, where ↑ is what it has sent to the model, ↓ what the model has generated (counted live while the reply streams, `~` = estimate until the call ends) and the last part says *thinking*, *writing* or the command it runs.
- **Its messages are shown** as `› …` lines (what the model says next to each step), and `↳ the agent has read your message` confirms when your queued text actually reached it. Replies stream from local Ollama and from your atun server; `ATUN_STREAM=0` goes back to waiting for the whole reply.
- **Ctrl+O** shows what it has done so far (each step's details) and follows the rest of the task expanded; Ctrl+O again collapses. `/out N`, `/steps` and `/verbose` work too.
- **Its questions come to you** (run this command? edit this file?) right in the conversation, on top of what you were typing, which comes back after you answer.
- **Ctrl+C twice stops the agent** (not atun); what it did is kept and `/continue` resumes it. When nothing runs, Ctrl+C twice exits as before.
- `/tell <text>` still sends an instruction explicitly, `/stop` stops it, `/bg` leaves it running when you start something else.
- `ATUN_LIVE_INPUT=0` goes back to the earlier behavior: the prompt waits for the task and **Ctrl+C** opens a small menu where you can ask it things, steer it, leave it in the background (`/bg`) or stop it.

`/bg <task>` starts a **background agent** with its own conversation (read-only when you are in manual mode, otherwise with this session's permissions; it never asks you anything, whatever needs approval is refused). `/jobs`, `/job N` (its activity and answer), `/kill N`. When it finishes you are told, and your next message carries its result to the main agent. `/exit` stops every job first. Local note: all agents share the one local model, so they slow each other down.

**A troupe: named background agents you come back to.** `/bg --fork --name <name> <task>` starts a **named** background agent instead of an anonymous one: `--fork` hands it this conversation exactly as it stands (it does not need to be told again what you were just doing, and it never grows a second live copy of it — it gets its own copy, then goes its own way), and being named lets it actually ask for approval (an edit, a command) through the same prompt as the main conversation, instead of being refused outright. `/troupe` lists them (name, status, what they're doing); `/tell <name> <message>` talks to one by name — it steers a still-running member exactly like plain `/tell` steers the main turn, or, once it has finished, starts it again with everything it already learned. A plain `/bg <task>` (no `--fork`/`--name`) is unchanged: anonymous, cold-started, never asks, not listed in `/troupe`.

## Pictures in documents
`![Figure 1. caption](path.png)` embeds the picture in the DOCX, PDF and HTML **where it is written** (alt text becomes the caption; in a `::: frame` or a card it fits its box; a tall image is scaled to the page; an SVG is converted). The path may be relative to the project or the document, or absolute, in the project **or in any folder you allowed** (`/allow <dir>`, or "[a]lways" at the prompt). An image that cannot be embedded is never skipped silently: the DOCX gets a visible "[image not embedded: path]" note, `doc_write` answers with a WARNING that says why (missing, or outside the allowed folders and how to fix it), and the step line shows ⚠. The `diagram` tool draws PNGs even on a machine without `rsvg-convert` or Inkscape (it uses `cairosvg`, then Chromium). **Every node of an architecture diagram has an icon:** the official AWS icon when the node names a service (`S3`, `ElasticContainerService`, `ApiGateway`: CamelCase works), otherwise a tile in the same size and style with a clean glyph (browser, user, Docker/container, GPU chip, database, API, queue, storage, globe, AI, gear...), picked from the label if the model gives none. Groups nest (AWS Cloud > VPC > subnets), the main flow is numbered, edge labels never sit on each other, on an icon or on a group's title, and the `review` line the tool returns reports any that do. A diagram spec may be passed as a JSON string or as an object (local models often send an object; it used to be rejected).

## When something stops, hangs or fails
- **Long commands** (an `apt install` of TeX, `pip install`, `docker build`, a full `pytest`) show their latest output line next to the spinner while they run; the whole output stays on the step and expands with Ctrl+O / `/out N`. Installs and builds may run up to 30 minutes (test suites 15) before a timeout, and a timeout says to use `bg_start` instead. **Ctrl+C** kills the running command (and the shell with it), it never leaves it running or a package manager half-done.
- **Auto mode asks before changing the system's packages** (`apt`, `dnf`, `zypper`, `brew`, ... `install/remove/upgrade`); the dependency installer behind `atun setup` asks too and shows its output.
- **A turn that stops early** (Ctrl+C, a step/time limit, repeated failures, a model error, a crash, a closed terminal) keeps everything it did. The prompt says why, and **`/continue`** (or just typing `continue`) resumes it with the reason, the open to-do items and the failing checks; `/continue <what to change>` adds guidance. The session is checkpointed after every tool round, so after a crash or a lost SSH connection `atun -c` tells you the last turn did not finish and `/continue` picks it up. SIGHUP/SIGTERM save the session and leave cleanly.
- **`/restart`** starts the runtime over (fresh shell, model connection, tools and skills, model server checked) and keeps the conversation.
- **Verification** names the failing tests, does not run the project's test suite for changes in `docs/`, `examples/` or `scripts/`, and stops retrying when the same problem comes back (it says so, and `/continue` or `/fix` take over).

## Following up on a document (history and context)
Documents and diagrams made in a session are remembered with the file they were built from (`.atun/docsrc/<name>.md` for designed documents). Every later request carries that list, and it is kept through context trimming, `/compact` and saved sessions (`-c`, `-r`), so "make it better, add a front page" works on the same document: the model edits the source and regenerates each output with `doc_write(path='report.pdf', source='report.md', overwrite=true)` instead of retyping it. Old, huge tool-call arguments (a whole document sent earlier) are elided from what is sent to the model, since the text is in the file. Compaction always keeps your requests in order and the document list.

**Document looks.** Documents do not all look alike: pick a `template:` (`report`, `executive`, `proposal`, `memo`, `technical`, `paper`, `creative`, `runbook`; also the `template` argument of `doc_write`) and/or set any choice in the front matter. They combine freely and render the same in PDF, DOCX and HTML: `theme` (ocean forest sunset slate violet graphite midnight rose emerald corporate mono), `cover` (gradient band split minimal centered inline none; `inline` is a title block with no cover page), `cards` (soft outline filled flat minimal), `headings` (underline bar plain caps), `font` (sans serif classic modern), `tables` (striped lines grid), `density` (compact normal airy). Charts take `palette` (brand mono vivid pastel earth cool warm contrast gray; also document-wide) and `look` (clean minimal sharp bold); flow diagrams take `look` (rounded sharp pill outline). Unknown values are reported by `doc_write` and ignored. See `atun/tools/docstyle.py`.

Designed documents always get a **front page** (without front matter the first `# Heading` becomes the title, with today's date) and a **contents list** when they have five or more sections; `logo: path.png`, `toc: false` and `cover: false` are front-matter options. `doc_write` answers with WARNINGS for markup mistakes it would otherwise accept silently (unknown icon, missing image, a `:::` block never closed), natural icon names such as `tools`, `brain` or `security` map to real icons, and at the end of a turn the controller flags a document whose source changed after it was built and any answer that claims a file that does not exist.

## Expanding the steps
Tool steps are collapsed to one line each. **Ctrl+O** expands the last turn's steps in place (your typed text stays in the box); `/out` does the same, `/out 4` one step, `/out 3-7` a range, `/out all` everything, `/verbose` keeps them expanded. `/export html` saves the conversation as a web page where every step is a click-to-expand block (a mouse click inside the terminal is not used: capturing the mouse would break selecting and copying text).

## Setup and self-repair
`atun setup` checks everything the agent needs and installs what is missing, asking first: Python libraries (into atun's own environment), Chromium, `pandoc`, `git` (`--all` adds LibreOffice, graphviz, OCR, ImageMagick, ...; `--check` only lists; `-y` does not ask). `./install.sh` offers it at the end (`./install.sh --setup` does it without asking); `atun doctor --fix` runs it after the checks. System packages need root or passwordless sudo, otherwise the exact command is printed.
Tools install what they find missing, on demand: a script that fails with `ModuleNotFoundError` gets the library installed and runs again; PDF/browser tools install Chromium. In `auto` mode this happens without a prompt for well-known libraries (made-up package names always ask, plan mode never installs); `ATUN_AUTO_INSTALL=0|1` forces never/always.
When a tool crashes, the model receives the Python error with where it happened and what to try (simplify the input, or write a script with `run_code`); `doc_write` retries a failing layout without the cards/charts and says so, so the content is never lost.

## Local models: NVIDIA and AMD
`atun` detects the GPU. On **NVIDIA** it runs Ollama on CUDA with `qwen3-coder:30b` and a context sized to the VRAM (64K on a 32 GB card): `atun setup-model --pull`, then `atun`. On the **AMD iGPU** nothing changes (Vulkan, 16K, your saved model). Details, VRAM table and systemd settings: `docs/md/GPU.md`.

## Security testing and CVEs
`recon` (nmap, nikto, nuclei, gobuster, ffuf, whatweb, zap-baseline, testssl) scans a target you typed in your request; `exploit` (sqlmap, zap-active, nmap vuln scripts, nuclei) needs an authorized target. Only a fixed list of scanner flags is accepted. `sast_scan`, `secret_scan` and `dep_scan` (trivy, osv-scanner) read the project.
`cve` looks up CVE/GHSA ids (CVE Program, NVD, OSV, CISA KEV), pulls ids out of pages and scanner output, checks lock files and tracebacks, and reproduces a flaw in Docker (`repro/<id>/`): no network while the trigger runs, and it counts as reproduced only if the fixed version does not fail the same way. Audit and trace send package names and versions to api.osv.dev.
In `auto` mode none of this asks: a target you named (or confirmed before) is authorized, any other is skipped and reported. In other modes authorizing a new target asks you.

## Browser scraping and designed documents
`./install.sh --browser` adds Playwright + Chromium (`atun doctor` checks it). Three tools, all loaded on demand:

| Tool | What it does |
|---|---|
| `web` | search and static pages: DuckDuckGo, Google, GitHub, Stack Overflow, Hacker News (unchanged) |
| `browse` / `browse_save` | one-shot headless scraping: rendered text, links, CSS-selector extraction, the page's XHR/JSON API calls; save a page as pdf, png, html, md, json, csv or docx |
| `browser` | a **visible browser window** driven from the backend and kept open between calls: open, read, `elements` (numbered buttons/links/fields, then click/type/hover/select by `ref=N`), mouse `move`/`clickat` by pixel, `wait`, `download` (an image or link into the project), tabs (`tabs`/`tab`/`newtab`/`closetab`; links that open a new tab are followed), scroll, back, extract, screenshot. You can watch it and log in by hand. Headless when there is no display (`ATUN_BROWSER_HEADLESS=1` forces it) |

**Sites with robot checks (Google, etc.):** atun never solves or evades CAPTCHAs. `browser action=human` brings the window forward and waits while *you* solve it. To avoid most checks, use your own Chrome (see below). Cookie banners are accepted automatically on `open`.

**Your own dev server:** `localhost` / `127.0.0.1` pages open fine ("open localhost:3000 and check the upload page"); a page you opened there can load and download its own files. Your LAN, cloud metadata addresses and any public page reaching into localhost stay blocked. `ATUN_BROWSER_LOCAL=0` turns it off. When you mention a browser, Chrome or a URL, the browser tool is ready on the first step.

**Email, forms, applications:** `compose` opens a filled Gmail draft, `upload` attaches a file (a CV), `copy`/`paste` move text. Clicking a button that sends, submits, applies, posts, pays or deletes (Send, Easy Apply, Submit application, Buy...) always asks you yes/no first, in every mode, and is refused when nobody can be asked (one-shot `ask`, background jobs). atun does not scrape LinkedIn profiles or contact lists in bulk and does not mass-message.

Safeguards: every request the page makes (redirects and subresources too) must go to a public http(s) host; in an attached Chrome the request check covers atun's own tabs only, and a redirect or a popup's first request is hidden rather than stopped;
text that looks like an API key is never typed into a page; plan mode allows only the passive actions; page content is labelled untrusted.

`doc_write` designs `.pdf`, `.docx` and `.html` from Markdown plus front matter and `:::` blocks: cover page, running header/footer, contents,
cards, stats, callouts, frames, icons, eleven colour themes, and **charts and diagrams** drawn natively (bar, stacked, horizontal bar, line, area, pie, donut, and `A -> B -> C` flow diagrams) that can sit inside cards, grid columns and frames next to markdown tables. In DOCX they are embedded as pictures. Example: `docs/examples/report.md`. Without Chromium the PDF falls back to pandoc.

## Everyday browser use (examples)
With a display, `browser` picks the first of these that works and says which one it is using:

1. **Your running Chrome** (144 or later), with your logins. Switch on remote debugging once at `chrome://inspect/#remote-debugging` and click Allow when Chrome asks. atun works only in the tabs it opens: it does not list, filter or close yours. It can still open any site you are signed in to, and other programs on the computer can ask Chrome to connect while the switch is on. `ATUN_BROWSER_LIVE=0` never attaches.
2. **Your installed Chrome with atun's own profile** (`~/.config/atun/chrome-profile`): sign in once and it is remembered. The window closes when atun exits.
3. **The bundled Chromium** with a fresh private profile, also what runs headless.

Then just ask, in any language:

| Ask | What atun does |
|---|---|
| "search Google Images for a flower and download one" | opens Images, `images` lists the largest pictures, `download ref=N` saves the file into the project |
| "what does this page say / list the prices" | `open` + `read` / `extract selector=...`, or `browse` for one-shot scraping |
| "write an email to ana@x.com asking for the invoice" | `compose` opens a filled Gmail draft; **you** approve the Send click |
| "apply to this job with cv.pdf" | fills the form, `upload`s the CV, then asks you before pressing Apply / Submit |
| "copy the table on this page into that form" | `copy` the text, `paste` it into the field |
| a robot check appears | atun stops and says so; `human` waits while you solve it in the window |

Actions of `browser`: open, read, elements, links, extract, images, click, type, press, hover, move, clickat, select, wait, scroll, back, tabs, tab, newtab, closetab, download, upload, copy, paste, compose, cookies, human, screenshot, close. `ref=N` comes from `elements` / `images` and is renumbered whenever you call them again or the page changes.
Environment: `ATUN_BROWSER_LIVE=0` (never attach to your running Chrome), `ATUN_BROWSER_CDP=auto|<url>` (a Chrome with a debugging port), `ATUN_BROWSER_CDP_PORT` (default 9222), `ATUN_BROWSER_PROFILE=1` (persistent private Chromium profile), `ATUN_BROWSER_HEADLESS=1`.
Plain conversation needs no tools: greetings, general questions, math and writing are answered directly.

## Current code, not last year's

At the start of a session atun reads what the project really uses (installed versions from `node_modules`, `requires-python`, C/C++ or Perl files) and tells the model: the stack ("next 16.4.6, react 19.3.0..."), where the docs for those exact versions live (`node_modules/next/dist/docs`), and a short current-style card for each language found (modern JS/TS and React 19, Python, C/C++17-20, Perl 5.36). After edits the linters look for outdated code: Python gets ruff's modernizing rules (`UP`, `B`, `SIM`, `PTH`, `C4`, `RUF`) when the project has no ruff settings of its own; C/C++ gets `-Wpedantic -Wshadow`, cppcheck and (at the end of the turn) clang-tidy `bugprone`/`cert`/`modernize`/`performance`; Perl gets perlcritic. A project's own `.clang-tidy`, `.perlcriticrc` or ruff settings always win. Tools that are not installed are skipped: `atun setup --all` installs ruff, mypy, shellcheck, cppcheck, clang-tidy and perlcritic (asks first).

**`atun modernize [path]`** brings old code up to date with the tools' own safe fixes: a preview first (a diff, nothing written), then `atun modernize --apply` writes them (pyupgrade `X | None`, pathlib, simplifications, unused imports), runs the project's tests and, if they fail, tells you how to look at and drop the changes. Other languages list the linters' modernizing findings; nothing is rewritten blind. `node_modules`, `.venv`, `build` and similar folders are never touched.

## AWS, GCP, Azure and Terraform

Mention aws, gcloud, GCP, azure or terraform and the `cloud` tool is ready on the first step. It is read-only: `whoami` (which account / project / subscription / identity the CLIs really use, the first thing to check when something is denied), `tf` (`validate`, `plan`, `state`, `output`, `providers`, `workspace`), `logs` (a CloudWatch log group, a Cloud Logging filter, or an Azure resource group's Activity Log / a Log Analytics query), `plan` with `provider=azure` (`az deployment group what-if`, changes nothing) and `explain` (paste any error: cause and next command). Applying, destroying or deploying goes through `run_shell`, which asks first (`terraform apply`, `gcloud ... deploy`, `aws ... create/delete` are never automatic). `az` commands follow the same rule as the others: `show`/`list`/`what-if` run freely; `create`/`delete`/`update`/`login`, and anything that returns keys, tokens or secret values, ask first. When an `aws`, `gcloud`, `az` or `terraform` command fails, the output ends with a `[diagnosis]`: expired login, wrong identity, AccessDenied, API not enabled, state lock (with the safe way to unlock), Azure login expired / RBAC / unregistered provider / policy block / SKU quota, "already exists" (import it), needs `terraform init`, a plan that destroys resources, quotas, timeouts. Try: `atun ask "terraform plan in ./infra fails, find out why"`.

## Long answers: no reply cap on your own model
A reply from your atun server model has **no token cap**: it writes until it is done, so a long guide or file is not cut off halfway (it used to stop at 4,096 tokens, which dropped a half-written tool call and left nothing). What still ends a reply that never stops: the turn's time limit (`ATUN_TURN_TIMEOUT`, default one hour), Ollama's own repetition check, and Ctrl+C. Local Ollama on this machine keeps a generous 8,192-token cap, because filling its window crashed the local GPU runner; `ATUN_MAX_TOKENS=N` sets a cap for any model, and Gemini keeps its API limit. **The window matters more than any cap.** Prompt and reply share the server's context window (32,768 tokens by default, `ATUN_NUM_CTX` on the server, `ATUN_REMOTE_NUM_CTX` on the client). The client now budgets the conversation for that window (about 21k tokens of history, the rest left for a long reply); it used to budget 100,000, so Ollama silently dropped the oldest parts of the prompt and replies were cut off. For longer work raise both numbers to the same value (for example 65536) if `ollama ps` still says `100% GPU`. If a reply is cut off anyway, the loop says which cause it was (`[29,000 prompt + 3,700 reply tokens of a 32,768 window]`: the window was full, so older steps are trimmed; otherwise the length limit) and, when it was a long answer cut mid-sentence, asks the model to continue from where it stopped (the user gets the answer whole), or, for a file or document, to write in parts: `write_file(path, part 1)` then `write_file(path, next part, append=true)`.

## Which folder a relative path means
After the shell has moved (`cd front`), a bare `tests/x.ts` means that folder, but a path such as `front/tests/x.ts` (written from the project root) used to be buried in `front/front/tests/` while the tool said "edited". Now a relative path is read from the shell's folder unless it only lines up with the project root, in which case it goes there; any write that lands somewhere unexpected says where (`written to ...`).

## Spreadsheets
`doc_write` on an `.xlsx` builds a spreadsheet that looks made by a person. Values written as `12.5`, `30%`, `$1,200` or `2026-03-01` become real numbers, percentages, currency and dates (sortable, summable, formatted); ids like `007` stay text. Several sheets (`## Sheet: Name` between CSV blocks, or JSON `{"sheets": [...]}`), a styled header, filter or Excel table with banded rows, frozen header row, column widths, a `totals` row (`=SUM`), column `formats`, a `chart` (bar/column/line/pie) and print setup come from the same call. Cells starting with `=` are formulas. After writing, the file is reopened and (with LibreOffice installed) recalculated: `#REF!`, `#DIV/0!`, `#NAME?` or a reference to a missing sheet come back as warnings for the model to fix. `doc_read` shows formulas that have no stored result.

## Looking at images, and polite scraping
`image_read(path, question)` reads a screenshot, photo, scan or chart: its size, the text in it (OCR with tesseract; `atun doctor` checks it has language data, because without it OCR reads nothing) and, only when the active model can really see (Gemini, a `*-vl`/vision/llava model, or `ATUN_VISION=1`), a description or the answer to your question. A text-only model is never handed an image, because it would invent what is in it. What comes out of an image is marked untrusted, like web text. Page reads by the `web` tool check the site's `robots.txt` first (a disallowed page is refused and the model is told to use another source or ask you; `ATUN_IGNORE_ROBOTS=1` is your override) and keep at least a second between requests to one host (more when the site sets a `Crawl-delay`).

## MCP servers and the network server
`atun mcp add NAME -- COMMAND ARGS` (or `--url https://...`) lets atun use tools from other programs (Gmail, GitHub, Calendar, Linear, databases): `atun mcp list` shows them; tools that send, delete or pay always ask you first, and a project's own `.atun/mcp.json` is ignored until `atun mcp trust`. To run atun as a private service on the GPU server (EC2 with the Qwen model), see `server/README.md` (the Docker server is in the git repository, not in the PyPI package). In short: `cd /atun/atun-code/server && docker compose up -d --build` builds, downloads the model once into `/atun/models` and starts Ollama plus the authenticated API behind the host nginx; then `docker compose exec atun atun token create me` creates your login. On your PC pick **Atun model** in atun's startup model menu (or `atun setup-provider atun-model --url https://your-server`), paste the token, and the model runs on the server. Afterwards `atun server status|logs -f|down|token ...` (or `atun serve --docker -d`) manages it.

## Developer entry points
Checks: `.venv/bin/ruff check . && .venv/bin/mypy atun && .venv/bin/pytest -q` (the gate CI runs) · `atun doctor`. Documentation (`docs/md/`): `SETUP.md` (install, choosing the model, local Ollama, API keys, your own server and its users), `SECURITY.md` (what is protected, post-quantum TLS, limits), `SKILLS.md` (creating skills), `GPU.md` (NVIDIA / AMD), `ARCHITECTURE.md`, `DEPLOYMENT_PROPOSAL.md`.

## Layout
`config.py` · `code/` (languages, repo map, errors, instructions) · `security/` (policy, hooks, gate, redact, audit, sandbox) · `runtime/` (session, processes) ·
`llm/` (factory, Ollama bootstrap) · `tools/` (files, search, shell, background, planning) · `core/` (agent, fixloop, build, script) · `ui/` · `server/` · `cli/` (main, doctor).

## Safety
The sandbox bounds time, memory, output and process count (Linux), optionally network
(`ATUN_NO_NETWORK=true`). It is **not** a security boundary; don't run untrusted prompts' output blindly.

## License
atun is open source under the **Apache License 2.0** (see `LICENSE` and `NOTICE`): use it, change it and ship it, including commercially, keeping the notices. It comes
with no warranty. Models and third-party tools it runs on keep their own licenses (`NOTICE` lists the ones to know about). Contributions are accepted under the same license.
