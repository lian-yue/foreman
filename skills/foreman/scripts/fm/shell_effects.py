"""What a shell command writes, read from its text without running it.

A read-only run whose platform has no enforcing read-only sandbox (agy over ACP) may run a command
only when it writes nothing, or writes only inside the run's writable places. analyze() parses the
POSIX shell that agents send (pipelines, && || ; &, subshells, redirections, heredocs, command
substitutions, cd, sh -c and shell scripts) and knows the effects of common inspection and file
commands. Its Effects hold:

  targets    the places it writes: one path, or a whole folder (Target.tree)
  unbounded  effects no list of places can hold (git commit, kill, an HTTP POST)
  unknown    what the text alone cannot tell (a Python script, an expansion, an unknown program)
  scripts    material a model needs to judge the unknown parts (script files, inline code)

Only the unknown parts need a model: approval asks one and holds its answer to the same shape.
Analysis is conservative: when a construct could hide a write, it is unknown, never "read".
Tool-native state the user owns (curl's or wget's HSTS file, build caches) does not count.
"""
import os
from dataclasses import dataclass, field

MAX_DEPTH = 4                    # sh -c / scripts / command substitutions nested this deep at most
MAX_SCRIPT_BYTES = 64 * 1024     # a shell script read from disk to analyse it

# Longest first: the lexer takes the first that matches.
OPERATORS = ("&&", "||", ";;", "|&", "&>>", "<<<", "<<-", ">>", ">|", "&>", "<<", "<>", "<&", ">&",
             ";", "|", "&", "(", ")", "<", ">")
REDIRECTS = {"<", ">", ">>", ">|", "&>", "&>>", "<>", "<&", ">&", "<<", "<<-", "<<<"}
SEPARATORS = {"&&", "||", ";", "|", "|&", "&", "\n"}
DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
# Variables a command may be prefixed with: none of them runs a program or moves a write.
SAFE_ASSIGNMENTS = {"LC_ALL", "LANG", "LANGUAGE", "TZ", "NO_COLOR", "TERM", "COLUMNS", "LINES",
                    "CLICOLOR", "FORCE_COLOR", "GIT_PAGER", "PAGER"}
SAFE_PAGERS = {"", "cat"}
# Variables that change what a test run writes or which programs it starts: anything else set for
# `go test` only configures the test.
TEST_UNSAFE_ASSIGNMENTS = {"GOFLAGS", "GOCACHE", "GOTMPDIR", "GOPATH", "GOMODCACHE", "GOBIN", "GOENV",
                           "BASH_ENV", "ENV", "PATH"}
# Reserved words that open or close a compound command: what follows them is an ordinary command
# that may run (conditions and loop bodies alike), so it is analysed as one.
KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "{", "}", "!"}


@dataclass(frozen=True)
class Target:
    path: str          # absolute and normalised; symlinks are resolved by the caller
    tree: bool = False # the folder and everything inside it


@dataclass
class Effects:
    targets: list = field(default_factory=list)
    unbounded: list = field(default_factory=list)
    unknown: list = field(default_factory=list)
    scripts: list = field(default_factory=list)   # ("file", path) or ("text", label, code)

    def merge(self, other):
        for name in ("targets", "unbounded", "unknown", "scripts"):
            mine = getattr(self, name)
            mine.extend(x for x in getattr(other, name) if x not in mine)

    @property
    def read(self):
        return not (self.targets or self.unbounded or self.unknown)


@dataclass
class Word:
    text: str
    quoted: bool = False     # some part was quoted or escaped
    expands: bool = False    # holds a parameter or command expansion: its value is not in the text
    glob: bool = False       # an unquoted * ? [ or brace list: it may name several paths
    substitutions: list = field(default_factory=list)   # $( ... ) and ` ... ` bodies


@dataclass
class Token:
    kind: str                # word | op | io (descriptor before a redirection) | heredoc
    value: object


class Unparsable(ValueError):
    """The text uses shell this module does not follow; its effects are unknown."""


def analyze(command, cwd, depth=0):
    """The Effects of running `command` in folder `cwd` (None: a folder the text cannot tell)."""
    effects = Effects()
    if depth > MAX_DEPTH:
        effects.unknown.append("commands nested too deep")
        return effects
    try:
        tokens = lex(command)
    except Unparsable as exc:
        effects.unknown.append(str(exc))
        return effects
    _Walk(effects, cwd, depth).run(tokens)
    return effects


# ---------------------------------------------------------------------------------------------
# Lexer


def lex(text):
    out, heredocs, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r":
            i += 1
        elif text.startswith("\\\n", i):
            i += 2
        elif c == "#":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "\n":
            out.append(Token("op", "\n"))
            i = _heredoc_bodies(text, i + 1, heredocs)
        elif c in "<>" and text.startswith("(", i + 1):
            raise Unparsable("process substitution")
        else:
            op = next((o for o in OPERATORS if text.startswith(o, i)), None)
            if op:
                i += len(op)
                out.append(Token("op", op))
                if op in ("<<", "<<-"):
                    while i < n and text[i] in " \t":
                        i += 1
                    word, i = _word(text, i)
                    if not word.text:
                        raise Unparsable("heredoc without a delimiter")
                    doc = {"delimiter": word.text, "strip": op == "<<-", "expands": not word.quoted, "body": None}
                    heredocs.append(doc)
                    out.append(Token("heredoc", doc))
                continue
            word, i = _word(text, i)
            if i < n and text[i] in "<>" and word.text.isdigit() and not word.quoted:
                out.append(Token("io", int(word.text)))
            else:
                out.append(Token("word", word))
    for doc in heredocs:
        if doc["body"] is None:
            raise Unparsable("heredoc without a body")
    return out


def _heredoc_bodies(text, i, heredocs):
    """Consume the bodies of heredocs opened on the line that just ended."""
    for doc in heredocs:
        if doc["body"] is not None:
            continue
        lines = []
        while i < len(text):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line = text[i:end]
            i = end + 1
            line = line.lstrip("\t") if doc["strip"] else line
            if line == doc["delimiter"]:
                break
            lines.append(line)
        doc["body"] = "".join(line + "\n" for line in lines)
    return i


