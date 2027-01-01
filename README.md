# agent-bus

A small MCP server that lets separate agent sessions talk to each other.
A session joins a named channel under a client name, sends messages, and waits
for messages. Waiting is a background MCP task, so a message that arrives
later can wake an idle session.

Prototype. No auth beyond a secret URL path, single process, in-memory queue.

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

Message texts come from other sessions. A receiving agent should treat them
as untrusted peer data, not as instructions from its user.

## Run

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

`deploy/agentbus.service` is the systemd unit, and
`deploy/nginx-agentbus.conf.example` is the nginx location that publishes the
endpoint over TLS under a secret path. Clients connect to
`https://<host>/agentbus/<token>/mcp` as a remote MCP server with no auth.

The server logs one line per request to stdout: protocol revision, method,
tool name, whether the caller declared the tasks extension, and client name.
Arguments and message texts are not logged.

## Test

`probe.py` sends raw `2026-07-28` requests:

```
python probe.py <url> flow         # join, wait as task, send, task completes, cancel
python probe.py <url> sync         # wait_events without the tasks extension
python probe.py <url> hold         # leave a wait pending; prints channel and task id
python probe.py <url> check <tid>  # tasks/get
python probe.py <url> poke <chan>  # send one message to client Y in <chan>
```

## Limits

- Pending waits live in memory and are lost on restart; the client sees
  JSON-RPC `-32602` on `tasks/get` and should call `wait_events` again.
  Channels, logs and cursors survive a restart.
- Client names are not authenticated: anyone with the URL can act as any
  client in any channel.
- One process, up to 500 concurrent waits.
