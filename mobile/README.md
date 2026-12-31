# atun mobile (Android)

A thin Android client for an atun server. The phone holds no Python and no tools: it sends a turn to
`atun serve --http` and shows the answer. Everything atun can do (read/write files, run code, docs, web,
git) runs on the server, where those tools actually work.

## Server side

```bash
# on the machine that will run the agent (EC2 box, home server, VPS)
atun serve --http --root /srv/atun-workspace          # ATUN_REMOTE_ROOT = the folder the app may touch
atun tokens create phone --scope read                 # read-only: the agent may look, not edit
atun tokens create phone-edit --scope exec            # exec: may edit files and run code (needs ATUN_REMOTE_EXEC=1)
```

Put TLS in front (the repo ships `server/Caddyfile`); the server refuses requests the proxy did not mark
`X-Forwarded-Proto: https` unless `ATUN_REQUIRE_HTTPS=0`. `GET /healthz` answers `ok`.

## App side

1. Open `mobile/` in Android Studio (or `./gradlew :app:assembleDebug`).
2. Settings: server URL (`https://your-host`), the token from `atun tokens create`, and the project folder
   name under `ATUN_REMOTE_ROOT`.
3. Type a task. The reply comes back from `project_agent`; the session id is saved so the next turn
   continues the same conversation.

## What is wired today

- `data/AtunClient.kt` — JSON-RPC `tools/call` to `<base>/mcp` with `Authorization: Bearer <token>`;
  `ask()` (project_agent), `cancel()` (cancel_run), `steer()` (steer_run), `health()` (/healthz).
- `data/Settings.kt` — DataStore-backed server URL, token, project, session.
- `ui/ChatViewModel.kt` — one turn at a time, error surface, session persistence.
- `ui/AtunApp.kt` — chat list, composer, settings screen.

## Not done yet

- Streaming tokens (the server's `project_agent` returns the whole answer; streaming needs an SSE
  endpoint on the server or the `/ollama` proxy).
- Tool-call cards, todo list, diff view, file browser.
- Direct cloud-provider chat (Gemini/DeepSeek/OpenAI/Anthropic) without a server.
- Release signing, ProGuard rules, CI.