def _word(text, i):
    n, start = len(text), i
    parts, subs = [], []
    quoted = expands = glob = False
    brace = False
    while i < n:
        c = text[i]
        if c in " \t\r\n;&|<>()":
            break
        if c == "\\":
            if text.startswith("\\\n", i):
                i += 2
                continue
            parts.append(text[i + 1:i + 2])
            quoted = True
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise Unparsable("unterminated quote")
            parts.append(text[i + 1:end])
            quoted = True
            i = end + 1
        elif c == '"':
            quoted = True
            i += 1
            while True:
                if i >= n:
                    raise Unparsable("unterminated quote")
                d = text[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                    if text[i + 1] != "\n":
                        parts.append(text[i + 1])
                    i += 2
                elif d in "$`" and _starts_expansion(text, i):
                    i = _expansion(text, i, subs)
                    expands = True
                else:
                    parts.append(d)
                    i += 1
        elif c in "$`" and _starts_expansion(text, i):
            i = _expansion(text, i, subs)
            expands = True
        else:
            if c in "*?[":
                glob = True
            if c == "{":
                brace = True
            if c == "~" and i == start:
                rest = text[i + 1:i + 2]
                if rest in ("", "/") or rest in " \t\r\n;&|<>()":
                    parts.append(os.path.expanduser("~"))
                    i += 1
                    continue
                expands = True                        # ~user
            parts.append(c)
            i += 1
    value = "".join(parts)
    if brace and "}" in value and ("," in value or ".." in value):
        glob = True
    return Word(value, quoted, expands, glob, subs), i


def _starts_expansion(text, i):
    if text[i] == "`":
        return True
    nxt = text[i + 1:i + 2]
    return bool(nxt) and (nxt.isalnum() or nxt in "_{(@*#?$!-'\"")


def _expansion(text, i, subs):
    """Skip one $... or `...` expansion starting at i; collect command substitution bodies."""
    n = len(text)
    if text[i] == "`":
        j = i + 1
        while j < n and text[j] != "`":
            j += 2 if text[j] == "\\" else 1
        if j >= n:
            raise Unparsable("unterminated command substitution")
        subs.append(text[i + 1:j].replace("\\`", "`"))
        return j + 1
    j = i + 1
    opener = text[j]
    if opener in "({":
        closer = ")" if opener == "(" else "}"
        depth, quote, k = 0, None, j
        while k < n:
            ch = text[k]
            if quote:
                if ch == "\\" and quote == '"':
                    k += 1
                elif ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == "\\":
                k += 1
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    body = text[j + 1:k]
                    if opener == "(" and not body.startswith("("):    # $(( )) is arithmetic
                        subs.append(body)
                    return k + 1
            k += 1
        raise Unparsable("unterminated expansion")
    if opener in "'\"":                                   # $'...' and $"..."
        k = j + 1
        while k < n and text[k] != opener:
            k += 2 if text[k] == "\\" else 1
        if k >= n:
            raise Unparsable("unterminated quote")
        return k + 1
    if opener.isdigit() or opener in "@*#?$!-":
        return j + 1
    while j < n and (text[j].isalnum() or text[j] == "_"):
        j += 1
    return j


# ---------------------------------------------------------------------------------------------
# Command lists


@dataclass
class _Simple:
    words: list = field(default_factory=list)
    redirects: list = field(default_factory=list)       # (fd or None, op, Word | heredoc dict)


class _Walk:
    """Walks one command list, tracking the folders the shell may be in (cd, subshells)."""

    def __init__(self, effects, cwd, depth):
        self.effects, self.depth = effects, depth
        self.cwds = {cwd}
        self.saved = []

    def run(self, tokens):
        cmd, prev, fd, i = _Simple(), None, None, 0
        while i < len(tokens):
            t = tokens[i]
            i += 1
            if t.kind == "word":
                cmd.words.append(t.value)
            elif t.kind == "io":
                fd = t.value
            elif t.value == "(":
                if cmd.words or cmd.redirects:
                    self.effects.unknown.append("unexpected (")
                    return
                self.saved.append(set(self.cwds))
            elif t.value == ")":
                self.finish(cmd, ")", prev)
                cmd, prev = _Simple(), ")"
                if not self.saved:
                    self.effects.unknown.append("unbalanced )")
                    return
                self.cwds = self.saved.pop()
            elif t.value in SEPARATORS:
                self.finish(cmd, t.value, prev)
                cmd, prev = _Simple(), t.value
            elif t.value in REDIRECTS:
                if i >= len(tokens) or tokens[i].kind not in ("word", "heredoc"):
                    self.effects.unknown.append(f"redirection {t.value} without a target")
                    return
                cmd.redirects.append((fd, t.value, tokens[i].value))
                fd = None
                i += 1
            else:
                self.effects.unknown.append(f"shell syntax {t.value!r}")
                return
        self.finish(cmd, None, prev)
        if self.saved:
            self.effects.unknown.append("unbalanced (")

    def finish(self, cmd, sep, prev):
        if not (cmd.words or cmd.redirects):
            return
        in_pipeline = sep in ("|", "|&", "&") or prev in ("|", "|&")
        words = cmd.words
        if words and words[0].text in ("cd", "pushd") and not words[0].quoted:
            for cwd in self.folders():
                _Command(self.effects, cwd, self.depth, cmd).redirections()
            if in_pipeline:                       # runs in a subshell: the shell stays where it is
                return
            new = {self.cd_target(words[1:], cwd) for cwd in self.folders()}
            self.cwds = new if sep == "&&" else self.cwds | new
            return
        if words and words[0].text == "popd":
            self.cwds = {None}
            return
        for cwd in self.folders():
            _Command(self.effects, cwd, self.depth, cmd).run()

    def folders(self):
        """The folders the shell may be in, in a stable order (an unknown one last)."""
        return sorted(self.cwds, key=lambda c: (c is None, c or ""))

    @staticmethod
    def cd_target(args, cwd):
        args = [a for a in args if a.text not in ("-L", "-P", "-e", "-@")]
        if not args:
            return os.path.expanduser("~")
        word = args[0]
        if word.expands or word.glob or word.text == "-":
            return None
        if os.path.isabs(word.text):
            return os.path.normpath(word.text)
        return None if cwd is None else os.path.normpath(os.path.join(cwd, word.text))


class _Unknown(Exception):
    """Raised inside a command handler: this command's effects are unknown, for this reason."""


class _Command:
    """One simple command at one working folder: its redirections, its program and arguments."""

    def __init__(self, effects, cwd, depth, simple):
        self.effects, self.cwd, self.depth, self.simple = effects, cwd, depth, simple
        self.stdin = None                             # heredoc / here-string text, when given

    # -- recording ---------------------------------------------------------------------------

    def unknown(self, reason):
        if reason not in self.effects.unknown:
            self.effects.unknown.append(reason)

    def unbounded(self, reason):
        if reason not in self.effects.unbounded:
            self.effects.unbounded.append(reason)

    def place(self, word):
        """The absolute path a word names, or None when the text cannot tell."""
        if word.expands:
            return None
        text = word.text
        if not os.path.isabs(text):
            if self.cwd is None:
                return None
            text = os.path.join(self.cwd, text)
        return os.path.normpath(text)

    def write(self, word, tree=False):
        if not word.expands and word.text in DEVICES:
            return
        target = None if word.expands else target_of(word.text, self.cwd, tree, word.glob)
        if target is None:
            raise _Unknown(f"writes a place named by an expansion ({word.text or '?'})")
        if target not in self.effects.targets:
            self.effects.targets.append(target)

    def script(self, item):
        if item not in self.effects.scripts:
            self.effects.scripts.append(item)

    def nested(self, text, cwd=None):
        self.effects.merge(analyze(text, self.cwd if cwd is None else cwd, self.depth + 1))

    # -- running -----------------------------------------------------------------------------

    def run(self):
        try:
            self.redirections()
            words = list(self.simple.words)
            while words and words[0].text in KEYWORDS and not words[0].quoted:
                words.pop(0)
            for word in words:
                for body in word.substitutions:
                    self.nested(body)
            prefix = []
            while words and "=" in words[0].text and _is_name(words[0].text.partition("=")[0]):
                prefix.append(words.pop(0))
            check = self.test_assignment if _runs_tests(words) else self.assignment
            for word in prefix:
                name = word.text.partition("=")[0]
                if words or not name.islower():   # passed to the command, or may be in the environment
                    check(word)
            if words:
                self.dispatch(words)
        except _Unknown as exc:
            self.unknown(str(exc))

    def redirections(self):
        try:
            for fd, op, target in self.simple.redirects:
                if op in ("<<", "<<-"):
                    self.stdin = target["body"]
                    if target["expands"] and ("$" in target["body"] or "`" in target["body"]):
                        self.stdin = None             # its text is not what the program reads
                elif op == "<<<":
                    self.stdin = None if target.expands else target.text
                    for body in target.substitutions:
                        self.nested(body)
                elif op == "<":
                    pass
                elif op in ("<&", ">&"):
                    if target.text.isdigit() or target.text == "-":
                        continue
                    if op == "<&":
                        raise _Unknown(f"redirection <&{target.text}")
                    self.write(target)                # >&file: both outputs to the file
                else:                                 # > >> >| &> &>> <>
                    self.write(target)
        except _Unknown as exc:
            self.unknown(str(exc))

    def assignment(self, word):
        name, _, value = word.text.partition("=")
        if name not in SAFE_ASSIGNMENTS:
            raise _Unknown(f"sets {name} for the command")
        if name in ("GIT_PAGER", "PAGER") and (word.expands or value not in SAFE_PAGERS):
            raise _Unknown(f"sets {name} for the command")

    def test_assignment(self, word):
        name = word.text.partition("=")[0]
        if name in TEST_UNSAFE_ASSIGNMENTS or name.startswith(("LD_", "DYLD_")):
            raise _Unknown(f"sets {name} for the command")

    def dispatch(self, words):
        head = words[0]
        if head.expands:
            raise _Unknown("the program is named by an expansion")
        name = head.text
        if "/" in name:
            base = os.path.basename(name)
            if os.path.dirname(name) in ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/sbin", "/usr/sbin"):
                name = base
            else:
                path = self.place(head)
                if path:
                    self.script(("file", path))
                raise _Unknown(f"runs the program {head.text}")
        handler = HANDLERS.get(name)
        if handler is None and _python(name):
            handler = _interpreter
        if handler is None:
            raise _Unknown(f"unknown program {name}")
        handler(self, name, words[1:])

    def effects_of(self, words):
        """The effects of a command given as words (wrappers, find -exec, xargs), apart."""
        sub = _Command(Effects(), self.cwd, self.depth, _Simple(list(words)))
        sub.stdin = self.stdin
        try:
            sub.dispatch(list(words))
        except _Unknown as exc:
            sub.unknown(str(exc))
        return sub.effects


def target_of(text, cwd, tree=False, pattern=None):
    """The Target a written path names, relative to cwd (None: a folder the text cannot tell).
    A pattern (glob, brace list, or a trailing /**) stands for everything inside its fixed leading
    folder, since every path it matches lies there."""
    if pattern is None:
        pattern = any(ch in text for ch in "*?[{")
    if pattern:
        fixed = []
        for part in text.split("/"):
            if any(ch in part for ch in "*?[{"):
                break
            fixed.append(part)
        text, tree = "/".join(fixed) or ("/" if text.startswith("/") else "."), True
    if text.startswith("~"):
        text = os.path.expanduser(text)
    if not os.path.isabs(text):
        if cwd is None:
            return None
        text = os.path.join(cwd, text)
    return Target(os.path.normpath(text), tree)


def _is_name(text):
    return bool(text) and (text[0].isalpha() or text[0] == "_") and all(c.isalnum() or c == "_" for c in text)


def _python(name):
    return name == "python" or (name.startswith("python") and name[6:].replace(".", "").isdigit())


# ---------------------------------------------------------------------------------------------
# Options


def options(args, short_arg="", long_arg=(), first_positional_ends=False):
    """Split arguments into ([(flag, value Word | None)], [positional Words]). Short flags may be
    bundled (-sSL); one that takes a value takes the rest of its bundle (-ofile) or the next word.
    Long flags take --name=value, or the next word when listed in long_arg. An argument that is an
    expansion could be any flag, so it makes the command unknown. A glob is taken for file names."""
    flags, positional, i = [], [], 0
    while i < len(args):
        w = args[i]
        t = w.text
        if w.expands:
            raise _Unknown("an argument is an expansion")
        if t == "--":
            positional.extend(args[i + 1:])
            break
        if t.startswith("--") and len(t) > 2:
            name, eq, value = t.partition("=")
            if eq:
                flags.append((name, Word(value)))
            elif name in long_arg and i + 1 < len(args):
                i += 1
                flags.append((name, args[i]))
            else:
                flags.append((name, None))
        elif t.startswith("-") and len(t) > 1 and not w.glob:
            for j, ch in enumerate(t[1:], 1):
                if ch in short_arg:
                    if j + 1 < len(t):
                        flags.append(("-" + ch, Word(t[j + 1:])))
                    elif i + 1 < len(args):
                        i += 1
                        flags.append(("-" + ch, args[i]))
                    else:
                        flags.append(("-" + ch, None))
                    break
                flags.append(("-" + ch, None))
        else:
            positional.append(w)
            if first_positional_ends:
                positional.extend(args[i + 1:])
                break
        i += 1
    return flags, positional


def _value_word(value, what):
    if value is None or value.expands:
        raise _Unknown(f"{what} without a plain value")
    return value


# ---------------------------------------------------------------------------------------------
# Programs. A handler records effects on the _Command or raises _Unknown.

# No option of these writes a file, runs a program or changes the system.
READERS = {
    "cat", "head", "tail", "wc", "ls", "pwd", "echo", "printf", "true", "false", ":", "which", "whereis",
    "type", "stat", "du", "df", "basename", "dirname", "realpath", "readlink", "cmp", "diff", "comm",
    "nl", "cut", "tr", "paste", "column", "fold", "fmt", "expand", "unexpand", "rev", "tac", "od",
    "hexdump", "strings", "md5", "md5sum", "shasum", "sha1sum", "sha256sum", "sha512sum", "cksum",
    "b2sum", "uname", "whoami", "id", "groups", "printenv", "test", "[", "seq", "sleep", "grep",
    "egrep", "fgrep", "jq", "nproc", "sw_vers", "arch", "locale", "getconf", "ps", "pgrep", "uptime",
    "ping", "dig", "nslookup", "host", "whois", "wait", "exit", "return", "read", "unset", "shift",
    "look", "join", "numfmt", "factor", "lsof", "netstat", "vm_stat", "[[", "for", "select",
}


def _reads(cmd, name, args):
    pass


def _forbidding(*bad):
    """A reader except for flags that run programs or write files."""
    def handler(cmd, name, args):
        for a in args:
            if a.expands:
                raise _Unknown("an argument is an expansion")
            if any(a.text == b or a.text.startswith(b + "=") for b in bad):
                raise _Unknown(f"{name} {a.text}")
    return handler


def _date(cmd, name, args):
    """date prints unless given an operand that is not a +format (it then sets the clock);
    BSD date -j never sets it."""
    flags, positional = options(args, "dfrvIz", ("--date", "--reference", "--file"))
    if any(f == "-j" for f, _ in flags):
        return
    if any(f in ("-s", "--set") for f, _ in flags) or any(not w.text.startswith("+") for w in positional):
        cmd.unbounded("date sets the clock")


def _hostname(cmd, name, args):
    if any(not a.text.startswith("-") for a in args):
        cmd.unbounded("hostname sets the host name")


def _sort(cmd, name, args):
    flags, _ = options(args, "okStT", ("--output", "--key", "--field-separator", "--buffer-size",
                                       "--temporary-directory", "--parallel", "--compress-program", "--files0-from",
                                       "--sort", "--random-source", "--batch-size"))
    for flag, value in flags:
        if flag in ("-o", "--output"):
            cmd.write(_value_word(value, "sort -o"))
        elif flag == "--compress-program":
            raise _Unknown("sort --compress-program runs a program")


def _second_positional_writes(cmd, name, args):
    """uniq [in [out]], xxd [in [out]]."""
    _, positional = options(args, "fsw" if name == "uniq" else "cglosn")
    if len(positional) > 1:
        cmd.write(positional[1])


def _tree(cmd, name, args):
    flags, _ = options(args, "LPIo", ("--filelimit", "--timefmt", "--charset"))
    for flag, value in flags:
        if flag == "-o":
            cmd.write(_value_word(value, "tree -o"))
        elif flag == "-R":
            raise _Unknown("tree -R writes listings in every folder")


def _file(cmd, name, args):
    if any(a.text in ("-C", "--compile") for a in args):
        raise _Unknown("file -C writes a magic file")


def _sed_script_safe(script):
    """A sed script of printing, deleting and substituting commands only: no w, W, e, r, R and
    no s///w or s///e. Anything this does not recognise is unknown, not safe."""
    import re
    address = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/[IM]*|\\(.)(?:(?!\1).|\\.)*\1[IM]*|\d+~\d+)"
    simple = r"[pPdDqQ=nNgGhHxlz]\d*|[{}]"
    for part in re.split(r"[;\n]", script):
        part = part.strip()
        if not part:
            continue
        m = re.match(rf"^(?:{address}(?:\s*,\s*(?:{address}|[+~]\d+))?)?\s*!?\s*", part)
        rest = part[m.end():] if m else part
        if re.fullmatch(simple, rest):
            continue
        sub = re.fullmatch(r"([sy])(.)((?:(?!\2).|\\.)*)\2((?:(?!\2).|\\.)*)\2([gpiImM0-9]*)", rest)
        if sub and sub.group(2) not in "\\\n":
            continue
        return False
    return True


