# Relay: send tasks to Dot and other agents

The relay carries tasks from senders (Foreman runs) to receivers (an agent such as a ChatGPT Dot
chat running `foreman watch dot`) and streams their output back. It is a personal service: the
relay, its senders and its receivers belong to one owner, who shares one credential among them.

## Three one-liners

| What | Command | Or tell an agent with the Foreman skill |
| --- | --- | --- |
| Install the relay on a server | `foreman relay deploy p2` (ssh alias, `user@host`, `host:port`, `user@host:port`) | 帮我把中继安装到 p2 / install the relay on root@1.2.3.4:22 |
| Bind a DNS name / port | `foreman relay deploy p2 --url http://relay.example.com:8080` | 中继绑定 relay.example.com:8080 |
| Connect a sender | `foreman relay connect CREDENTIAL` | 以发送端接入 CREDENTIAL |
| Connect a receiver and keep receiving | `foreman relay connect CREDENTIAL dot work` | 订阅 CREDENTIAL 作为 dot 账号 work |

`deploy` prints the credential and these lines ready to paste, including a variant for a machine
that has only `python3` (it downloads the Foreman bundle the relay serves, checks it against the
SHA-256 written in the line, installs `cryptography` with `pip --user` only if missing, and runs
the same `connect`; it writes only under `~/.local/share/foreman-app*` and your user site-packages).
On the machine that ran `deploy` the credential is already saved under the host's name, so the
sender works at once and the short name works everywhere a credential does:
`foreman relay connect p2 dot work`, 订阅 p2 作为 dot 账号 work.

`foreman relay credential --host p2` prints the credential and lines again. `foreman relay rotate
p2` replaces the relay's keys (the old credential stops working) and prints the new credential;
keys change only then — redeploying, updating or restarting keeps them.

## Deploying

`foreman relay deploy HOST [--url http://NAME:PORT] [--port PORT] [--name NAME]` over ssh:

- `--url` is the address clients use and the credential carries, e.g. a DNS name bound to the host
  (`--url http://relay.example.com:8080`); the relay listens on its port unless `--port` says
  otherwise. Without `--url` the credential carries the ssh address and `relay.port` (18765).
  A later deploy without `--url`/`--port` keeps the URL and port the host already serves;
  a new URL changes the credential string but not the keys;

- copies Foreman to `~/foreman-relay/foreman` on the host (`relay.remote_dir`), with its state in
  `~/foreman-relay/home` (keys, task store; owner-only, never overwritten by a redeploy);
- uses the host's `python3` (3.9+) when it has `cryptography`, else creates `~/foreman-relay/venv`
  and installs it there; no system packages, no firewall changes;
- refuses a port another program listens on; writes and enables only `foreman-relay.service`
  (runs as the ssh user, restarts on failure) and restarts only that unit; needs root or
  passwordless sudo for the unit;
- waits until the relay answers from this machine and prints the credential.

The relay logs one line per request to the journal: source address, operation, status, time taken,
the first 8 characters of the client ID and the task ID; never task text, answers or keys. Requests that
do not decrypt and connections refused because every request thread is busy are logged too. Read them
with `journalctl -u foreman-relay` on the host.

Running it again updates the code and restarts only that unit. The relay listens on plain HTTP
(`relay.port`, default 18765, `relay.bind` default 0.0.0.0); it needs no certificate.

## Security

All protection is in the message, from published standards:

