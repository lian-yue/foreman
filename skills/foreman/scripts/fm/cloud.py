"""Long-term machines in Cursor's cloud (Ubuntu, Windows, macOS): `foreman cloud`.

A machine is one Cloud Agents API agent that is kept and reused, so its disk stays. There is no
public shell API: `run` asks the machine's agent to run a script and prints the tool call's own
result from the event stream (output, errors, exit code), never the agent's words.

The owner registers any number of machines under names of their choice (cloud.json in the data dir;
the API key is in keys.json). Cursor deletes the disk of a machine unused for 30 days, and an unused
one goes to cold storage earlier. So whichever host runs any foreman command, a machine not used for
`cloud.keepalive_hours` gets one tiny command from a detached process. Without machines nothing runs.
A machine that is gone all the same is opened again, empty, when it is next used.

API: https://docs.grok.com/build/agents-window/cloud-agent/api/endpoints
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from http.client import HTTPException
from pathlib import Path

from . import apis, store

FILE = store.DATA_DIR / "cloud.json"           # {"machines": {name: {agent, platform, account, used, tried, gone,
                                               # marked: MARK was put on its disk}}}
LOG = store.DATA_DIR / "cloud.log"
CLI = Path(__file__).resolve().parents[1] / "foreman.py"
KEYS = "cursor-cloud"                          # its place in keys.json
PLATFORMS = ("ubuntu", "windows", "macos")
SHELL = {"windows": "powershell"}              # the others: bash
MARK = ".foreman-machine"                      # a file in the machine's home: missing later = its disk was cleared
UNMARKED = "foreman: no mark on this disk"     # the first line of output when it was missing
CHECK = {                                      # the line before every script: looks for the mark and leaves one
    "bash": f'[ -e ~/{MARK} ] || {{ : > ~/{MARK}; echo "{UNMARKED}"; }}',
    "powershell": f'if (-not (Test-Path "$HOME/{MARK}")) {{ New-Item -ItemType File "$HOME/{MARK}" | Out-Null; '
                  f'Write-Output "{UNMARKED}" }}'}
KEEPALIVE = "date"                             # valid in every shell
KEEPALIVE_TIMEOUT = 900                        # seconds; waking a cold machine takes a while
RUN_ERROR = 125                                # foreman has no confirmed exit code; also a valid command exit
GONE = ("agent_not_found", "agent_archived")   # deleted; archived or expired
RETRY = timedelta(hours=1)                     # between background attempts at the same machine
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/148.0.0.0 Safari/537.36")

RUN = """Run the script below exactly as it is with your shell tool, in one single call, in the foreground, with the longest timeout the tool allows. Do not change, split, retry or explain it. Whatever it prints or returns, do not run anything else. Then reply only: done.

```{shell}
{script}
```"""
DESKTOP = """Do this on this machine's graphical desktop with your computer use tool: {task}