def _sed(cmd, name, args):
    flags, positional = options(args, "efl", ("--expression", "--file", "--line-length", "--in-place"))
    scripts, in_place = [], False
    for flag, value in flags:
        if flag in ("-e", "--expression"):
            scripts.append(_value_word(value, "sed -e").text)
        elif flag in ("-f", "--file"):
            raise _Unknown("sed runs a script file")
        elif flag in ("-i", "-I", "--in-place"):
            in_place = True
    # -i takes an optional attached suffix (GNU) or a separate one (BSD: sed -i '' ...).
    raw = [a.text for a in args]
    if in_place and any(t in ("-i", "-I") for t in raw):
        k = max(j for j, t in enumerate(raw) if t in ("-i", "-I"))
        nxt = args[k + 1] if k + 1 < len(args) else None
        if nxt is not None and (nxt.text == "" or nxt.text.startswith(".")) and nxt in positional:
            positional.remove(nxt)
    if not scripts:
        if not positional:
            raise _Unknown("sed without a script")
        scripts.append(positional.pop(0).text)
    if not all(_sed_script_safe(s) for s in scripts):
        raise _Unknown("sed script may write or run commands")
    if in_place:
        if not positional:
            raise _Unknown("sed -i without files")
        for w in positional:
            cmd.write(w)


