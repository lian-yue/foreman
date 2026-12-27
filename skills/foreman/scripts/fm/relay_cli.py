"""`foreman relay ...`: deploy and run the relay, connect to it, and the one-shot commands of
senders (status, tail, cancel) and receivers (task, bind, output, done, fail). See docs/relay.md."""
import argparse
import hashlib
import io
import json
import logging
import re
import shlex
import subprocess
import sys
import tarfile
import time
import urllib.parse

from . import relay_client as R
from . import relay_server as S
from . import store

UNIT = "foreman-relay"
BUNDLE_PATH = "/foreman.tgz"


def server_keys():
    return S.Keys(store.CONFIG_DIR / "relay-server")


def server_store():
    return S.Store(store.DATA_DIR / "relay" / "relay.sqlite3")


# ---------------------------------------------------------------- on the relay host

def serve():
    s = R.settings()
    key, seed = server_keys().load()
    relay = S.Relay(server_store(), key, S.C.public_raw(seed), lease=s["lease_seconds"],
                    grace=s["watch_grace_seconds"], rate_per_minute=s["rate_per_minute"])
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(message)s")
    print(f"foreman relay: listening on {s.get('bind') or '0.0.0.0'}:{s['port']}", file=sys.stderr, flush=True)
    S.serve(relay, s.get("bind") or "0.0.0.0", s["port"], bundle=s.get("bundle"))


def credential_text(url=None):
    s = R.settings()
    url = url or s.get("url")
    if not url:
        raise R.RelayError("relay.url is not set (deploy sets it; or pass --url http://HOST:PORT)")
    key, seed = server_keys().load()
    return R.encode_credential(seed, key.config(), url.rstrip("/"))


def rotate_local():
    server_keys().rotate()


# ---------------------------------------------------------------- deploy

def parse_target(text):
    """ssh alias, user@host, host:port, user@host:port, [v6]:port -> (ssh args, label)."""
    text = (text or "").strip()
    m = re.fullmatch(r"(?:(?P<user>[^@\s/]+)@)?(?P<host>\[[0-9A-Fa-f:.]+\]|[^@\s:/\[\]]+)(?::(?P<port>\d{1,5}))?", text)
    if not m:
        raise R.RelayError(f"'{text}' is not an ssh host (alias, user@host, host:port or user@host:port)")
    host = m.group("host").strip("[]")
    target = (m.group("user") + "@" if m.group("user") else "") + host
    args = ["-p", m.group("port")] if m.group("port") else []
    return args + [target], host


def _ssh(target_args, command, data=None, timeout=300):
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", *target_args, command], input=data, capture_output=True,
                       timeout=timeout)
    if p.returncode != 0:
        said = (p.stderr or p.stdout).decode(errors="replace").strip()
        raise R.RelayError(f"ssh {' '.join(target_args)}: {said[-2000:] or f'exit {p.returncode}'}")
    return p.stdout.decode()