- Each request is an Oblivious HTTP request (RFC 9458) to `POST /.well-known/ohttp-gateway`,
  encrypted with HPKE (RFC 9180) base mode, DHKEM(X25519, HKDF-SHA256), HKDF-SHA256,
  ChaCha20-Poly1305 (AES-128-GCM is accepted as well; RFC 9458's worked example uses it). The
  reply is an OHTTP encapsulated response, readable only by the requester. A request that does not
  decrypt gets a bare 400.
- Inside is a Binary HTTP request (RFC 9292, known length) with a JSON body, signed per RFC 9421
  with the shared Ed25519 key: `Signature-Input: sig1=("@method" "@path" "content-digest");created=T;nonce="N";keyid="K";alg="ed25519"`,
  `Content-Digest: sha-256=:...:` (RFC 9530) over the body. The relay accepts a signature while
  |server time − created| ≤ 15 minutes and remembers nonces in memory for 30 minutes (at most
  100,000; when full of live nonces it refuses new requests with 503 instead of forgetting one).
  Nonces are never written to disk.
- The credential is base64url: version byte, the 32-byte Ed25519 seed, the relay's OHTTP key
  configuration and its URL. Anyone holding it can send and receive tasks: keep it private. It is
  stored owner-only in `<config>/relay/relays.json`; the relay's keys are in
  `<relay home>/config/relay-server/keys.json` (owner-only).
- Each client sends a random client ID inside the signed body. The relay uses it only for routing:
  a follow-up turn prefers the receiver that ran the previous turn, and a receiver pushes only for
  tasks it claimed. It is not a security boundary; every credential holder is trusted.
- Requests per client ID and per source address are rate-limited (`relay.rate_per_minute`).
- Requirements: Python 3.9+ and `cryptography` ≥ 3.4 on every end (`python3 -m pip install --user cryptography`).

## Receiver (Dot or another agent)

On a host that supports resident processes, one background receiver per queue is enough:

```
foreman relay connect CREDENTIAL|NAME PLATFORM [ACCOUNT ...] [--models ID,ID,...]
foreman watch PLATFORM [--account A,B] [--models ID,ID,...]      # same, once connected
```

`--models` lists the exact model IDs this receiver can run; the relay remembers them per account,
so later starts may omit it. Many receivers may serve the same platform and account; each task is
claimed by exactly one of them. It speaks JSON lines:

| Direction | Line |
| --- | --- |
| stdout | `{"type":"ready","platform","accounts","watcher","rules"}` once online |
| stdout | `{"type":"task","task_id","conversation_id","platform","account","model","effort","mode","task","previous_agent_id","next_seq"}` |
| stdout | `{"type":"cancel","task_id","conversation_id","reason"}` the sender withdrew a running task |
| stdin | `{"task_id","conversation_id","seq":N,"output":"..."}` an output chunk; seq 1, 2, 3... per task |
| stdin | `{"task_id","conversation_id","answer":"...","agent_id":"..."}` finished (`"done":true` without text) |
| stdin | `{"task_id","conversation_id","error":"..."}` could not run it |
| stdout | `{"type":"ack","task_id","status","seq"?}` / `{"type":"error","task_id","error"}` |

The same pushes work from any shell: `foreman relay output TASK_ID --conversation-id ID --seq N < chunk`,
`foreman relay done TASK_ID --conversation-id ID [--agent-id ID] [< answer]`,
`foreman relay fail TASK_ID --conversation-id ID < reason`. The task line carries the exact text,
so dispatch straight from it and compare locally; nothing more is fetched before dispatch.
`foreman relay task TASK_ID` reads a claimed task again only to recover a lost line;
`foreman relay bind TASK_ID --conversation-id ID --agent-id ID < text` asks the relay to compare a text
and bind the agent, at the cost of one more round trip.

How to run it (double async — the receiver never "finishes and exits"):

- **Stream stdout** (read the pipe, or `tail -n +1 -f` its file) and act on each line at once.
- **Dispatch each task to a subagent immediately** with exactly its model and effort (or fail it)
  and go back to reading; many tasks and conversations run at the same time (up to
  `platforms.<name>.watch_max_active` per receiver, default 8).
- **One subagent per conversation_id**; a later turn (`previous_agent_id` set) goes to that same
  subagent.
- **Push output as it is produced**, numbered per task; the same seq again is accepted once, so a
  retry never duplicates; a gap or different text under a used seq is refused. Then push exactly
  one answer/done or error.
- **Every push carries the task's own task_id and conversation_id**; a wrong conversation_id is
  refused and nothing is recorded. Never push one task's output to another task; never dispatch a
  task_id twice.
- **Check running subagents every few minutes** and push their progress as output.
- On a `cancel` line, stop that subagent and push nothing more for it.
- **For a turn-based Dot host**, use the rolling subagent policy below instead of running the receiver
  in the main conversation.
- **After Foreman is updated, restart completely**: stop the receiver and its `tail -f`, start a new
  receiver with fresh files and a new `tail -f` on its new output.

### Rolling receivers on turn-based Dot hosts / 在按轮执行的 Dot 中接班

This is a host supervisor policy, not a built-in mode of `foreman watch` or `relay connect`.

- Start the listener in a dedicated native subagent, not in the main conversation. Keep reception
  separate from execution: dispatch a claimed task to its execution subagent, keeping its original
  task and conversation IDs, exact model and effort, and wait for the relay's final acknowledgment.
- Every **5 minutes**, start **one** successor for the same platform/account. Older receivers may
  overlap while draining; there is **no fixed simultaneous receiver cap**. Do not start more than
  one successor for the same scheduled tick.
- Each Dot receiver can hold **up to 8 unfinished tasks**; keep claiming and dispatching asynchronously until that limit or the startup cutoff. The number of receivers is a separate setting; the rolling schedule has no fixed receiver cap.
- At **300 seconds from process startup**, stop requesting new claims. The successor handles new
  work. Finish and acknowledge any tasks already claimed, even if they run past the cutoff.
- At **315 seconds from process startup**, exit if **currently idle**. A claim or result
  awaiting confirmation is not idle. If still busy at 315 seconds, finish the outstanding work and
  exit once idle; do not start a new 315-second countdown.
- Do not use `--timeout 315` to implement this policy: that option is a fixed runtime timeout,
  not an idle timeout. A host scheduling delay can leave a gap between receivers.

中文速查：用原生子代理运行接收端，每 5 分钟启动一个接班，接收端数量不设固定上限，每个接收端最多持有 8 条未完成任务，可异步派发；
进程启动满 300 秒停止领新任务，旧任务继续执行并回传；
启动满 315 秒且当下空闲才退出。若届时仍忙，等任务完成并确认后即可退出，不再计时。

A receiver's long-poll keeps the leases of the tasks it holds. When it stops, those tasks stay
claimed by it (pushes from a shell still work); after `relay.lease_seconds` (300) without contact
they show as `stalled`, and they are never handed to another receiver, because they may already
have run. A stalled task expires after a day; the sender may cancel it.

A launcher that keeps stdin open through a FIFO and streams events:

```sh
d=$(mktemp -d "${TMPDIR:-/tmp}/foreman-relay.XXXXXXXX") && mkfifo "$d/in"
exec 3<>"$d/in"                                   # holds the FIFO open: no end of input
foreman relay connect p2 dot work <&3 >"$d/events.jsonl" 2>"$d/stderr" &
tail -n +1 -f "$d/events.jsonl"                   # stream task lines as they arrive
# push:  printf '%s\n' '{"task_id":"...","conversation_id":"...","seq":1,"output":"..."}' > "$d/in"
```

## Sender

```
foreman run --use "dot astra 高" "task"             # streams the output, then the report
foreman run --use "dot work astra" --async "task"   # prints {task_id, conversation_id, name, ...} at once
foreman send NAME "follow-up" [--async]             # the same conversation, next turn
foreman relay status TASK_ID|CONVERSATION_ID        # state, last_seq, timestamps
foreman relay tail TASK_ID [--after SEQ]            # output as JSON lines until the end (resumable)
foreman relay cancel TASK_ID
foreman status dot / foreman models dot             # accounts, online receivers, registered models
```

A task waits in the relay while no receiver of its platform/account is online (up to the run's
timeout). One turn per conversation runs at a time; many conversations run in parallel. Without
`--async`, the run streams the chunks as they arrive and cancels the task if its timeout ends or it
is interrupted.

## Platforms

A relay platform is configuration only. Dot ships as:

```json
"platforms": {"dot": {"kind": "relay", "enabled": true, "vendor": "openai", "default_model": "astra", "watch_max_active": 8}}
```

Another agent needs only `foreman config platforms.NAME '{"kind":"relay"}'` on the sending side and
`foreman relay connect CREDENTIAL NAME ACCOUNT --models ...` on its side. `platforms.NAME.relay`
picks a saved relay other than the last connected one.

### ChatGPT Dot

`dot`, `chatgpt dot`, `openai dot` and `gpt dot` choose Dot. A family without a version picks the
newest registered ID of that family, preferring plain IDs over variants such as `-mini`; a version
(`astra 6.2`) or an exact registered ID (`gpt-6.2-astra`) is kept as given; with only `dot`, the
model is `default_model` (`astra`) at effort `high`. No other platform is tried when Dot is named.
`foreman run --name dot` is refused because `foreman watch dot` is the receiver command.

## Settings

`relay.*` come from the shipped defaults and the personal config only (a project's
`.foreman/config.json` cannot change them): `port` (18765), `bind` (0.0.0.0), `url` (set by deploy),
`bundle` (set by deploy), `remote_dir` (`foreman-relay`), `lease_seconds` (300),
`watch_grace_seconds` (90: how long a receiver counts as online after its last poll),
`rate_per_minute` (1200).

## Moving from the local Dot hub

The earlier loopback hub (`foreman dot ...`, port 18765 on 127.0.0.1, bearer tokens) is gone. Stop
a running old `foreman watch dot` and its hub, then remove `<config>/dot` and `<data>/dot`.