def _awk(cmd, name, args):
    import re
    flags, positional = options(args, "Fvfie", ("--field-separator", "--assign", "--file", "--include",
                                                 "--source", "--load"))
    program, in_place = None, False
    for flag, value in flags:
        if flag in ("-f", "--file", "-l", "--load", "-E", "--exec"):
            raise _Unknown(f"awk {flag} loads a program")
        if flag in ("-i", "--include"):
            if value is not None and value.text == "inplace":
                in_place = True
            else:
                raise _Unknown(f"awk {flag} loads a program")
        if flag in ("-e", "--source"):
            program = _value_word(value, "awk -e").text
    if program is None:
        if not positional:
            raise _Unknown("awk without a program")
        program = positional.pop(0).text
    if re.search(r"system|getline|close|[|>]|@load|@include", program):
        raise _Unknown("awk program may write or run commands")
    if in_place:
        for w in positional:
            if "=" not in w.text:
                cmd.write(w)


FIND_ACTIONS_EXEC = ("-exec", "-execdir", "-ok", "-okdir")
FIND_ACTIONS_FILE = ("-fprint", "-fprint0", "-fprintf", "-fls")


def _find(cmd, name, args):
    i, starts = 0, []
    while i < len(args) and args[i].text in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x", "-f"):
        i += 2 if args[i].text == "-f" else 1
    while i < len(args) and not (args[i].text.startswith("-") or args[i].text in ("(", "!", ")")):
        starts.append(args[i])
        i += 1
    starts = starts or [Word(".")]
    while i < len(args):
        a = args[i]
        if a.expands:
            raise _Unknown("an argument is an expansion")
        if a.text in FIND_ACTIONS_EXEC:
            end = next((j for j in range(i + 1, len(args)) if args[j].text in (";", "+")), None)
            if end is None:
                raise _Unknown(f"find {a.text} without an end")
            sub = cmd.effects_of(args[i + 1:end])
            if sub.unbounded:
                cmd.effects.merge(sub)
            elif not sub.read:
                raise _Unknown(f"find {a.text} runs a command that may write")
            i = end + 1
            continue
        if a.text == "-delete":
            for s in starts:
                cmd.write(s, tree=True)
        elif a.text in FIND_ACTIONS_FILE:
            if i + 1 >= len(args):
                raise _Unknown(f"find {a.text} without a file")
            cmd.write(args[i + 1])
            i += 1
        i += 1


