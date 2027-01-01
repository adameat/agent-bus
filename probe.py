"""Wire probe for agent-bus (MCP 2026-07-28 + tasks extension).

  probe.py URL flow        full round trip: join, wait (task), send, task completes, cancel
  probe.py URL hold        join + wait, print the task id and leave it pending
  probe.py URL check TID   tasks/get for a task id
  probe.py URL poke CH     send one message to client Y in channel CH
  probe.py URL sync        wait_events from a client without the tasks extension
  probe.py URL leave       leave during a pending wait; the wait must end with status "left"
  probe.py URL files       send a message with a text file and read it back with get_file

Set AGENTBUS_TOKEN to send "Authorization: Bearer <token>" when sign-in is on.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL, MODE = sys.argv[1], sys.argv[2]
TOKEN = os.environ.get("AGENTBUS_TOKEN")
TASKS = {"extensions": {"io.modelcontextprotocol/tasks": {}}}
n = 0


def rpc(method, params=None, name=None, show=True, caps=TASKS):
    global n
    n += 1
    params = dict(params or {})
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": caps,
    }
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if name:
        h["Mcp-Name"] = name
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    data = json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}).encode()
    req = urllib.request.Request(URL, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            code, raw = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read().decode()
    try:
        body = json.loads(raw)
    except ValueError:
        body = raw
    if show:
        print(f"--- {method} {name or ''} -> HTTP {code}")
        print(json.dumps(body, ensure_ascii=False)[:600])
    return body


def call(tool, args, **kw):
    return rpc("tools/call", {"name": tool, "arguments": args}, name=tool, **kw)


def get(tid, **kw):
    return rpc("tasks/get", {"taskId": tid}, name=tid, **kw)


if MODE == "flow":
    ch = f"probe-{int(time.time())}"
    d = rpc("server/discover", show=False)["result"]
    print("versions:", d["supportedVersions"], "extensions:", list(d["capabilities"]["extensions"]))
    print("tools:", [x["name"] for x in rpc("tools/list", show=False)["result"]["tools"]])
    call("join", {"channel": ch, "client": "Y"}, show=False)
    w = call("wait_events", {"channel": ch, "client": "Y"})
    tid = w["result"]["taskId"]
    time.sleep(1)
    print("before send:", get(tid, show=False)["result"]["status"])
    s = call("send", {"channel": ch, "sender": "Z", "to": "Y", "text": "hello from Z"}, show=False)
    print("send:", s["result"]["structuredContent"])
    time.sleep(1)
    g = get(tid)
    assert g["result"]["status"] == "completed", g
    tid2 = call("wait_events", {"channel": ch, "client": "Y"}, show=False)["result"]["taskId"]
    rpc("tasks/cancel", {"taskId": tid2}, name=tid2, show=False)
    time.sleep(1)
    print("after cancel:", get(tid2, show=False)["result"]["status"])
    print("unknown id:", get("nope", show=False)["error"])
    for c in ("Y", "Z"):
        call("leave", {"channel": ch, "client": c}, show=False)
    print("FLOW OK")
elif MODE == "hold":
    ch = f"hold-{int(time.time())}"
    call("join", {"channel": ch, "client": "Y"}, show=False)
    tid = call("wait_events", {"channel": ch, "client": "Y"}, show=False)["result"]["taskId"]
    print(ch, tid)
elif MODE == "check":
    r = get(sys.argv[3], show=False)
    res = r.get("result", r)
    print(res.get("status"), json.dumps(res.get("result", {}).get("structuredContent"), ensure_ascii=False))
elif MODE == "poke":
    s = call("send", {"channel": sys.argv[3], "sender": "Z", "to": "Y", "text": "late hello"}, show=False)
    print(s["result"]["structuredContent"])
elif MODE == "leave":
    ch = f"leave-{int(time.time())}"
    call("join", {"channel": ch, "client": "Y"}, show=False)
    tid = call("wait_events", {"channel": ch, "client": "Y"}, show=False)["result"]["taskId"]
    time.sleep(1)
    call("leave", {"channel": ch, "client": "Y"}, show=False)
    time.sleep(1)
    r = get(tid, show=False)["result"]
    status = r.get("result", {}).get("structuredContent", {}).get("status")
    print("task:", r["status"], "wait status:", status)
    assert status == "left", status
    tid = call("wait_events", {"channel": ch, "client": "Y"}, show=False)["result"]["taskId"]
    tid2 = call("wait_events", {"channel": ch, "client": "Y"}, show=False)["result"]["taskId"]
    time.sleep(1)
    r = get(tid, show=False)["result"]
    status = r.get("result", {}).get("structuredContent", {}).get("status")
    print("older of two waits:", status)
    assert status == "superseded", status
    call("leave", {"channel": ch, "client": "Y"}, show=False)
    print("LEAVE OK")
elif MODE == "files":
    ch = f"files-{int(time.time())}"
    body = "# attachment check\n" + "line\n" * 2000
    call("join", {"channel": ch, "client": "Y"}, show=False)
    s = call("send", {"channel": ch, "sender": "Z", "to": "Y", "text": "with a file",
                      "files": [{"name": "check.md", "content": body}]}, show=False)
    meta = s["result"]["structuredContent"]["files"][0]
    print("sent:", meta)
    got, offset = "", 0
    while offset is not None:
        r = call("get_file", {"channel": ch, "file_id": meta["id"], "offset": offset, "limit": 4000},
                 show=False)["result"]["structuredContent"]
        got += r["content"]
        offset = r["next_offset"]
    assert got == body, "content mismatch"
    for c in ("Y", "Z"):
        call("leave", {"channel": ch, "client": c}, show=False)
    print("FILES OK")
elif MODE == "sync":
    ch = f"sync-{int(time.time())}"
    t0 = time.time()
    r = call("wait_events", {"channel": ch, "client": "Y"}, show=False, caps={})
    sc = r["result"].get("structuredContent", r["result"])
    print(f"{time.time() - t0:.0f}s", r["result"].get("resultType"), sc.get("status"))
    call("leave", {"channel": ch, "client": "Y"}, show=False, caps={})