When it is done, or when it cannot be done, take a full screenshot of the desktop and save it as the file `{name}` in the artifacts folder. Change nothing beyond the task. Reply with what the screen shows, in a few sentences."""


class CloudError(RuntimeError):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code                           # the API's own error code


@dataclass
class Run:
    """One submission. Keep the target before POST, then the returned id, even if later steps fail."""
    agent: str = None
    id: str = None

    def accepted(self, reply):
        run_id = reply.get("run", reply).get("id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise CloudError("no valid run id received")
        self.id = run_id

    def __str__(self):
        return f"agent={self.agent}" + (f" run={self.id}" if self.id else "")


# ---------------------------------------------------------------- machines

def machines():
    return store.read_json(FILE, {}).get("machines") or {}


def note(name, **fields):
    def change(data):
        if name in data.get("machines", {}):
            data["machines"][name].update(fields)
    store.update_json(FILE, change)


def find(name):
    """(name, record): the machine of that name, else the first one registered for that platform."""
    known = machines()
    if name in known:
        return name, known[name]
    for other, rec in known.items():
        if rec["platform"] == name:
            return other, rec
    raise CloudError(f"no cloud machine '{name}'; there are: {', '.join(known) or 'none'} (foreman cloud add NAME --platform "
                     f"{'|'.join(PLATFORMS)})")


# ---------------------------------------------------------------- API

class Api:
    def __init__(self, config, account):
        self.base = config["cloud"]["api"].rstrip("/")
        self.key = (store.read_json(store.KEYS_FILE, {}).get(KEYS) or {}).get(account)
        if not self.key:
            raise CloudError(f"no Cursor API key for account {account}: create a user API key at "
                             "https://cursor.com/dashboard/api-keys and store it with `foreman cloud key`")

    def open(self, method, path, body=None, headers=None, timeout=60):
        request = urllib.request.Request(self.base + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": "Bearer " + self.key, "User-Agent": UA,
                                                  **({} if body is None else {"Content-Type": "application/json"}),
                                                  **(headers or {})})
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            try:
                error = json.loads(text)
                error = error.get("error", error)
                code = error.get("code") if isinstance(error, dict) else None
            except (ValueError, AttributeError):
                code = None
            raise CloudError(f"{method} {path}: HTTP {e.code}" + (f" ({code})" if code else ""), code)

    def call(self, method, path, body=None):
        with self.open(method, path, body) as reply:
            return json.loads(reply.read() or b"{}")

    def events(self, agent, run, timeout):
        """The run's server-sent events as (name, data), resumed after the last one when cut off."""
        last, end = None, time.monotonic() + timeout
        while time.monotonic() < end:
            pending, name, data = last, None, []
            try:
                with self.open("GET", f"/agents/{agent}/runs/{run}/stream", timeout=120, headers={
                        "Accept": "text/event-stream", **({"Last-Event-ID": last} if last else {})}) as stream:
                    for raw in stream:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        field, _, value = line.partition(":")
                        if field == "event":
                            name = value.strip()
                        elif field == "id" and "\x00" not in value:
                            pending = value.removeprefix(" ")
                        elif field == "data":
                            data.append(value.lstrip())
                        elif not line:
                            # SSE commits the last event id at the blank line. Discard a partial block on EOF.
                            last = pending
                            if data:
                                yield name, json.loads("\n".join(data))
                                if name in ("result", "done"):
                                    return
                            name, data = None, []
            except (OSError, HTTPException):       # cut off: go on after the last event
                time.sleep(2)
        raise CloudError(f"no end of the run within {timeout} s")

    def artifacts(self, agent):
        return {i["path"]: i.get("sizeBytes") for i in self.call("GET", f"/agents/{agent}/artifacts").get("items", [])}


def api_of(config, rec):
    return Api(config, rec.get("account", "main"))


# ---------------------------------------------------------------- what a machine can do

def shell_prompt(platform, script):
    return RUN.format(shell=SHELL.get(platform, "bash"), script=script)


def checked(platform, script):
    """The script with the disk check in front; its own exit code stays the last word."""
    return CHECK[SHELL.get(platform, "bash")] + "\n" + script


def open_machine(config, api, name, platform, text, run):
    """Open a machine on the platform's empty environment, starting with a prompt."""
    environment = f"foreman-{platform}"
    if environment not in {e.get("name") for e in api.call("GET", "/environments").get("items", [])}:
        api.call("POST", "/environments", {"owner": "personal", "name": environment, "repos": [],
                                           "environmentJson": json.dumps({"platform": platform})})
    run.agent = "bc-" + str(uuid.uuid4())
    reply = api.call("POST", "/agents", {
        "agentId": run.agent,
        "name": name, "env": {"type": "cloud", "name": environment}, "model": config["cloud"]["model"],
        "prompt": {"text": text}})
    run.accepted(reply)
    if reply["agent"]["id"] != run.agent:
        raise CloudError("unexpected agent id received")


def begin(config, api, name, rec, text, run, reopen=True):
    """Start one prompt. Only an explicit gone response permits opening a new machine."""
    run.agent = rec["agent"]
    try:
        run.accepted(api.call("POST", f"/agents/{run.agent}/runs", {"prompt": {"text": text}}))
        return
    except CloudError as e:
        if e.code == "agent_busy":
            raise CloudError(f"cloud machine '{name}' is still running another command", e.code)
        if e.code not in GONE:
            raise
        note(name, gone=True)
        if not reopen:
            raise CloudError("the machine was cleaned up; it is opened again when it is next used", e.code)
    print(f"foreman: cloud machine '{name}' ({rec['platform']}) was cleaned up; opening a new, empty one. "
          "Its earlier files are lost.", file=sys.stderr, flush=True)
    open_machine(config, api, name, rec["platform"], text, run)
    note(name, agent=run.agent, gone=False, used=store.stamp(store.now()))