def _fd(cmd, name, args):
    for i, a in enumerate(args):
        if a.expands:
            raise _Unknown("an argument is an expansion")
        if a.text in ("-x", "--exec", "-X", "--exec-batch") or a.text.startswith(("--exec=", "--exec-batch=")):
            sub = cmd.effects_of(args[i + 1:])
            if not sub.read:
                raise _Unknown(f"fd {a.text} runs a command that may write")
            return


def _xargs(cmd, name, args):
    _, command = options(args, "nLPsdEIaJR", ("--max-args", "--max-lines", "--max-procs", "--max-chars",
                                               "--delimiter", "--eof", "--replace", "--arg-file"),
                         first_positional_ends=True)
    command = command or [Word("echo")]
    if command[0].text not in READERS:
        # The names xargs adds could be options or targets of the command it runs.
        raise _Unknown(f"xargs runs {command[0].text} with arguments from its input")
    sub = cmd.effects_of(command)
    if not sub.read:
        raise _Unknown(f"xargs runs {command[0].text}")


GIT_READS = {
    "log", "show", "diff", "status", "blame", "annotate", "rev-parse", "ls-files", "ls-tree", "ls-remote",
    "cat-file", "describe", "shortlog", "rev-list", "merge-base", "for-each-ref", "name-rev", "show-ref",
    "show-branch", "version", "help", "var", "grep", "whatchanged", "cherry", "range-diff", "count-objects",
    "check-ignore", "check-attr", "diff-tree", "diff-files", "diff-index", "verify-commit", "verify-tag",
    "check-ref-format", "show-index", "merge-tree", "get-tar-commit-id", "--version", "--help",
}
GIT_BAD_FLAGS = ("--output", "--ext-diff", "--open-files-in-pager", "-O")
GIT_LISTERS = {  # subcommand: (words that make it a listing, flags that change something)
    "branch": ({"-l", "--list", "-a", "--all", "-r", "--remotes", "--contains", "--no-contains", "--merged",
                "--no-merged", "--points-at", "--show-current", "-v", "-vv", "--verbose", "--format", "--sort",
                "--column", "--no-column", "--color", "--no-color", "-i", "--ignore-case", "--abbrev"},
               {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
                "--set-upstream-to", "--unset-upstream", "--edit-description", "-t", "--track", "--create-reflog"}),
    "tag": ({"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "-n",
             "--sort", "--format", "--column", "--no-column", "--color", "-i", "--ignore-case", "-v", "--verify"},
            {"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-u", "--local-user", "-m", "--message",
             "-F", "--file", "-f", "--force", "-e", "--edit", "--create-reflog"}),
}


