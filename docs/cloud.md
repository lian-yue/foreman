# Cloud machines

`foreman cloud` runs commands on Ubuntu, Windows and macOS machines in the cloud of Cursor (renamed Grok Build in November 2026) through its [Cloud Agents API](https://docs.grok.com/build/agents-window/cloud-agent/api/endpoints). It needs a Cursor plan that includes Cloud Agents and a user API key. It works from Linux, macOS and Windows with Python 3.9+ alone. The desktop app and the `cursor-agent` / `grok` CLIs are not involved: they need not be open or installed.

## Set up

```sh
foreman cloud key                                   # asks for the key; or: echo "$KEY" | foreman cloud key
foreman cloud add ubuntu --platform ubuntu          # opens a new machine; any name, any number
foreman cloud add pc --platform windows --agent bc-…   # registers a cloud agent you already have
foreman cloud list
```

Create the key at <https://cursor.com/dashboard/api-keys>. It is kept in plain text in `keys.json` in foreman's data folder, never in the settings, logs or a repository: `~/.local/share/foreman/` on Linux and macOS (mode 600), `%USERPROFILE%\.local\share\foreman\` on Windows (protected by the profile folder's permissions). `XDG_DATA_HOME` or `FOREMAN_HOME` moves the folder. `--account NAME` on `key` and `add` keeps the machines of several Cursor accounts apart.

A new machine starts on an environment named `foreman-<platform>` without a repository, created on first use. To preinstall software, give that environment an install script in Cursor's dashboard.

## Use

| Command | Does |
| --- | --- |
| `foreman cloud run MACHINE 'COMMAND'` | Runs it in PowerShell on Windows or bash elsewhere. Returns the command's output, errors and exit code when confirmed. For 125, check stderr |
| `foreman cloud run MACHINE -f script.sh` | The same with a local script file |
| `foreman cloud files MACHINE`, `get MACHINE [PATH...] -o DIR` | Lists or fetches files the machine left in its artifacts folder (`/opt/cursor/artifacts`) |
| `foreman cloud desktop MACHINE 'TASK' -o DIR` | Has the task done on the machine's desktop and fetches a screenshot |
| `foreman cloud keepalive [MACHINE...]` | Uses all (or the named) machines now and prints how long each took |
| `foreman cloud remove NAME` | Forgets the machine here; the cloud agent stays in the account |

MACHINE is a registered name, or a platform, which means its first registered machine.

- **Check stderr before acting on 125.** A local failure before submission says `command not submitted`. Once a prompt may have reached the service, a lost reply, an interrupted wait, a different script or a missing exit code can leave the `command outcome unknown`. Both cases return 125. For an unknown outcome, use the reported agent and run IDs when available to check the original task. Do not submit it again. A disconnected event stream resumes after the last complete event without resending the prompt.
- **Output is the command's own.** Cursor has no public shell API, so foreman checks the shell tool's script and reads its result from the event stream. A command can itself exit with 125. In that case foreman also reports `exitCode=125` and the IDs on stderr. A failure while waiting for the end of the run or saving local machine state after a confirmed result produces a warning and preserves the command's code.
- **Downloads are published one file at a time.** Both `get` and `desktop` write to a temporary file beside the destination. They check the byte count against the artifact size and HTTP length whenever supplied. Only a completed download replaces the destination. If neither length is available, an early clean EOF cannot be distinguished from a complete file.
- **The folder carries over.** A command starts where the last one on that machine ended, so begin with `cd` to the folder you mean.
- **Several machines run at the same time**; each takes one command at a time (another gets `agent_busy`).
- **Ten minutes.** The machine moves a longer command to the background and its exit code is lost. Start it detached with its output in a file, and read the file with another `run` every few minutes, which also keeps the machine awake. On macOS `nohup` is not enough: what stays in the command's session ends with it, so start the work in a session of its own (for example `python3 -c 'import subprocess; subprocess.Popen(["bash", "work.sh"], start_new_session=True)'`).
- **There is no upload.** Have the machine fetch code from its Git host. Private repositories need access of their own.
- **Not reachable from outside.** The machines sit behind a NAT that gives every connection another address, so neither SSH nor open ports work directly. Cursor's desktop app can forward ports.

## Keeping machines

An idle machine sleeps, and the next command wakes it by itself. Count on about 13 minutes on every platform (the shortest measured; Cursor documents no times). The disk stays. On Ubuntu and Windows processes go on where they stopped; macOS boots again and loses them. A command takes about 9 s on a machine that is awake and up to a minute on one that slept. A process running in the background does not keep a machine awake.

Cursor deletes the disk of a machine that is [unused for 30 days](https://docs.grok.com/build/agents-window/cloud-agent/security-network#data-retention).

With machines registered, every foreman command on any host checks for machines unused for `cloud.keepalive_hours` and starts one detached process that runs `date` on them. It does not delay the command, tries a machine at most once an hour, and logs to `cloud.log` in the data folder. Nothing is installed in the operating system, so the disks can still be lost when nobody uses foreman for 30 days.

foreman leaves the file `.foreman-machine` in the machine's home and looks for it before every command:

| Found | What happens |
| --- | --- |
| The file is there | Nothing to say |
| The file is gone | The disk was cleared: a notice on stderr, a new mark, and the command runs |
| The machine is gone (deleted, archived or expired) | `run` and `desktop` open a new, empty one, with a notice, and use it. `keepalive` only reports it |

## Settings

| Key | Default | |
| --- | --- | --- |
| `cloud.keepalive` | `true` | The automatic keep-alive |
| `cloud.keepalive_hours` | `24` | Unused for this long: due |
| `cloud.timeout_seconds` | `3600` | How long `run` and `desktop` wait (`--timeout`) |
| `cloud.model` | Composer 2.5, not fast | The model of machines foreman opens; each command costs a few of its tokens |
| `cloud.api` | `https://api.cursor.com/v1` | |

CPU, memory and disk cannot be chosen; Cursor gives every machine its default size. Measured once on 2026-12-26: Ubuntu 24.04 with 4 cores, 16 GB, 272 GB disk; Windows Server 2022 with 4 cores, 16 GB, 256 GB; macOS 26 (virtual M4 Pro) with 6 cores, 10 GB, 105 GB and a Metal GPU. Windows and macOS are betas.