def execute(config, name, script, timeout, reopen=True, *, run=None):
    """Return (stdout, stderr, exit code). A caller can keep the ids in its own fresh Run."""
    name, rec = find(name)
    api, script = api_of(config, rec), checked(rec["platform"], script)
    run = run or Run()
    begin(config, api, name, rec, shell_prompt(rec["platform"], script), run, reopen)
    result = None
    try:
        for event, data in api.events(run.agent, run.id, timeout):
            if result is None and event == "interaction_update" and data.get("type") == "tool-call-completed":
                call = data.get("toolCall") or {}
                if call.get("type") == "shell":
                    # Keep the result now, but wait for the run to end before the machine takes another.
                    result = shell_result(call, script)
    except (CloudError, OSError, HTTPException, ValueError, KeyboardInterrupt) as e:
        if result is None:
            raise
        print(f"foreman: cloud: {run} exitCode={result[2]}, waiting for run end failed ({type(e).__name__})",
              file=sys.stderr)
    if result is None:
        raise CloudError("no shell result received")
    out, err, code = result
    first, _, rest = out.partition("\n")
    if first.strip() == UNMARKED:
        out = rest
        if rec.get("marked") and run.agent == rec["agent"]:
            print(f"foreman: the disk of cloud machine '{name}' ({rec['platform']}) was cleared; it starts empty. "
                  "Its earlier files are lost.", file=sys.stderr, flush=True)
    try:
        note(name, used=store.stamp(store.now()), marked=True)
    except (OSError, SystemExit, KeyboardInterrupt) as e:
        print(f"foreman: cloud: {run} exitCode={code}, saving machine state failed ({type(e).__name__})", file=sys.stderr)
    return out, err, code


def shell_result(call, script):
    ran = (call.get("args") or {}).get("command", "")
    if ran.strip() != script.strip():
        raise CloudError("the machine's agent ran something else")
    value = (call.get("result") or {}).get("value") or {}
    if type(value.get("exitCode")) is not int:      # missing for a command moved to the background
        raise CloudError("no valid exitCode received")
    return value.get("stdout") or "", value.get("stderr") or "", value["exitCode"]


def desktop(config, name, task, folder, timeout):
    """Have a task done on the machine's desktop; fetches a screenshot of the end. True when finished."""
    name, rec = find(name)
    api = api_of(config, rec)
    shot = f"desktop-{store.now():%Y%m%d-%H%M%S}.png"
    status = None
    run = Run()
    begin(config, api, name, rec, DESKTOP.format(task=task, name=shot), run)
    for event, data in api.events(run.agent, run.id, timeout):
        if event == "result":
            status = data.get("status")
            print(data.get("text", ""))
    note(name, used=store.stamp(store.now()))
    return not fetch(config, name, [shot], folder) and status == "FINISHED"


def fetch(config, name, paths, folder):
    """Fetch files of the machine's artifacts folder (all without paths); returns the missing ones."""
    _, rec = find(name)
    api, root = api_of(config, rec), Path(folder).resolve()
    there = api.artifacts(rec["agent"])
    wanted = ["artifacts/" + (p[len("artifacts/"):] if p.startswith("artifacts/") else p) for p in paths] or list(there)
    for path in (p for p in wanted if p in there):
        target = (root / path[len("artifacts/"):]).resolve()
        if root not in target.parents:
            raise CloudError(f"refusing to write outside {root}: {path}")
        link = api.call("GET", f"/agents/{rec['agent']}/artifacts/download?path={urllib.parse.quote(path)}")["url"]
        target.parent.mkdir(parents=True, exist_ok=True)
        download(link, target, there[path])
        print(target)
    return [p for p in wanted if p not in there]


def download(link, target, size):
    """Publish one artifact after the transfer and close succeed, checking both available lengths."""
    if isinstance(size, str) and size.isascii() and size.isdecimal():
        size = int(size)
    if size is not None and (type(size) is not int or size < 0):
        raise CloudError(f"invalid sizeBytes for {target}")
    # The link is presigned. Do not send the API key.
    request = urllib.request.Request(link, headers={"User-Agent": UA})
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with tmp, urllib.request.urlopen(request, timeout=120) as reply:
            # This GET requests the entire artifact. A partial response has its own length.
            if reply.status != HTTPStatus.OK:
                raise CloudError(f"{target}: expected a full download, received HTTP {reply.status}")
            length = reply.length                  # HTTPResponse decrements it as the body is read
            shutil.copyfileobj(reply, tmp)
            actual = tmp.tell()
            for expected in (size, length):
                if expected is not None and actual != expected:
                    raise CloudError(f"{target}: expected {expected} bytes, received {actual}")
        os.replace(tmp.name, target)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def add(config, name, platform, agent, account):
    """Register a machine: an agent the owner already has, or a new one on an empty environment."""
    if name in machines():
        raise CloudError(f"there is already a cloud machine '{name}'")
    api = Api(config, account)
    if agent:
        api.call("GET", f"/agents/{agent}")        # it exists and belongs to this key
    else:
        run = Run()
        open_machine(config, api, name, platform, shell_prompt(platform, checked(platform, KEEPALIVE)), run)
        agent = run.agent
    store.update_json(FILE, lambda d: d.setdefault("machines", {}).__setitem__(name, {
        "agent": agent, "platform": platform, "account": account, "used": store.stamp(store.now())}))
    return agent