def public_host(target_args):
    """The address ssh actually connects to (`ssh -G` resolves aliases from ~/.ssh/config)."""
    p = subprocess.run(["ssh", "-G", *target_args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    for line in p.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname":
            return value.strip()
    raise R.RelayError("could not resolve the ssh host name")


def bundle():
    """The skill folder as foreman/... in a gzip tar (no caches), deterministic for one code state."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(store.PKG_DIR.rglob("*")):
            rel = path.relative_to(store.PKG_DIR)
            if "__pycache__" in rel.parts or path.suffix == ".pyc" or path.is_dir():
                continue
            info = tar.gettarinfo(str(path), arcname="foreman/" + rel.as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            with open(path, "rb") as f:
                tar.addfile(info, f)
    return buf.getvalue()


DEPLOY_SCRIPT = r"""
set -eu
case "$RDIR" in /*) DIR="$RDIR" ;; *) DIR="$HOME/$RDIR" ;; esac
cd "$DIR"
command -v python3 >/dev/null || { echo "python3 is missing on this host" >&2; exit 3; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "python3 >= 3.9 is needed" >&2; exit 3; }
SUDO=""; [ "$(id -u)" = 0 ] || SUDO="sudo -n"
if command -v ss >/dev/null && [ -n "$(ss -ltnH "sport = :$PORT" 2>/dev/null)" ] && ! systemctl is-active -q "$UNIT"; then
  echo "port $PORT is used by another program on this host; pick another with --port" >&2; exit 4
fi
mv foreman.tgz.new foreman.tgz
rm -rf foreman.new && mkdir foreman.new && tar xzf foreman.tgz -C foreman.new
rm -rf foreman && mv foreman.new/foreman foreman && rmdir foreman.new
if python3 -c 'import cryptography.hazmat.primitives.asymmetric.x25519' 2>/dev/null; then
  PY=$(command -v python3)
else
  if ! venv/bin/python -m pip --version >/dev/null 2>&1; then
    rm -rf venv
    python3 -m venv venv >&2 || { rm -rf venv; echo "python3 here cannot create a venv with pip; install cryptography" \
      "for python3 (e.g. apt install python3-cryptography) or python3-venv, then deploy again" >&2; exit 3; }
  fi
  venv/bin/python -c 'import cryptography' 2>/dev/null || venv/bin/python -m pip install -q cryptography >&2
  PY="$DIR/venv/bin/python"
fi
mkdir -p home && chmod 700 home
cat > run <<EOF
#!/bin/sh
FOREMAN_HOME="$DIR/home" exec "$PY" "$DIR/foreman/scripts/foreman.py" "\$@"
EOF
chmod 700 run
./run config relay.port "$PORT" >/dev/null
./run config relay.url "$URL" >/dev/null
./run config relay.bundle "$DIR/foreman.tgz" >/dev/null
$SUDO tee "/etc/systemd/system/$UNIT.service" >/dev/null <<EOF
[Unit]
Description=Foreman relay (deployed by foreman relay deploy)
After=network-online.target
Wants=network-online.target

[Service]
User=$(id -un)
Environment=FOREMAN_HOME=$DIR/home
ExecStart=$PY $DIR/foreman/scripts/foreman.py relay serve
Restart=on-failure
RestartSec=2
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl daemon-reload
$SUDO systemctl enable -q "$UNIT"
$SUDO systemctl restart "$UNIT"
echo "DIR=$DIR"
"""


def parse_public_url(text):
    """http://HOST[:PORT][/] -> (normalized URL, port). The relay speaks plain HTTP at the root."""
    parts = urllib.parse.urlsplit((text or "").strip())
    if parts.scheme.lower() != "http" or not parts.hostname or parts.path not in ("", "/") or parts.query \
            or parts.fragment or parts.username or parts.password:
        raise R.RelayError(f"'{text}' is not a relay URL like http://relay.example.com:8080")
    try:
        port = parts.port or 80
    except ValueError:
        raise R.RelayError(f"'{text}' has an invalid port") from None
    return http_url(parts.hostname.lower(), port), port


def http_url(host, port):
    """The canonical relay URL: IPv6 in brackets, no :80."""
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}" if port == 80 else f"http://{host}:{port}"


def remote_settings(target_args, remote_dir):
    """The deployed relay's relay.url and relay.port, or {} before the first deploy."""
    run = f"d={shlex.quote(remote_dir)}; case $d in /*) ;; *) d=$HOME/$d ;; esac; "
    out = _ssh(target_args, run + '[ -x "$d/run" ] || exit 0; for k in url port; do "$d/run" config relay.$k | tail -n 1; done')
    lines = [line for line in out.splitlines() if line.strip()]
    if len(lines) != 2:
        return {}
    url, port = (json.loads(line) for line in lines)
    return {"url": url, "port": port}


def deploy(target, port=None, name=None, url=None):
    """Install or update the relay. URL and port: --url/--port, else what the host already serves,
    else the ssh address and relay.port (first deploy)."""
    s = R.settings()
    target_args, host = parse_target(target)
    name = name or (target if R.NAME_RE.fullmatch(target) else host)
    remote_dir = s.get("remote_dir") or "foreman-relay"
    if url:
        url, url_port = parse_public_url(url)
        port = port or url_port
    else:
        current = remote_settings(target_args, remote_dir)
        if current.get("url"):
            url, url_port = parse_public_url(current["url"])
            if port and port != url_port:
                url = http_url(urllib.parse.urlsplit(url).hostname, port)
            port = port or current.get("port") or url_port
        else:
            port = port or s["port"]
            url = http_url(public_host(target_args), port)
    data = bundle()
    print(f"deploying to {target} ({url}) ...", file=sys.stderr, flush=True)
    _ssh(target_args, f"umask 077 && d={shlex.quote(remote_dir)} && case $d in /*) ;; *) d=$HOME/$d ;; esac && "
                      "mkdir -p \"$d\" && cat > \"$d/foreman.tgz.new\"", data)
    env = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in
                   (("RDIR", remote_dir), ("PORT", port), ("URL", url), ("UNIT", UNIT)))
    out = _ssh(target_args, f"{env} sh -s", DEPLOY_SCRIPT.encode())
    folder = re.search(r"^DIR=(.*)$", out, re.M).group(1)
    stop = time.monotonic() + 30
    while True:
        try:
            R.fetch_keys(url, timeout=5)
            break
        except OSError as e:
            if time.monotonic() > stop:
                raise R.RelayError(f"the service {UNIT} runs on {target} but {url} does not answer from here "
                                   f"({e}); check the host's firewall for TCP {port}") from None
            time.sleep(0.5)
    credential = _ssh(target_args, f"{shlex.quote(folder)}/run relay credential --plain").strip()
    saved = R.save(credential, name)
    print(f"Relay ready: {url} (service {UNIT}, folder {folder} on {target})")
    print_credential(credential, saved, url, hashlib.sha256(data).hexdigest())


def remote_credential(target, rotate=False, name=None):
    target_args, host = parse_target(target)
    folder = R.settings().get("remote_dir") or "foreman-relay"
    run = f"d={shlex.quote(folder)}; case $d in /*) ;; *) d=$HOME/$d ;; esac; \"$d/run\""
    if rotate:
        sudo = 'SUDO=""; [ "$(id -u)" = 0 ] || SUDO="sudo -n"; '
        _ssh(target_args, f"{run} relay rotate --quiet && {sudo}$SUDO systemctl restart {UNIT}")
        time.sleep(1)
    credential = _ssh(target_args, f"{run} relay credential --plain").strip()
    sha = _ssh(target_args, f"d={shlex.quote(folder)}; case $d in /*) ;; *) d=$HOME/$d ;; esac; "
                            "python3 -c \"import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read())"
                            ".hexdigest())\" \"$d/foreman.tgz\"").strip()
    saved = R.save(credential, name or (target if R.NAME_RE.fullmatch(target) else host))
    print_credential(credential, saved, R.decode_credential(credential)[2], sha)


def bootstrap_line(url, sha, args):
    """A line that needs only python3 (and tar): fetch the Foreman bundle the relay serves, check it
    against the SHA-256 pinned in this line, install `cryptography` for this user if missing, run
    Foreman. Nothing outside ~/.local/share/foreman-app and the user's site-packages is touched."""
    app = "~/.local/share/foreman-app"
    fetch = (f"import urllib.request as u,hashlib,sys,os;b=u.urlopen('{url}{BUNDLE_PATH}').read();"
             f"sys.exit('foreman bundle checksum mismatch') if hashlib.sha256(b).hexdigest()!='{sha}' else "
             f"open(os.path.expanduser('{app}.tgz'),'wb').write(b)")
    return (f"mkdir -p {app} && python3 -c \"{fetch}\" && tar xzf {app}.tgz -C {app} && "
            f"(python3 -c 'import cryptography' 2>/dev/null || python3 -m pip install --user -q cryptography) && "
            f"python3 {app}/foreman/scripts/foreman.py " + " ".join(shlex.quote(a) for a in args))


def print_credential(credential, name, url, sha):
    print(f"\nCredential (saved on this machine as relay '{name}'; keep it private, it allows everything):")
    print(f"  {credential}\n")
    print("Sender (machine with Foreman):        foreman relay connect " + credential)
    print("Receiver, e.g. Dot account work:      foreman relay connect " + credential + " dot work")
    print("  (connect with a platform keeps running as that receiver; start it as described in docs/relay.md)")
    print("Machine with only python3 (sender):   " + bootstrap_line(url, sha, ["relay", "connect", credential]))
    print("Machine with only python3 (receiver): " + bootstrap_line(url, sha, ["relay", "connect", credential,
                                                                               "dot", "work"]))
    print("\nOr say to an agent with the Foreman skill:")
    print(f"  以发送端接入 {credential}")
    print(f"  订阅 {credential} 作为 dot 账号 work")
    print(f"  (on this machine the short name works: 订阅 {name} 作为 dot 账号 work)")


# ---------------------------------------------------------------- client commands

def connect(target, words, platform, account, models, name, timeout, max_active):
    """Save a credential (or pick a saved relay); with a platform, run as its receiver."""
    target = (target or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{60,}", re.sub(r"\s+", "", target)):
        relay = R.save(target, name)
        print(f"foreman: relay '{relay}' saved ({R.decode_credential(target)[2]})", file=sys.stderr, flush=True)
    else:
        R.client(target)                 # a saved name or host: fails clearly when unknown
        relay = target
    words = [w for w in words if w.lower() not in ("as", "作为", "account", "账号", "账户", "用户", "platform", "平台")]
    platform = platform or (words.pop(0) if words else None)
    accounts = account or ",".join(words)
    if not platform:
        R.client(relay).call("/v1/registry", {})         # checks the credential end to end
        print(f"connected to relay '{relay}' as a sender; e.g. foreman run --use \"dot astra\" \"task\"")
        return 0
    platform = platform.lower()
    if not S.NAME.fullmatch(platform):
        raise R.RelayError(f"invalid platform name '{platform}'")
    return R.watch(platform, accounts, models, timeout, relay, max_active)


def show(value):
    print(json.dumps(value, ensure_ascii=False))


def status(ident, relay):
    """Task and conversation IDs can look alike (32 hex digits): a task first, then a conversation."""
    peer = R.client(relay)
    if S.TASK_ID.fullmatch(ident.strip()):
        try:
            return show(peer.call("/v1/status", {"task_id": ident.strip()}))
        except R.Refused as e:
            if e.status != 404:
                raise
    show(peer.call("/v1/status", {"conversation_id": ident.strip()}))


def tail(task_id, after, follow, relay):
    """Output chunks as JSON lines ({"type":"output","seq","text"}), then {"type":"end",...}."""
    peer = R.client(relay)
    while True:
        view = peer.call("/v1/tail", {"task_id": task_id, "after": after, "wait_seconds": S.TAIL_WINDOW if follow else 0},
                         timeout=S.TAIL_WINDOW + 30)
        for out in view.pop("outputs"):
            show({"type": "output", "task_id": task_id, "seq": out["seq"], "text": out["text"]})
            after = out["seq"]
        if view.get("complete") or not follow:
            show({"type": "end" if view.get("complete") else "status", **view})
            return


def stdin_text():
    return sys.stdin.buffer.read(4 * S.MAX_TEXT + 1).decode("utf-8")


def push_command(args, kind):
    message = {"task_id": args.task_id, "conversation_id": args.conversation_id}
    if args.agent_id:
        message["agent_id"] = args.agent_id
    if kind == "output":
        message.update(output=stdin_text(), seq=args.seq)
    elif kind == "fail":
        message["error"] = stdin_text()
    else:
        text = "" if sys.stdin.isatty() else stdin_text()
        if text.strip():
            message["answer"] = text
        else:
            message["done"] = True
    show(R.push(R.client(args.relay), message))


def register(sub):
    command = sub.add_parser("relay", help="the encrypted task relay: deploy, connect, send, receive (docs/relay.md)")
    actions = command.add_subparsers(dest="relay_action", required=True)

    def relay_flag(p):
        p.add_argument("--relay", help="saved relay name or host (default: the last connected)")

    d = actions.add_parser("deploy", help="install or update the relay on an ssh host and print the credential")
    d.add_argument("host", help="ssh alias, user@host, host:port or user@host:port")
    d.add_argument("--url", help="public URL clients use, e.g. http://relay.example.com:8080 "
                                 "(default: what the host already serves, else its ssh address)")
    d.add_argument("--port", type=int, help="port the relay listens on (default: the --url port, what the host "
                                            "already serves, else relay.port)")
    d.add_argument("--name", help="name to save the relay under here (default: the host)")
    d.set_defaults(fn=lambda a: _run(lambda: deploy(a.host, a.port, a.name, a.url)))

    c = actions.add_parser("credential", help="print the relay's credential (on the relay host, or --host over ssh)")
    c.add_argument("--host", help="ssh host of the relay (also saves the credential here)")
    c.add_argument("--url", help="on the relay host: the public URL (default relay.url)")
    c.add_argument("--plain", action="store_true", help="only the credential")
    c.set_defaults(fn=lambda a: _run(lambda: remote_credential(a.host) if a.host else
                                     print(credential_text(a.url)) if a.plain else
                                     print_credential(credential_text(a.url), "(not saved)", R.settings().get("url"),
                                                      _local_bundle_sha())))

    r = actions.add_parser("rotate", help="replace the relay's keys: the old credential stops working")
    r.add_argument("host", nargs="?", help="ssh host of the relay (omit on the relay host itself)")
    r.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    r.set_defaults(fn=lambda a: _run(lambda: remote_credential(a.host, rotate=True) if a.host else
                                     (rotate_local(), None if a.quiet else
                                      print(f"keys replaced; restart the relay (systemctl restart {UNIT}), then "
                                            "`foreman relay credential`"))))

    s = actions.add_parser("serve", help="run the relay in the foreground (deploy runs it under systemd)")
    s.set_defaults(fn=lambda a: _run(serve))

    k = actions.add_parser(
        "connect", help="save a credential; with a platform, keep running as its receiver",
        epilog="Each receiver defaults to 8 unfinished tasks (platforms.<name>.watch_max_active). "
               "For supervised Dot subagent handoff (5 min / 300 s / 315 s), see foreman watch --help "
               "and docs/relay.md. This command does not start successors itself.")
    k.add_argument("target", help="the credential string, or a saved relay name / host")
    k.add_argument("words", nargs="*", help="PLATFORM [ACCOUNT ...], e.g. dot work")
    k.add_argument("--platform", help="receive tasks of this platform (e.g. dot)")
    k.add_argument("--account", help="accounts served, comma-separated (default: the default account)")
    k.add_argument("--models", help="comma-separated exact model IDs this receiver can run (remembered)")
    k.add_argument("--name", help="name to save the relay under (default: its host)")
    k.add_argument("--timeout", type=float, help="fixed receiver runtime limit in seconds, not an idle timeout")
    k.set_defaults(fn=lambda a: _run(lambda: sys.exit(connect(a.target, a.words, a.platform, a.account, a.models,
                                                              a.name, a.timeout, _max_active(a.platform or (a.words or [None])[0])))))

    ls = actions.add_parser("list", help="saved relays")
    ls.set_defaults(fn=lambda a: _run(lambda: show({n: {"url": R.decode_credential(e["credential"])[2]}
                                                   for n, e in R._saved()["relays"].items()})))

    st = actions.add_parser("status", help="a task's state (by task ID, or a conversation's latest task)")
    st.add_argument("id", help="task ID or conversation ID")
    relay_flag(st)
    st.set_defaults(fn=lambda a: _run(lambda: status(a.id, a.relay)))

    t = actions.add_parser("tail", help="stream a task's output as JSON lines until it ends (resumable)")
    t.add_argument("task_id")
    t.add_argument("--after", type=int, default=0, help="start after this output seq")
    t.add_argument("--no-follow", action="store_true", help="print what is there and stop")
    relay_flag(t)
    t.set_defaults(fn=lambda a: _run(lambda: tail(a.task_id, a.after, not a.no_follow, a.relay)))

    x = actions.add_parser("cancel", help="withdraw a task (a running one is announced to its receiver)")
    x.add_argument("task_id")
    relay_flag(x)
    x.set_defaults(fn=lambda a: _run(lambda: show(R.client(a.relay).call("/v1/cancel", {"task_id": a.task_id}))))

    tk = actions.add_parser("task", help="receiver: read one claimed task (exact text, model, effort)")
    tk.add_argument("task_id")
    relay_flag(tk)
    tk.set_defaults(fn=lambda a: _run(lambda: show(R.client(a.relay).call("/v1/task", {"task_id": a.task_id}))))

    b = actions.add_parser("bind", help="receiver: verify the exact task text (stdin) and bind its agent")
    b.add_argument("task_id")
    b.add_argument("--conversation-id", required=True)
    b.add_argument("--agent-id", required=True)
    relay_flag(b)
    b.set_defaults(fn=lambda a: _run(lambda: show(R.client(a.relay).call("/v1/bind", {
        "task_id": a.task_id, "conversation_id": a.conversation_id, "agent_id": a.agent_id, "task": stdin_text()}))))

    for kind, text in (("output", "receiver: push one output chunk (stdin) with its --seq"),
                       ("done", "receiver: finish a task (stdin: optional final answer)"),
                       ("fail", "receiver: fail a task (stdin: the reason)")):
        p = actions.add_parser(kind, help=text)
        p.add_argument("task_id")
        p.add_argument("--conversation-id", required=True, help="the task's conversation_id, from its task line")
        p.add_argument("--agent-id", help="the subagent running the task")
        if kind == "output":
            p.add_argument("--seq", type=int, required=True, help="chunk number: 1, 2, 3... per task")
        relay_flag(p)
        p.set_defaults(fn=lambda a, kind=kind: _run(lambda: push_command(a, kind)))



def _max_active(platform):
    config = store.load_config()
    value = ((config.get("platforms") or {}).get(platform or "") or {}).get("watch_max_active", 8)
    return value if isinstance(value, int) and 1 <= value <= S.MAX_HELD else 8


def _local_bundle_sha():
    path = R.settings().get("bundle")
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except (OSError, TypeError):
        return "(no bundle on this host)"


def _run(action):
    try:
        action()
    except (R.RelayError, ValueError, OSError, RuntimeError) as e:
        print(f"foreman: {e}", file=sys.stderr)
        sys.exit(1)