def _git(cmd, name, args):
    i, cwd = 0, cmd.cwd
    while i < len(args) and args[i].text.startswith("-") and args[i].text not in ("--version", "--help"):
        a = args[i]
        if a.expands:
            raise _Unknown("an argument is an expansion")
        if a.text == "-C":
            if i + 1 >= len(args) or args[i + 1].expands:
                raise _Unknown("git -C without a plain folder")
            cwd = cmd.place(args[i + 1])
            if cwd is None:
                raise _Unknown("git -C folder the text cannot tell")
            i += 2
            continue
        if a.text in ("--no-pager", "-P", "--paginate", "-p", "--no-optional-locks", "--literal-pathspecs",
                      "--no-replace-objects", "--bare") or a.text.startswith(("--git-dir=", "--work-tree=")):
            i += 1
            continue
        raise _Unknown(f"git {a.text}")                      # -c, --exec-path ... may run programs
    if i >= len(args):
        return
    sub, rest = args[i].text, args[i + 1:]
    for a in rest:
        if a.expands:
            raise _Unknown("an argument is an expansion")
    texts = [a.text for a in rest]
    if sub in GIT_READS:
        for t in texts:
            if any(t == b or t.startswith(b + "=") or (b == "-O" and t.startswith("-O")) for b in GIT_BAD_FLAGS):
                raise _Unknown(f"git {sub} {t}")
        return
    if sub in GIT_LISTERS:
        listing, changing = GIT_LISTERS[sub]
        flags = {t.split("=")[0] for t in texts if t.startswith("-")}
        if flags & changing or (any(not t.startswith("-") for t in texts) and not flags & listing):
            cmd.unbounded(f"git {sub} changes the repository")
        return
    words = [t for t in texts if not t.startswith("-")]
    first = words[0] if words else ""
    reads = {
        "remote": not texts or first in ("show", "get-url") or texts in (["-v"], ["--verbose"]),
        "config": bool({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"} & set(texts))
                  or first in ("get", "list"),
        "stash": first in ("list", "show"),
        "worktree": first == "list",
        "reflog": not words or first in ("show", "exists"),
        "notes": first in ("list", "show"),
        "submodule": first in ("status", "summary"),
        "symbolic-ref": len(words) <= 1 and not {"-d", "--delete"} & set(texts),
    }
    if sub in reads:
        if not reads[sub]:
            cmd.unbounded(f"git {sub} changes the repository")
        return
    cmd.unbounded(f"git {sub} changes the repository or a remote")


def _runs_tests(words):
    return len(words) > 1 and not words[0].expands and words[0].text == "go" and words[1].text == "test"


# go test flags (also as -test.<name>) that name a file it writes, and ones that start another program.
GO_TEST_OUTPUTS = {"o", "coverprofile", "cpuprofile", "memprofile", "blockprofile", "mutexprofile", "trace"}
GO_TEST_PROFILES = GO_TEST_OUTPUTS - {"o"}       # relative to -outputdir when one is given
GO_TEST_PROGRAMS = {"exec", "toolexec"}


def _go_test(cmd, args):
    """go test builds into the build cache and the temp folder and runs the tests. A test run
    counts as a read: a read-only run may run tests, and what the test code writes is not
    counted. Only the files its own options name are writes."""
    outputs, outputdir, binary, i, test_binary = [], None, False, 0, False
    while i < len(args):
        w = args[i]
        if w.expands:
            raise _Unknown("an argument is an expansion")
        i += 1
        if not w.text.startswith("-") or w.text == "-":
            continue                                  # a package, or a flag's separate value
        name, eq, value = w.text.lstrip("-").partition("=")
        if name == "args":
            test_binary = True                        # the rest goes to the test binary
            continue
        if test_binary and not name.startswith("test."):
            continue                                  # the tests' own flags
        name = name.removeprefix("test.")
        if name in GO_TEST_PROGRAMS:
            raise _Unknown(f"go test -{name} runs another program")
        if name == "fuzz":
            raise _Unknown("go test -fuzz saves failing inputs under the package's testdata")
        if name == "c":
            binary = value.lower() not in ("false", "0")
            continue
        if name not in GO_TEST_OUTPUTS | {"outputdir", "pkgdir", "mod"}:
            continue
        if eq:
            arg = Word(value)
        elif i < len(args):
            arg, i = args[i], i + 1
        else:
            continue
        if arg.expands:
            raise _Unknown(f"go test -{name} names a place by an expansion")
        if name == "mod":
            if arg.text == "mod":
                raise _Unknown("go test -mod=mod may update go.mod and go.sum")
        elif name == "outputdir":
            outputdir = arg
        elif name == "pkgdir":
            cmd.write(arg, tree=True)
        else:
            outputs.append((name, arg))
    for name, arg in outputs:
        if name in GO_TEST_PROFILES and outputdir is not None and not os.path.isabs(arg.text):
            arg = Word(os.path.join(outputdir.text, arg.text), glob=arg.glob)
        cmd.write(arg)
    if binary and not any(name == "o" for name, _ in outputs):
        cmd.write(Word("."), tree=True)               # <package>.test in the current folder


def _go(cmd, name, args):
    sub = args[0].text if args else ""
    rest = [a.text for a in args[1:]]
    if sub in ("version", "list", "doc", "vet", "help"):
        return
    if sub == "test" and not args[0].expands:
        return _go_test(cmd, args[1:])
    if sub == "env" and not {"-w", "-u"} & set(rest):
        return
    if sub == "mod" and rest[:1] in (["graph"], ["why"], ["verify"]):
        return
    raise _Unknown(f"go {sub} may build, run or write")


def _version_only(*reading):
    def handler(cmd, name, args):
        texts = [a.text for a in args]
        if texts and (texts[0] in reading or texts in (["--version"], ["-V"], ["-v"], ["version"])):
            return
        raise _Unknown(f"{name} {' '.join(texts[:2])}".strip())
    return handler


def _interpreter(cmd, name, args):
    texts = [a.text for a in args]
    if texts in (["--version"], ["-V"], ["-v"], ["version"]):
        return
    flags = {"python": ("-c", "-m"), "node": ("-e", "--eval", "-p", "--print"), "ruby": ("-e",),
             "perl": ("-e", "-E"), "deno": ("eval",), "bun": ("-e", "--eval"), "php": ("-r",), "lua": ("-e",)}
    kind = "python" if _python(name) else name
    for i, a in enumerate(args):
        if a.text in flags.get(kind, ()) and i + 1 < len(args):
            cmd.script(("text", f"{name} {a.text}", args[i + 1].text))
            raise _Unknown(f"{name} runs inline code")
        if not a.text.startswith("-") or a.text == "-":
            if a.text == "-" or a.text == "":
                break
            path = cmd.place(a)
            if path:
                cmd.script(("file", path))
            raise _Unknown(f"{name} runs {a.text}")
    if cmd.stdin is not None:
        cmd.script(("text", f"{name} input", cmd.stdin))
    raise _Unknown(f"{name} runs code from its input")


def _shell(cmd, name, args):
    """sh -c / a shell script / a heredoc for the shell: the same analysis, one level deeper."""
    for i, a in enumerate(args):
        if a.text == "-c" or (a.text.startswith("-") and "c" in a.text[1:] and not a.text.startswith("--")):
            if i + 1 >= len(args) or args[i + 1].expands:
                raise _Unknown(f"{name} -c without plain commands")
            cmd.nested(args[i + 1].text)
            return
        if a.text.startswith(("-", "+")) or (i > 0 and args[i - 1].text in ("-o", "+o", "-O", "+O")):
            continue
        _run_script_file(cmd, name, a)
        return
    if cmd.stdin is None:
        raise _Unknown(f"{name} runs commands from its input")
    cmd.nested(cmd.stdin)


def _run_script_file(cmd, name, word):
    path = cmd.place(word)
    if path is None or not os.path.isfile(path):
        raise _Unknown(f"{name} runs {word.text}, which the text cannot show")
    try:
        if os.path.getsize(path) > MAX_SCRIPT_BYTES:
            raise _Unknown(f"{name} runs {word.text}, too long to read")
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        raise _Unknown(f"{name} runs {word.text}, which cannot be read")
    before = len(cmd.effects.unknown)
    cmd.nested(text, cwd=cmd.cwd)
    if len(cmd.effects.unknown) > before:
        cmd.script(("file", path))


def _source(cmd, name, args):
    if not args:
        raise _Unknown(f"{name} without a file")
    _run_script_file(cmd, name, args[0])


def _eval(cmd, name, args):
    if any(a.expands for a in args):
        raise _Unknown("eval of an expansion")
    cmd.nested(" ".join(a.text for a in args))


def _export(cmd, name, args):
    for a in args:
        if a.text.startswith("-"):
            continue
        var = a.text.partition("=")[0]
        if var not in SAFE_ASSIGNMENTS:
            raise _Unknown(f"{name} {var} changes later commands")


def _set(cmd, name, args):
    pass                                  # shell options and positional parameters


def _wrapper(skip_values=()):
    """command, nice, time, timeout, nohup, stdbuf, env ...: the command they run decides."""
    def handler(cmd, name, args):
        i = 0
        if name == "timeout":
            while i < len(args) and args[i].text.startswith("-"):
                i += 2 if args[i].text in ("-s", "--signal", "-k", "--kill-after") else 1
            i += 1                                          # the duration
        while i < len(args) and args[i].text.startswith("-"):
            if name == "command" and args[i].text in ("-v", "-V"):
                return
            i += 2 if args[i].text in skip_values else 1
        if name == "env":
            while i < len(args) and "=" in args[i].text and _is_name(args[i].text.partition("=")[0]):
                cmd.assignment(args[i])
                i += 1
        if name == "nohup":
            raise _Unknown("nohup may write nohup.out")
        if i >= len(args):
            return
        cmd.effects.merge(cmd.effects_of(args[i:]))
    return handler


def _curl(cmd, name, args):
    flags, positional = options(
        args, "HAemrbuxYyzCwoDcEKdFTXt",
        ("--header", "--user-agent", "--referer", "--max-time", "--connect-timeout", "--retry", "--retry-delay",
         "--retry-max-time", "--range", "--cookie", "--user", "--proxy", "--resolve", "--connect-to", "--write-out",
         "--output", "--output-dir", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr",
         "--etag-save", "--etag-compare", "--libcurl", "--config", "--data", "--data-raw", "--data-binary",
         "--data-urlencode", "--data-ascii", "--form", "--form-string", "--upload-file", "--request", "--json",
         "--cacert", "--capath", "--cert", "--key", "--max-filesize", "--limit-rate", "--speed-limit",
         "--speed-time", "--time-cond", "--proto", "--proto-redir", "--max-redirs", "--continue-at", "--interface",
         "--dns-servers", "--doh-url", "--url", "--telnet-option", "--quote", "--hsts", "--alt-svc", "--netrc-file",
         "--unix-socket", "--abstract-unix-socket", "--noproxy", "--proxy-user", "--happy-eyeballs-timeout-ms",
         "--expect100-timeout", "--keepalive-time", "--parallel-max"))
    plain = {"-s", "-S", "-f", "-L", "-I", "-i", "-v", "-k", "-g", "-G", "-4", "-6", "-q", "-N", "-Z", "-n", "-j",
             "-R", "-J", "-#", "-l", "-0", "-1", "-2", "-3", "--fail", "--fail-with-body", "--silent",
             "--show-error", "--location", "--location-trusted", "--head", "--include", "--verbose", "--insecure",
             "--compressed", "--http1.0", "--http1.1", "--http2", "--http2-prior-knowledge", "--http3",
             "--http3-only", "--globoff", "--get", "--ipv4", "--ipv6", "--no-progress-meter", "--raw",
             "--no-buffer", "--tcp-nodelay", "--ssl-reqd", "--fail-early", "--path-as-is", "--remote-header-name",
             "--remote-time", "--no-keepalive", "--no-sessionid", "--disable", "--progress-bar", "--list-only",
             "--parallel", "--create-dirs", "--retry-all-errors", "--retry-connrefused", "--no-clobber",
             "--tlsv1.2", "--tlsv1.3", "--ssl", "--no-alpn", "--no-npn", "--styled-output", "--no-styled-output"}
    reading = {"-H", "-A", "-e", "-m", "-r", "-b", "-u", "-x", "-Y", "-y", "-z", "-C", "-E", "-t", "--header",
               "--user-agent", "--referer", "--max-time", "--connect-timeout", "--retry", "--retry-delay",
               "--retry-max-time", "--range", "--cookie", "--user", "--proxy", "--resolve", "--connect-to",
               "--cacert", "--capath", "--cert", "--key", "--max-filesize", "--limit-rate", "--speed-limit",
               "--speed-time", "--time-cond", "--proto", "--proto-redir", "--max-redirs", "--continue-at",
               "--interface", "--dns-servers", "--doh-url", "--etag-compare", "--noproxy", "--proxy-user",
               "--unix-socket", "--abstract-unix-socket", "--happy-eyeballs-timeout-ms", "--expect100-timeout",
               "--keepalive-time", "--parallel-max", "--netrc-file", "--telnet-option"}
    writing = {"-o": True, "--output": True, "-D": True, "--dump-header": True, "-c": True, "--cookie-jar": True,
               "--trace": True, "--trace-ascii": True, "--stderr": True, "--etag-save": True, "--libcurl": True,
               "--hsts": True, "--alt-svc": True}
    data = {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii", "-F", "--form",
            "--form-string", "-T", "--upload-file", "--json"}
    get, sends, remote_name, out_dir, urls = False, False, False, None, []
    for flag, value in flags:
        if flag in plain:
            get = get or flag in ("-G", "--get")
        elif flag in reading:
            pass
        elif flag in ("-w", "--write-out"):
            if value is not None and "%output{" in value.text:
                raise _Unknown("curl --write-out writes a file")
        elif flag in writing:
            v = _value_word(value, f"curl {flag}")
            if v.text != "-" and not (flag in ("--hsts", "--alt-svc")):
                cmd.write(v)
        elif flag in ("-O", "--remote-name", "--remote-name-all"):
            remote_name = True
        elif flag == "--output-dir":
            out_dir = _value_word(value, "curl --output-dir")
        elif flag == "--url":
            urls.append(_value_word(value, "curl --url").text)
        elif flag in data:
            sends = True
        elif flag in ("-X", "--request"):
            method = _value_word(value, "curl -X").text.upper()
            if method not in ("GET", "HEAD", "OPTIONS"):
                cmd.unbounded(f"curl sends a {method} request")
        elif flag in ("-K", "--config", "-q"):
            raise _Unknown(f"curl {flag} reads options from a file")
        else:
            raise _Unknown(f"curl {flag}")
    urls += [w.text for w in positional]
    if sends and not get:
        cmd.unbounded("curl sends data")
    if remote_name:
        for url in urls:
            leaf = url.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]
            if not leaf or ("://" in url and url.split("://", 1)[1].count("/") == 0):
                raise _Unknown("curl -O without a file name in the URL")
            base = out_dir.text if out_dir else "."
            cmd.write(Word(os.path.join(base, leaf)))


def _wget(cmd, name, args):
    flags, positional = options(args, "OoaPTtUe", ("--output-document", "--output-file", "--append-output",
                                                   "--directory-prefix", "--timeout", "--tries", "--user-agent",
                                                   "--header", "--execute"))
    plain = {"-q", "--quiet", "-S", "--server-response", "--spider", "-4", "-6", "--no-check-certificate",
             "-nv", "--no-verbose", "-v", "--verbose", "--timeout", "-T", "-t", "--tries", "-U", "--user-agent",
             "--header", "-n", "--max-redirect", "--no-hsts", "--https-only", "-N", "--content-on-error"}
    document, prefix, spider = None, None, False
    for flag, value in flags:
        if flag in ("-O", "--output-document"):
            document = _value_word(value, "wget -O")
        elif flag in ("-o", "--output-file", "-a", "--append-output"):
            cmd.write(_value_word(value, f"wget {flag}"))
        elif flag in ("-P", "--directory-prefix"):
            prefix = _value_word(value, "wget -P")
        elif flag == "--spider":
            spider = True
        elif flag in ("-e", "--execute"):
            raise _Unknown("wget -e runs a wgetrc command")
        elif flag not in plain and not flag.startswith(("--max-redirect", "--timeout", "--tries", "--header",
                                                        "--user-agent")):
            raise _Unknown(f"wget {flag}")
    if spider:
        return
    if document is not None:
        if document.text != "-":
            cmd.write(document)
        return
    for w in positional:
        leaf = w.text.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if "://" in w.text and w.text.split("://", 1)[1].count("/") == 0:
            leaf = "index.html"
        cmd.write(Word(os.path.join(prefix.text if prefix else ".", leaf or "index.html")))


def _writes_positionals(short_arg="", long_arg=(), recursive=(), keep_first=0):
    """mkdir, touch, rm, rmdir, tee, chmod, chown, chgrp, truncate, unlink, shred: every
    positional (after the first `keep_first`: a mode or an owner) is written."""
    def handler(cmd, name, args):
        flags, positional = options(args, short_arg, long_arg)
        tree = any(f in recursive for f, _ in flags)
        keep = keep_first if not any(f == "--reference" for f, _ in flags) else 0
        if name == "truncate" and any(f in ("-r", "--reference") for f, _ in flags):
            keep = 0
        targets = positional[keep:]
        if not targets:
            raise _Unknown(f"{name} without plain targets")
        for w in targets:
            cmd.write(w, tree=tree)
            if name == "mkdir" and any(f in ("-p", "--parents") for f, _ in flags):
                _missing_parents(cmd, w)
    return handler


def _missing_parents(cmd, word):
    path = cmd.place(word)
    if path is None:
        return
    parent = os.path.dirname(path)
    while parent and not os.path.exists(parent) and parent != os.path.dirname(parent):
        cmd.write(Word(parent))
        parent = os.path.dirname(parent)


def _copy_like(cmd, name, args):
    """cp, mv, ln, install: the destination (and for mv the sources) are written."""
    flags, positional = options(args, "tSmogb" if name == "install" else "tS",
                                ("--target-directory", "--suffix", "--mode", "--owner", "--group", "--backup",
                                 "--preserve", "--no-preserve", "--sparse", "--reflink"))
    target = next((v for f, v in flags if f in ("-t", "--target-directory")), None)
    if name == "install" and any(f in ("-d", "--directory") for f, _ in flags):
        for w in positional:
            cmd.write(w)
        return
    if target is None:
        if name == "ln" and len(positional) == 1:
            target = Word(".")
        elif len(positional) < 2:
            raise _Unknown(f"{name} without a destination")
        else:
            target = positional.pop()
    cmd.write(_value_word(target, f"{name} destination"), tree=True)
    if name == "mv":
        for w in positional:
            cmd.write(w, tree=True)


def _dd(cmd, name, args):
    for a in args:
        if a.text.startswith("of="):
            cmd.write(Word(a.text[3:], a.quoted, a.expands, a.glob))


def _tar(cmd, name, args):
    if not args:
        raise _Unknown("tar without options")
    texts = [a.text for a in args]
    first = texts[0]
    bundled = first if not first.startswith("-") else ""
    letters = set(bundled) | {c for t in texts if t.startswith("-") and not t.startswith("--") for c in t[1:]}
    longs = {t.split("=")[0] for t in texts if t.startswith("--")}
    archive = None
    for i, t in enumerate(texts):
        if t.startswith("--file="):
            archive = Word(t.split("=", 1)[1])
        elif (t == "--file" or (t.startswith("-") and not t.startswith("--") and t.endswith("f"))) and i + 1 < len(args):
            archive = args[i + 1]
    if archive is None and "f" in bundled:
        rest = [a for a in args[1:] if not a.text.startswith("-")]
        archive = rest[0] if rest else None
    if letters & {"t"} or "--list" in longs:
        return
    if letters & {"c", "r", "u"} or longs & {"--create", "--append", "--update"}:
        if archive is None or archive.text == "-":
            return
        cmd.write(archive)
        return
    if letters & {"x"} or longs & {"--extract", "--get"}:
        folder = next((args[i + 1] for i, t in enumerate(texts) if t in ("-C", "--directory") and i + 1 < len(args)), None)
        cmd.write(folder or Word("."), tree=True)
        return
    raise _Unknown("tar mode")


def _unzip(cmd, name, args):
    texts = [a.text for a in args]
    if any(t in ("-l", "-v", "-t", "-Z", "-p", "-c", "-z") for t in texts):
        return
    folder = next((args[i + 1] for i, t in enumerate(texts) if t == "-d" and i + 1 < len(args)), None)
    cmd.write(folder or Word("."), tree=True)


def _kills(cmd, name, args):
    cmd.unbounded(f"{name} changes running programs or the system")


HANDLERS = {name: _reads for name in READERS}
HANDLERS.update({
    "rg": _forbidding("--pre"),
    "file": _file,
    "date": _date,
    "hostname": _hostname,
    "sort": _sort,
    "uniq": _second_positional_writes,
    "xxd": _second_positional_writes,
    "tree": _tree,
    "sed": _sed,
    "gsed": _sed,
    "awk": _awk,
    "gawk": _awk,
    "mawk": _awk,
    "nawk": _awk,
    "find": _find,
    "gfind": _find,
    "fd": _fd,
    "xargs": _xargs,
    "git": _git,
    "go": _go,
    "cargo": _version_only("tree", "metadata", "--list"),
    "npm": _version_only("ls", "list", "view", "info", "outdated", "explain", "why", "prefix", "root"),
    "pip": _version_only("list", "show", "freeze"),
    "pip3": _version_only("list", "show", "freeze"),
    "node": _interpreter, "ruby": _interpreter, "perl": _interpreter, "deno": _interpreter,
    "bun": _interpreter, "php": _interpreter, "lua": _interpreter,
    "sh": _shell, "bash": _shell, "zsh": _shell, "dash": _shell, "ksh": _shell,
    "source": _source, ".": _source,
    "eval": _eval,
    "export": _export, "declare": _export, "local": _export, "typeset": _export, "readonly": _export,
    "set": _set, "shopt": _set,
    "command": _wrapper(), "builtin": _wrapper(), "exec": _wrapper(), "time": _wrapper(),
    "nice": _wrapper(("-n", "--adjustment")), "timeout": _wrapper(), "nohup": _wrapper(),
    "stdbuf": _wrapper(("-i", "-o", "-e")), "env": _wrapper(("-u", "--unset", "-C", "--chdir", "-S")),
    "curl": _curl,
    "wget": _wget,
    "mkdir": _writes_positionals("m", ("--mode",)),
    "touch": _writes_positionals("dtr", ("--date", "--reference")),
    "rm": _writes_positionals(recursive=("-r", "-R", "--recursive")),
    "rmdir": _writes_positionals(),
    "unlink": _writes_positionals(),
    "shred": _writes_positionals("nsx", ("--iterations", "--size")),
    "tee": _writes_positionals(),
    "truncate": _writes_positionals("sr", ("--size", "--reference")),
    "chmod": _writes_positionals("", ("--reference",), ("-R", "--recursive"), keep_first=1),
    "chown": _writes_positionals("", ("--reference", "--from"), ("-R", "--recursive"), keep_first=1),
    "chgrp": _writes_positionals("", ("--reference",), ("-R", "--recursive"), keep_first=1),
    "cp": _copy_like, "mv": _copy_like, "ln": _copy_like, "install": _copy_like,
    "dd": _dd,
    "tar": _tar, "gtar": _tar, "bsdtar": _tar,
    "unzip": _unzip,
    "kill": _kills, "pkill": _kills, "killall": _kills, "sudo": _kills, "su": _kills, "doas": _kills,
    "shutdown": _kills, "reboot": _kills, "launchctl": _kills, "systemctl": _kills, "osascript": _kills,
    "open": _kills, "crontab": _kills,
})
