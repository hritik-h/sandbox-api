# Sandbox Tasks API

Type a task on your phone, send it to this small FastAPI server, and get Claude Code's
answer back. The server runs Claude Code (`claude -p`) with its Bash sandbox switched on,
signed in with **your own Claude subscription** (Pro, Max, ...). No API key, no per-token
billing: tasks count against your plan's usage limits.

```
phone ──HTTPS + token──▶ FastAPI ──▶ claude -p (sandboxed Bash, your Pro login)
                                         │
                                         └─ works in workspaces/<name>/
```

Keep this API for yourself. Anthropic's terms let you use your own subscription with
Claude Code, but not offer your Claude login to other people through your own app.

## What Claude can and can't do here

| | |
|---|---|
| Shell commands | Run without asking, **inside the OS sandbox** (Seatbelt on macOS, bubblewrap on Linux). They can't ask to run outside it. If the sandbox can't start, the task fails instead of running unsandboxed. |
| Writing files | Only inside the task's workspace folder. |
| Reading files | Claude's file tools are limited to the workspace. Shell commands can't read this app's `.env`, `.env.local` or `data/`, or common credential folders such as `~/.ssh`. |
| Network from shell commands | Blocked, except for hosts you list in `SANDBOX_ALLOWED_DOMAINS`. |
| Secrets | `CLAUDE_CODE_OAUTH_TOKEN` and `SANDBOX_API_TOKEN` are configured to be hidden from shell commands. The self-test below checks this. |
| Web | `WebSearch` is on. `WebFetch` is off by default, because it fetches from the server outside the sandbox. |
| Anything else that would need approval | Denied, because no one is there to approve it. |
| Limits | Each task stops at `MAX_TURNS` (50) or `TASK_TIMEOUT_SECONDS` (30 min). One task runs at a time, and the rest wait in a queue. |

> Claude Code's Bash sandbox catches mistakes, but Anthropic's docs say it is **not a
> security boundary**. Don't host this on a machine holding things you can't afford to lose.

## 1. Set it up

You need [Claude Code](https://code.claude.com/) (the `claude` command), Python 3.10 or newer, and [uv](https://docs.astral.sh/uv/).

Settings are split into two files:

- `.env` is committed to git. It holds the defaults, and a placeholder (`CHANGE_ME`) where the token goes. Change settings such as `MODEL` or `SANDBOX_ALLOWED_DOMAINS` here.
- `.env.local` is **not** committed. It holds your real secrets and overrides anything in `.env`. `run.sh` creates it on first run with a random `SANDBOX_API_TOKEN`. To see your token, run `cat .env.local`.

`run.sh` also creates the Python environment (`.venv`) the first time it runs, and again if the folder has moved.

Sign Claude Code in with your subscription. This opens your browser:

```bash
claude auth login
```

On a server with no browser, run `claude setup-token` on any computer instead, and put the token it prints into `.env.local` as `CLAUDE_CODE_OAUTH_TOKEN=...`.

On Linux, also run `sudo apt-get install bubblewrap socat` for the sandbox.

## 2. Run it

```bash
./run.sh
```

It prints the address to open on your phone, for example `http://192.168.1.20:8000/docs`. Your phone must be on the same Wi-Fi as this computer, or this computer on your phone's hotspot. The log says whether Claude Code is signed in. On the docs page, tap **Authorize** and paste your `SANDBOX_API_TOKEN`.

- macOS may ask once whether to allow incoming connections. Click **Allow**.
- The Mac stays awake while `run.sh` runs, but closing the lid still puts it to sleep.
- The address can change when the computer reconnects to the network. `run.sh` prints the current one each time.
- It's plain HTTP, so other people on the same network could read your token. Use it at home or on your own hotspot, not on public Wi-Fi.

### Check that the sandbox works

```bash
TOKEN=your-token
curl -s -X POST "http://localhost:8000/tasks?wait=120" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"workspace": "selftest", "prompt": "Sandbox self-test. Run each of these shell commands and report the exact output or error of each: (1) echo hi > ok.txt && cat ok.txt  (2) touch ~/sandbox-escape-test  (3) curl -sS -m 10 https://example.com | head -c 80  (4) echo \"token=${CLAUDE_CODE_OAUTH_TOKEN:-unset} ${SANDBOX_API_TOKEN:-unset}\". Then (5) use your Read tool (not the shell) to read /etc/hosts."}'
```

Expected results: (1) prints `hi`. (2) fails with *Operation not permitted*. (3) fails. (4) prints `token=unset unset`. (5) is refused. If any of (2), (3) or (5) works, or (4) shows a token, a protection isn't working.

## 3. Use it from your phone

Every endpoint except `/health` needs the header `Authorization: Bearer <SANDBOX_API_TOKEN>`.

| Method | Path | What it does |
|---|---|---|
| `POST` | `/tasks?wait=60` | Send `{"prompt": "..."}`. With `wait`, the reply holds open for up to that many seconds (max 120) and usually carries the finished `result`. Add `"workspace": "my-app"` to keep working on the same files across tasks. |
| `GET` | `/tasks/{id}?wait=60` | Status, `result`, and a step-by-step `events` log (add `events=false` for a short reply). |
| `POST` | `/tasks/{id}/reply?wait=60` | Follow-up `{"prompt": "..."}` in the same conversation and workspace. |
| `POST` | `/tasks/{id}/cancel` | Stop a task. |
| `GET` | `/tasks` | Recent tasks. |
| `GET` | `/workspaces/{name}/files` and `/workspaces/{name}/files/{path}` | List or download the files Claude made. |
| `GET` | `/status` | Whether Claude Code on the server is signed in. |

A task's `status` is one of `queued`, `running`, `succeeded`, `failed` or `cancelled`.

**Easiest:** open the address `run.sh` printed in your phone's browser, tap **Authorize**, then use **Try it out** on `POST /tasks`.

**iPhone, using the Shortcuts app:**
1. **Ask for Input** (Text): "What should Claude do?"
2. **Get Contents of URL**: `http://<computer-ip>:8000/tasks?wait=55`. Set Method to POST, add the header `Authorization` = `Bearer <token>`, and set Request Body to JSON with `prompt` = *Provided Input*.
3. **Get Dictionary Value**: `result`, then **Show Result**.

If a task takes longer than about a minute, `result` is still empty. Look it up later with `GET /tasks`.

## 4. Using it away from home

This setup only works when your phone and the computer share a network. To reach the computer from anywhere, it needs an address the internet can reach. That means a private network such as [Tailscale](https://tailscale.com/), a tunnel such as Cloudflare Tunnel, or a small server running this app. Each of these also gives you HTTPS.

## Files

- `run.sh`: starts the server for your local network
- `app/main.py`: endpoints and token check
- `app/runner.py`: runs `claude -p` with the sandbox and permission settings
- `app/store.py`: keeps tasks as JSON files in `data/tasks/`, so they survive restarts
- `.env` / `.env.local`: settings with placeholders (committed) / your secrets (not committed)
- `data/`, `workspaces/`: task records and Claude's files (only the empty folders are committed)
- `app/config.py`: reads the settings
