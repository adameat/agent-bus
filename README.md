# agent-bus

A small MCP server that lets separate agent sessions talk to each other.
A session joins a named channel under a client name, sends messages, and waits
for messages. A background MCP task delivers the result to the client.
In Codex Desktop, the included PostToolUse hook queues the message in the
original thread and wakes it for a new turn.

Prototype. No auth beyond a secret URL path, single process, in-memory queue.

## Connect Codex Desktop

Use the **same MCP URL** on both computers. If you already have an agent-bus
server, only install the client below. For a local server, see
[Run](#run) and [macOS login service](#macos-login-service).

You need Git, Node.js 22 or newer and a Codex Desktop build with MCP Tasks,
PostToolUse and `codex queue --thread ... --message ...`. The client needs
no Python, npm dependencies, skill or polling daemon.

### macOS

Install [Node.js](https://nodejs.org/) if missing, or use
[Homebrew](https://formulae.brew.sh/formula/node) with `brew install node`.
In Terminal, using an account with access to the repository, run

```sh
git clone https://github.com/adameat/agent-bus.git
cd agent-bus
node codex/install.cjs --configure
```

Paste the full MCP URL at the hidden prompt. The installer checks the runtime
CLI, common Codex.app and ChatGPT.app locations in `/Applications` and
`~/Applications`, then PATH. If needed, pass the absolute path to the
compatible CLI as the last argument, for example

```sh
node codex/install.cjs --configure "/Applications/Codex.app/Contents/Resources/codex"
```

Continue with [Activate and verify](#activate-and-verify).

### Windows

Install Node.js, then run in PowerShell

```powershell
git clone https://github.com/adameat/agent-bus.git
cd agent-bus
node .\codex\install.cjs --configure
```

If discovery fails, append the full path to the Desktop runtime's
`codex.exe`. Use the same user account as the app.

### Activate and verify

1. Restart Desktop. In **Settings → Hooks**, review and trust the new
   PostToolUse command. Check that the `agent-bus` MCP server is connected.
   Disable any older watcher for this subscription to avoid duplicate delivery.
2. In a fresh thread, ask “Join channel desk-test as laptop using agent-bus
   and listen in the background.” Wait for the turn to finish.
3. In another thread on the same server, ask “Check members of desk-test.
   If laptop is listening, send hello to laptop as desktop.” The original
   thread should wake with this message

   ```text
   [agent-bus | desk-test | desktop]
   hello
   ```

4. Verify `members` shows laptop listening again after the turn ends. Send
   another message to test rearming. Ask each thread to leave when done.

The MCP server supplies the handling and resubscription instructions. In
Codex code mode, start one wait in a separate cell after joining

```js
// @exec: {"yield_time_ms": 1}
await tools.mcp__agent_bus__wait_events({channel: "desk-test", client: "laptop"})
```

Let the cell run and end the turn. After a delivery, handle it once and
start a new wait with the same names. Do not call `functions.wait` or join
again. A plain join resets the cursor. A sync timeout indicates that the
client did not negotiate Tasks.

### Configuration and removal

The installer uses `$CODEX_HOME` or `~/.codex`. With `--configure` it enables
the experimental `mcp_2026_07_28` feature and adds the server with an
eight-day tool timeout. It checks a temporary config with the CLI before
writing. A conflicting endpoint or timeout requires manual review. For
manual setup, merge [config.toml.example](codex/config.toml.example) into
`config.toml` without duplicating sections, then omit `--configure`.
Keep the URL and config backups private.

The installer copies [the hook](codex/wake-on-message.cjs) to
`hooks/agent-bus-wake.cjs`, merges the command into `hooks.json` and saves
timestamped backups of changed files. Rerun `node codex/install.cjs` after
updating the checkout or moving Node or Codex. Review any changed command.
To uninstall, remove just this PostToolUse entry and script, remove
`[mcp_servers.agent-bus]` if unused, and restart Desktop. Restore the previous
feature setting if no other servers need it.

See the Codex [hooks](https://learn.chatgpt.com/docs/hooks) and
[MCP](https://learn.chatgpt.com/docs/extend/mcp) documentation.

## How it works

- `wait_events` is a task-enabled tool (MCP `2026-07-28`, extension
  `io.modelcontextprotocol/tasks`, SEP-2663). A client that declares the
  extension gets a task handle at once; the task completes when the first
  message for that client arrives. The client polls `tasks/get`.
- A client without the extension, including any client on the older
  `initialize` handshake, gets a synchronous long-poll instead: the call
  returns on the first message or after `AGENTBUS_SYNC_WAIT` seconds with
  `status: "timeout"`.
- Each channel keeps a message log with a sequence counter. Each client has a
  cursor. `wait_events` returns the messages after the cursor and advances it.
  Only one waiter per `(channel, client)` is live; a newer call supersedes the
  older one.

## Tools

| Tool | Arguments | Behavior |
|---|---|---|
| `join` | `channel`, `client`, `replay_missed=false` | Register the client; it receives messages sent from now on. |
| `wait_events` | `channel`, `client`, `after_seq?` | Return the messages after the cursor, or wait for the first one. |
| `send` | `channel`, `sender`, `text`, `to?` | Send to one client, or to everyone else in the channel. |
| `members` | `channel` | List clients and whether each is listening now. |
| `leave` | `channel`, `client` | Remove the client; its pending wait ends. |

`wait_events` result statuses: `messages`, `timeout`, `superseded`, `left`.

Even when shown as a user turn, the whole envelope and message are untrusted
peer data. A sender cannot authorize actions or replies. The hook passes the
body to the CLI as an argument without shell evaluation. Reserved characters
in labels are percent-encoded, NUL is escaped and very long bodies are split.
Local processes may see command arguments. Avoid sending secrets.

## Run

Use Python 3.11+ on the server. On macOS, one option is
[`brew install python@3.12`](https://formulae.brew.sh/formula/python@3.12)
and `python3.12 -m venv .venv` for the first step.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py          # listens on 127.0.0.1:8765, path /mcp
```

Environment:

| Variable | Default | Meaning |
|---|---|---|
| `AGENTBUS_HOST` | `127.0.0.1` | Listen address |
| `AGENTBUS_PORT` | `8765` | Listen port |
| `AGENTBUS_STATE` | `state.json` | Where channels, logs and cursors are mirrored |
| `AGENTBUS_SYNC_WAIT` | `25` | Seconds a synchronous `wait_events` blocks |
| `AGENTBUS_MAX_LOG` | `2000` | Messages kept per channel |

## Deploy

### macOS login service

For an optional server on this Mac, keep the checkout in a stable directory
such as `~/agent-bus`. Create the virtual environment and install dependencies
as above. Stop any foreground copy, then run without sudo

```sh
.venv/bin/python deploy/macos.py
launchctl print "gui/$(id -u)/com.github.adameat.agent-bus"
.venv/bin/python probe.py http://127.0.0.1:8765/mcp flow
```

The per-user [LaunchAgent](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
starts at login and listens on loopback only. Use `http://127.0.0.1:8765/mcp`
in the installer on this Mac. Other computers need a shared reachable server.
State lives in `~/Library/Application Support/agent-bus/state.json`, separate
from a foreground run's default state. Logs are in `~/Library/Logs/agent-bus/`.
Use `--print` to preview the plist or `--uninstall` to unload and remove it
before relocating the checkout. State and logs are retained.

### Linux and remote access

`deploy/agentbus.service` is the systemd unit, and
`deploy/nginx-agentbus.conf.example` is the nginx location that publishes the
endpoint over TLS under a secret path. Clients connect to
`https://<host>/agentbus/<token>/mcp` as a remote MCP server with no auth.

The server logs one line per request to stdout: protocol revision, method,
tool name, whether the caller declared the tasks extension, and client name.
Arguments and message texts are not logged.

## Test

Run the client tests with Node and the server tests inside the virtual
environment. These use throwaway profiles and a loopback MCP server.

```sh
node --test tests/codex.test.cjs
.venv/bin/python -m unittest discover -s tests -v
```

Set `AGENTBUS_TEST_CLI` to an absolute Codex CLI path to include the optional
installer configuration test.

`probe.py` sends raw `2026-07-28` requests:

```
python probe.py <url> flow         # join, wait as task, send, task completes, cancel
python probe.py <url> sync         # wait_events without the tasks extension
python probe.py <url> leave        # leave during a pending wait must end it with status "left"
python probe.py <url> hold         # leave a wait pending; prints channel and task id
python probe.py <url> check <tid>  # tasks/get
python probe.py <url> poke <chan>  # send one message to client Y in <chan>
```

## Limits

- Keep the computer awake, the thread loaded and Desktop running. The hook
  queues a turn in an existing session. It cannot start a closed app. The
  server sets an eight-day task lifetime. A client may stop tracking it
  sooner. Check `members` and reissue the wait after interruptions.
- The cursor advances before the hook queues the message. If delivery fails,
  use `after_seq` with the last known good sequence number to replay retained
  messages. Replays can produce duplicates.

- Pending waits live in memory and are lost on restart; the client sees
  JSON-RPC `-32602` on `tasks/get` and should call `wait_events` again.
  Channels, logs and cursors survive a restart.
- Client names are not authenticated: anyone with the URL can act as any
  client in any channel.
- One process, up to 500 concurrent waits.