# ---------------------------------------------------------------- keeping them

def due(config, now=None):
    """The machines not used for keepalive_hours; not those known to be gone."""
    now, limit = now or store.now(), timedelta(hours=float(config["cloud"]["keepalive_hours"]))
    return [n for n, rec in machines().items() if not rec.get("gone") and now - store.parse_time(rec["used"]) >= limit]


def keep_alive(config, names):
    """One tiny command on each machine, all at the same time; reports each with the time it took.
    One that is busy is in use, which does as well. Returns the failed ones."""
    def one(name):
        start, result = time.monotonic(), "ok"
        try:
            execute(config, name, KEEPALIVE, KEEPALIVE_TIMEOUT, reopen=False)
        except (CloudError, OSError, ValueError, KeyError) as e:
            if getattr(e, "code", None) == "agent_busy":
                note(name, used=store.stamp(store.now()))
                result = "ok (busy: in use)"
            else:
                result = f"failed: {e}"
        print(f"{store.stamp(store.now())} {name}: {result}, {time.monotonic() - start:.1f} s", flush=True)
        return result.startswith("ok")
    if not names:
        return []
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return [name for name, ok in zip(names, pool.map(one, names)) if not ok]


def keep_alive_in_background(config):
    """Called with every foreman command: start a detached keep-alive when a machine is due. Never
    delays or fails the command itself."""
    if os.environ.get("FOREMAN_PARENT_RUN") or not config["cloud"]["keepalive"] or not machines():
        return
    now, chosen = store.now(), []
    def claim(data):                               # one attempt per machine and RETRY, across parallel commands
        for name in due(config, now):
            rec = data["machines"].get(name)
            if rec and not (rec.get("tried") and now - store.parse_time(rec["tried"]) < RETRY):
                rec["tried"] = store.stamp(now)
                chosen.append(name)
    try:
        if not due(config, now):
            return
        store.update_json(FILE, claim)
        if chosen:
            detached = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS} \
                if os.name == "nt" else {"start_new_session": True}
            with open(LOG, "a", encoding="utf-8") as log:
                subprocess.Popen([sys.executable, str(CLI), "cloud", "keepalive", *chosen], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, cwd=str(store.DATA_DIR), **detached)
    except OSError as e:
        print(f"foreman: cloud keep-alive not started: {e}", file=sys.stderr)


# ---------------------------------------------------------------- command line

def register(sub):
    command = sub.add_parser("cloud", help="long-term Ubuntu / Windows / macOS machines in Cursor's cloud")
    actions = command.add_subparsers(dest="action", required=True)

    def action(name, text, fn):
        p = actions.add_parser(name, help=text)
        p.set_defaults(fn=lambda a: _run(fn, a))
        return p

    def machine(p):
        p.add_argument("machine", help="a registered name, or a platform: its first registered machine")

    p = action("key", "store the Cursor user API key (prompted, or read from stdin)", _key)
    p.add_argument("--account", default="main")
    p = action("add", "register a machine: a new one, or --agent for one you have", _add)
    p.add_argument("machine", metavar="NAME")
    p.add_argument("--platform", required=True, choices=PLATFORMS)
    p.add_argument("--agent", help="the bc-... id of an existing cloud agent")
    p.add_argument("--account", default="main", help="whose API key (default main)")
    action("list", "the registered machines and when each was last used", _list)
    p = action("remove", "forget a machine here (the cloud agent itself stays)", _remove)
    p.add_argument("machine", metavar="NAME")
    p = action("run", f"run a command there, returning its exit code ({RUN_ERROR} also signals foreman errors, see stderr)",
               _execute)
    machine(p)
    p.add_argument("text", nargs="*", metavar="COMMAND")
    p.add_argument("-f", "--file", help="a local script file instead")
    p.add_argument("--timeout", type=int, help="seconds to wait (default cloud.timeout_seconds)")
    p = action("desktop", "have a task done on its desktop and fetch a screenshot", _desktop)
    machine(p)
    p.add_argument("text", nargs="+", metavar="TASK")
    p.add_argument("-o", "--out", default=".")
    p.add_argument("--timeout", type=int, help="seconds to wait (default cloud.timeout_seconds)")
    p = action("files", "list the files in its artifacts folder (/opt/cursor/artifacts)", _files)
    machine(p)
    p = action("get", "fetch files of its artifacts folder (default: all)", _get)
    machine(p)
    p.add_argument("text", nargs="*", metavar="PATH")
    p.add_argument("-o", "--out", default=".")
    p = action("keepalive", "use every machine (or the named ones) now, wait, and show how long each took", _keepalive)
    p.add_argument("text", nargs="*", metavar="NAME")


def _run(fn, args):
    try:
        sys.exit(fn(store.load_config(), args) or 0)
    except (CloudError, OSError, HTTPException, ValueError) as e:
        print(f"foreman: cloud: {e}", file=sys.stderr)
        sys.exit(RUN_ERROR if args.action == "run" else 1)


def _key(config, args):
    if sys.stdin.isatty():
        from getpass import getpass
        key = getpass("Cursor API key: ").strip()
    else:
        key = sys.stdin.readline().strip()
    if not key:
        raise CloudError("no key given")
    apis.set_key(KEYS, args.account, key)
    print(f"key stored for {Api(config, args.account).call('GET', '/me').get('userEmail', args.account)}")


def _add(config, args):
    print(f"{args.machine}: {args.platform}, {add(config, args.machine, args.platform, args.agent, args.account)}")


def _list(config, args):
    late = due(config)
    for name, rec in machines().items():
        print(f"{name}  {rec['platform']}  {rec['agent']}  last used {rec['used'][:16].replace('T', ' ')}"
              + ("  (cleaned up: opened again when next used)" if rec.get("gone") else
                 "  (keep-alive due)" if name in late else ""))


def _remove(config, args):
    if args.machine not in machines():
        raise CloudError(f"no cloud machine '{args.machine}'")
    store.update_json(FILE, lambda d: d["machines"].pop(args.machine, None))


def _execute(config, args):
    run = Run()
    try:
        script = Path(args.file).read_text(encoding="utf-8") if args.file else " ".join(args.text)
        if not script.strip():
            raise CloudError("give a command or -f FILE")
        out, err, code = execute(config, args.machine, script, args.timeout or config["cloud"]["timeout_seconds"], run=run)
    except (CloudError, OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError,
            KeyboardInterrupt, SystemExit) as e:
        if run.agent is None:
            raise CloudError(f"command not submitted: {e}") from e
        reason = str(e) if isinstance(e, CloudError) else type(e).__name__
        raise CloudError(f"command outcome unknown ({run}): {reason}. Check the original run, do not retry.") from e
    try:
        sys.stdout.write(out)
        sys.stderr.write(err)
    except (OSError, ValueError, KeyboardInterrupt) as e:
        print(f"foreman: cloud: {run} exitCode={code}, writing output failed ({type(e).__name__})", file=sys.stderr)
    else:
        if code == RUN_ERROR:
            separator = "\n" if err and not err.endswith("\n") else ""
            print(f"{separator}foreman: cloud: {run} exitCode={code}", file=sys.stderr)
    return code


def _desktop(config, args):
    return 0 if desktop(config, args.machine, " ".join(args.text), args.out,
                        args.timeout or config["cloud"]["timeout_seconds"]) else 1


def _files(config, args):
    _, rec = find(args.machine)
    for path, size in api_of(config, rec).artifacts(rec["agent"]).items():
        print(f"{size if size is not None else '?':>12}  {path}")


def _get(config, args):
    missing = fetch(config, args.machine, args.text, args.out)
    for path in missing:
        print(f"foreman: cloud: not there: {path}", file=sys.stderr)
    return 1 if missing else 0


def _keepalive(config, args):
    names = list(dict.fromkeys(find(n)[0] for n in args.text)) or list(machines())
    if not names:
        print("no cloud machines")
    return 1 if keep_alive(config, names) else 0
