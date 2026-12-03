#!/usr/bin/env python3
"""PreToolUse[Bash|Write|Edit|MultiEdit] hook - automations and scripts change through their tools.

Blocks a hand-written write to a file Home Assistant reads automations or
scripts from, and names the command to use instead: `ha-automation` and
`ha-script` validate an entry, refuse a duplicate id, reload it and put the
file back when a check fails. Left alone: the Edit tool on an existing file
(the change workflow of both skills, followed by `update`), reads, the ha-*
tools themselves, git (the way back) and rm.

Guarded files: what configuration.yaml's `automation`, `script` and labelled
keys include, whether or not the file exists yet, plus automations.yaml,
scripts.yaml, automations/ and scripts/ under the config directory. Only
configuration.yaml is parsed, so the hook stays fast.

In a shell command it looks at redirects, at the destinations of the usual
write tools (tee, sed -i, cp, ...), and at inline Python: a heredoc, `-c`, a
script file. Heredoc bodies that are data, quotes and comments are not
commands. Known variables and `cd` are followed. Python paths it cannot
resolve count as a guarded file when the code names one. Not caught: other
interpreters, a path built at run time, eval. This guards the spellings a
model types.

Contract: exit 0 allows, exit 2 blocks and hands the stderr text to the model.
Fail-open on anything unexpected.
"""

import ast
import fnmatch
import json
import os
import re
import sys
import warnings

CONFIG_DIR = os.environ.get("HA_CONFIG_DIR") or "/homeassistant"
DOMAINS = ("automation", "script")
TOOLS = {
    "automation": ("ha-automation", "EditAutomation"),
    "script": ("ha-script", "EditScript"),
}
MAX_BYTES = 1024 * 1024
MAX_DEPTH = 4
PREFIXES = ("sudo", "command", "builtin", "time", "nice", "nohup", "env", "exec")
KEYWORDS = ("if", "then", "else", "elif", "do", "while", "until", "!", "{")
SHELLS = ("bash", "sh", "zsh", "ash", "dash")
# Options of cp, mv and install whose value is the next word
COPY_VALUE_FLAGS = ("-S", "--suffix", "-m", "-o", "-g", "--mode", "--owner", "--group")


# --- Which files are guarded ---


def real(path):
    return os.path.realpath(os.path.abspath(path))


class Guarded:
    """The automation and script files and directories of the config directory."""

    def __init__(self, cfg):
        self.cfg = os.path.abspath(cfg)
        # HA sees the directory as /config; both names are the same files
        self.roots = [self.cfg]
        if self.cfg == "/homeassistant":
            self.roots.append("/config")
        self.real_root = real(cfg)
        self.files = None
        self.dirs = {}

    def load(self):
        """Read configuration.yaml, once and only when a path needs it."""
        if self.files is not None:
            return
        self.files = {}
        for domain in DOMAINS:
            self.files[f"{domain}s.yaml"] = domain
            self.dirs[f"{domain}s"] = domain
        for domain, tag, value in included(self.cfg):
            rel = os.path.relpath(os.path.join(self.cfg, value), self.cfg)
            if rel.startswith(".."):
                continue
            (self.files if tag == "!include" else self.dirs)[rel] = domain

    def domain_of(self, path, cwd):
        """The domain of the guarded file `path` names (globs included), or None."""
        # an unresolved command substitution could be anything
        path = os.path.expanduser(path.replace("\0", "*"))
        if not os.path.isabs(path):
            if not cwd:
                return None
            path = os.path.join(cwd, path)
        path = os.path.normpath(path)
        for candidate, root in [(path, r) for r in self.roots] + [
            (real(path), self.real_root)
        ]:
            if not candidate.startswith(root + os.sep):
                continue
            self.load()
            rel = os.path.relpath(candidate, root)
            if rel in self.files:
                return self.files[rel]
            for name, domain in self.files.items():
                if any(c in rel for c in "*?[") and glob_match(rel, name):
                    return domain
            last = os.path.basename(rel)
            for d, domain in self.dirs.items():
                if rel.startswith(d + os.sep) and (
                    last.endswith((".yaml", ".yml")) or last.endswith("*")
                ):
                    return domain
        return None

    def directory_domain(self, path, cwd):
        """The domain when `path` is a guarded directory itself (cp x automations/)."""
        return self.domain_of(os.path.join(path, "x.yaml"), cwd)

    def named_in(self, text):
        """The domain of a guarded file whose name appears in `text`, or None."""
        self.load()
        for name, domain in self.files.items():
            if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text):
                return domain
        for d, domain in self.dirs.items():
            if re.search(rf"(?<![\w.-]){re.escape(d)}/[^\s'\"]*\.ya?ml", text):
                return domain
        return None


def glob_match(pattern, name):
    return pattern.count("/") == name.count("/") and fnmatch.fnmatch(name, pattern)


def included(cfg):
    """(domain, tag, value) of every include of an automation or script key."""
    try:
        import yaml

        with open(os.path.join(cfg, "configuration.yaml"), encoding="utf-8") as f:
            root = yaml.compose(f, Loader=yaml.SafeLoader)
    except Exception:
        return []
    found = []
    for k, v in getattr(root, "value", None) or []:
        key = k.value if isinstance(k.value, str) else ""
        domain = key.partition(" ")[0]
        if domain in DOMAINS and v.tag.startswith("!include"):
            found.append((domain, v.tag, v.value))
    return found


# --- Shell text ---


class Word(str):
    """A word with its quotes removed; `subs` holds its command substitutions."""

    subs = ()


class Command:
    """One simple command: its words, redirect targets and heredoc bodies."""

    def __init__(self):
        self.words = []
        self.writes = []  # targets of > >> >| &>
        self.heredocs = []
        self.subs = []


def match_paren(text, i):
    """Index after the `)` that closes the `(` just before `i`."""
    depth, quote = 1, ""
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return len(text)


def read_word(text, i):
    """(Word, next index) of the shell word that starts at `i`."""
    out, subs = [], []

    def substitution(i):
        if text.startswith("$(", i) and not text.startswith("$((", i):
            end = match_paren(text, i + 2)
            subs.append(text[i + 2 : end - 1])
            out.append("\0")
            return end
        if text[i] == "`":
            end = text.find("`", i + 1)
            end = len(text) if end < 0 else end
            subs.append(text[i + 1 : end])
            out.append("\0")
            return end + 1
        return i

    while i < len(text) and text[i] not in " \t\n;&|<>()":
        c = text[i]
        if c == "\\":
            if text[i + 1 : i + 2] != "\n":
                out.append(text[i + 1 : i + 2])
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            end = len(text) if end < 0 else end
            # a `$` in single quotes is no variable
            out.append(text[i + 1 : end].replace("$", "\1"))
            i = end + 1
        elif c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] == "\\" and text[i + 1 : i + 2] in '$`"\\\n':
                    out.append(text[i + 1].replace("$", "\1").replace("\n", ""))
                    i += 2
                    continue
                n = substitution(i)
                if n == i:
                    out.append(text[i])
                    n += 1
                i = n
            i += 1
        else:
            n = substitution(i)
            if n == i:
                out.append(c)
                n += 1
            i = n
    word = Word("".join(out))
    word.subs = subs
    return word, i


def parse_shell(text):
    """The simple commands of `text`, in order."""
    commands, cmd, pending = [], Command(), []
    i = 0

    def finish():
        nonlocal cmd
        if cmd.words or cmd.writes or cmd.heredocs or cmd.subs:
            commands.append(cmd)
        cmd = Command()

    while i < len(text):
        c = text[i]
        if c == "\n":
            i += 1
            for owner, delimiter, strip in pending:
                body = []
                while i < len(text):
                    end = text.find("\n", i)
                    end = len(text) if end < 0 else end
                    line = text[i:end]
                    i = end + 1
                    if (line.lstrip("\t") if strip else line) == delimiter:
                        break
                    body.append(line)
                owner.heredocs.append("\n".join(body))
            pending = []
            finish()
        elif c in " \t":
            i += 1
        elif c == "\\" and text[i + 1 : i + 2] == "\n":
            i += 2
        elif c == "#":
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif text.startswith("<<<", i):
            i = skip_blank(text, i + 3)
            word, i = read_word(text, i)
            cmd.heredocs.append(plain(word))
            cmd.subs += word.subs
        elif text.startswith("<<", i):
            strip = text.startswith("<<-", i)
            i = skip_blank(text, i + (3 if strip else 2))
            word, i = read_word(text, i)
            pending.append((cmd, plain(word), strip))
        elif c == ">" or text.startswith("&>", i):
            i += 2 if c == "&" else 1
            if text[i : i + 1] in (">", "|"):
                i += 1
            if text[i : i + 1] == "(":  # process substitution
                end = match_paren(text, i + 1)
                cmd.subs.append(text[i + 1 : end - 1])
                i = end
                continue
            duplicate = text[i : i + 1] == "&"
            i = skip_blank(text, i + duplicate)
            word, i = read_word(text, i)
            cmd.subs += word.subs
            if not (duplicate and re.fullmatch(r"[0-9]*-?", word)):
                cmd.writes.append(word)
        elif c == "<":
            i += 1
            if text[i : i + 1] == "(":
                end = match_paren(text, i + 1)
                cmd.subs.append(text[i + 1 : end - 1])
                i = end
                continue
            i = skip_blank(text, i + (text[i : i + 1] in ("&", ">")))
            word, i = read_word(text, i)
        elif c in ";&|()":
            i += 1
            finish()
        else:
            word, n = read_word(text, i)
            i = max(n, i + 1)
            cmd.subs += word.subs
            # a file descriptor number belongs to the redirect after it
            if not (word.isdigit() and text[i : i + 1] in ("<", ">") and text[i:]):
                cmd.words.append(word)
    finish()
    return commands


def skip_blank(text, i):
    while text[i : i + 1] in (" ", "\t"):
        i += 1
    return i


def plain(word):
    return word.replace("\1", "$")


VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
ASSIGNMENT = re.compile(r"(\w+)=(.*)", re.S)
PYTHON = re.compile(r"python[0-9.]*")


class Shell:
    """Walks a command text and raises Blocked at the first guarded write."""

    def __init__(self, guarded, cwd, depth=0, variables=None):
        self.guarded = guarded
        self.cwd = cwd
        self.depth = depth
        self.vars = dict(variables or {})
        self.scripts = {}  # .py files this command itself writes

    def expand(self, word):
        """Every value `word` can have, as far as the variables are known."""
        values = [str(word)]
        for _ in range(4):
            out = []
            for value in values:
                m = VARIABLE.search(value)
                known = self.vars.get(m.group(1) or m.group(2)) if m else None
                if known is None:
                    out.append(value)
                else:
                    out += [
                        value[: m.start()] + k + value[m.end() :] for k in known[:20]
                    ]
            if out == values:
                break
            values = out[:50]
        return [plain(v) for v in values]

    def check(self, word, directory=False):
        for value in self.expand(word):
            domain = self.guarded.domain_of(value, self.cwd)
            if domain is None and directory:
                domain = self.guarded.directory_domain(value, self.cwd)
            if domain:
                raise Blocked(domain, value)

    def run(self, text):
        for cmd in parse_shell(text):
            self.command(cmd)

    def nested(self, text):
        if self.depth < MAX_DEPTH:
            Shell(self.guarded, self.cwd, self.depth + 1, self.vars).run(text)

    def command(self, cmd):
        for sub in cmd.subs:
            self.nested(sub)
        for target in cmd.writes:
            self.check(target)
            if target.endswith(".py") and cmd.heredocs:
                for value in self.expand(target):
                    self.scripts[self.absolute(value)] = cmd.heredocs[-1]
        words = list(cmd.words)
        while words:
            m = ASSIGNMENT.fullmatch(words[0])
            if words[0] in KEYWORDS:
                words.pop(0)
            elif words[0] in PREFIXES:
                words.pop(0)
                while words and words[0].startswith("-"):
                    words.pop(0)
            elif m:
                self.vars[m.group(1)] = self.expand(m.group(2))
                words.pop(0)
            else:
                break
        if not words:
            return
        if words[0] == "for" and "in" in words[1:3]:
            values = words[words.index("in") + 1 :]
            self.vars[str(words[1])] = [v for w in values for v in self.expand(w)]
            return
        if words[0] in ("export", "local", "readonly", "declare"):
            for w in words[1:]:
                if m := ASSIGNMENT.fullmatch(w):
                    self.vars[m.group(1)] = self.expand(m.group(2))
            return
        self.simple(words, cmd)

    def absolute(self, path):
        return os.path.normpath(os.path.join(self.cwd or "/", path))

    def simple(self, words, cmd):
        name = os.path.basename(str(words[0]))
        args = words[1:]
        if name == "cd":
            target = self.expand(args[0])[0] if args else "~"
            target = os.path.expanduser(target)
            if os.path.isabs(target) or self.cwd:
                self.cwd = os.path.normpath(os.path.join(self.cwd or "/", target))
            return
        if name in ("xargs", "timeout", "nice", "stdbuf", "flock", "watch", "find"):
            # whatever command follows, its operands are still operands
            for i, w in enumerate(args):
                name = os.path.basename(str(w))
                if name in WRITERS or name in SHELLS or PYTHON.fullmatch(name):
                    return self.simple(args[i:], cmd)
            return
        if name in SHELLS:
            for i, w in enumerate(args):
                if w.startswith("-") and w.endswith("c") and i + 1 < len(args):
                    return self.nested(plain(args[i + 1]))
            for body in cmd.heredocs:
                self.nested(body)
            return
        if PYTHON.fullmatch(name):
            return self.python(args, cmd)
        if name in WRITERS:
            WRITERS[name](self, name, args)

    # --- Write tools ---

    def operands(self, args, value_flags=()):
        out, i, options = [], 0, True
        while i < len(args):
            w = args[i]
            if options and w == "--":
                options = False
            elif options and w.startswith("-") and len(w) > 1:
                if w in value_flags:
                    i += 1
            else:
                out.append(w)
            i += 1
        return out

    def write_all(self, name, args):
        for w in self.operands(args, ("-s", "-r", "--size", "--reference")):
            self.check(w)

    def write_dest(self, name, args):
        for i, w in enumerate(args):
            if w in ("-t", "--target-directory") and i + 1 < len(args):
                return self.check(args[i + 1], directory=True)
            if w.startswith("--target-directory="):
                return self.check(Word(w.partition("=")[2]), directory=True)
        found = self.operands(args, COPY_VALUE_FLAGS)
        if len(found) < 2:
            return
        # an unresolved source name lands in the directory under its own name
        into = any(
            v.endswith((".yaml", ".yml", "*"))
            for s in found[:-1]
            for v in self.expand(s)
        )
        self.check(found[-1], directory=into)

    def write_in_place(self, name, args):
        flags = [w for w in args if w.startswith("-")]
        if name in ("awk", "gawk"):
            if "inplace" not in args:
                return
        elif not any(
            w.startswith("--in-place")
            or w.startswith("--inplace")
            or re.match(r"-[A-Za-z0-9]*i", w)
            for w in flags
        ):
            return
        # the sed, perl or yq expression is an operand too, but no path
        for w in self.operands(args, ("-e", "-f", "--expression", "--file")):
            self.check(w)

    def write_dd(self, name, args):
        for w in args:
            if w.startswith("of="):
                self.check(Word(w[3:]))

    # --- Python ---

    def python(self, args, cmd):
        code, rest = None, []
        for i, w in enumerate(args):
            if w == "-c" or re.fullmatch(r"-[A-Za-z]*c", w):
                code = plain(args[i + 1]) if i + 1 < len(args) else ""
                rest = args[i + 2 :]
                break
            if w == "-m":
                return
            if w == "-" or not w.startswith("-"):
                rest = args[i + 1 :]
                if w != "-":
                    path = self.absolute(self.expand(w)[0])
                    if os.path.basename(path).startswith("ha-"):
                        return
                    code = self.scripts.get(path) or read_text(path)
                break
        if code is None:
            code = "\n".join(cmd.heredocs)
        values = [v for w in rest for v in self.expand(w)]
        # an unquoted heredoc or a double-quoted -c expands shell variables
        for value in self.expand(code):
            check_python(self.guarded, self.cwd, value, values)


WRITERS = {
    "tee": Shell.write_all,
    "truncate": Shell.write_all,
    "sponge": Shell.write_all,
    "cp": Shell.write_dest,
    "mv": Shell.write_dest,
    "install": Shell.write_dest,
    "ln": Shell.write_dest,
    "rsync": Shell.write_dest,
    "sed": Shell.write_in_place,
    "perl": Shell.write_in_place,
    "yq": Shell.write_in_place,
    "awk": Shell.write_in_place,
    "gawk": Shell.write_in_place,
    "ruby": Shell.write_in_place,
    "patch": Shell.write_all,
    "dd": Shell.write_dd,
}


def read_text(path):
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


# --- Python code ---


class Names(ast.NodeVisitor):
    """Every expression a name is bound to, wherever in the code."""

    def __init__(self):
        self.values = {}
        self.unknown = set()

    def bind(self, target, value):
        if isinstance(target, ast.Name):
            self.values.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(
                target.elts
            ):
                for t, v in zip(target.elts, value.elts):
                    self.bind(t, v)
            else:
                for t in target.elts:
                    if isinstance(t, ast.Name):
                        self.unknown.add(t.id)

    def visit_Assign(self, node):
        for target in node.targets:
            self.bind(target, node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node):
        self.bind(node.target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.bind(node.target, node.value)
        self.generic_visit(node)

    def visit_For(self, node):
        if isinstance(node.target, ast.Name) and isinstance(
            node.iter, (ast.List, ast.Tuple, ast.Set)
        ):
            for value in node.iter.elts:
                self.bind(node.target, value)
        else:
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name):
                    self.unknown.add(n.id)
        self.generic_visit(node)

    def visit_arg(self, node):
        self.unknown.add(node.arg)


class Writes(ast.NodeVisitor):
    """The path expressions code writes to, and the commands it starts."""

    def __init__(self):
        self.paths = []
        self.commands = []

    def visit_Call(self, node):
        self.generic_visit(node)
        f, args = node.func, node.args
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        owner = f.value if isinstance(f, ast.Attribute) else None
        if name == "open":
            module = getattr(owner, "id", "")
            on_path = owner is not None and module not in ("io", "codecs", "os")
            mode = args[0 if on_path else 1 : 2 if on_path else 2]
            mode = mode[0] if mode else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode = kw.value
            if mode is None:
                return
            if isinstance(mode, ast.Constant) and not (
                isinstance(mode.value, str) and set(mode.value) & set("wax+")
            ):
                return
            if on_path:
                self.paths.append(owner)
            elif args:
                self.paths.append(args[0])
        elif name in ("write_text", "write_bytes") and owner is not None:
            self.paths.append(owner)
        elif name in ("replace", "rename", "renames", "link", "symlink"):
            if getattr(owner, "id", "") == "os" and len(args) >= 2:
                self.paths.append(args[1])
        elif name in ("copy", "copy2", "copyfile", "move"):
            if getattr(owner, "id", "shutil") == "shutil" and len(args) >= 2:
                self.paths.append(args[1])
        elif name in ("run", "call", "check_call", "check_output", "Popen", "system"):
            self.commands += args[:1]


def values_of(node, names, depth=0):
    """Strings `node` can evaluate to; None in the list stands for unknown."""
    if depth > 6:
        return [None]
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else [None]
    if isinstance(node, ast.Name):
        bound = names.values.get(node.id, [])
        out = [v for b in bound for v in values_of(b, names, depth + 1)]
        if node.id in names.unknown or not out:
            out.append(None)
        return out
    if isinstance(node, ast.Call):
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name in ("Path", "PurePath", "join", "expanduser", "abspath", "str"):
            return joined(node.args, "/", names, depth)
        return [None]
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
        separator = "/" if isinstance(node.op, ast.Div) else ""
        return joined([node.left, node.right], separator, names, depth)
    if isinstance(node, ast.JoinedStr):
        parts = [
            p.value if isinstance(p, ast.FormattedValue) else p for p in node.values
        ]
        return joined(parts, "", names, depth)
    if isinstance(node, ast.IfExp):
        return values_of(node.body, names, depth + 1) + values_of(
            node.orelse, names, depth + 1
        )
    return [None]


def joined(nodes, separator, names, depth):
    out = [""]
    for i, node in enumerate(nodes):
        grown = []
        for head in out:
            for tail in values_of(node, names, depth + 1)[:20]:
                if head is None or tail is None:
                    grown.append(None)
                elif separator and i:
                    grown.append(os.path.join(head, tail))
                else:
                    grown.append(head + tail)
        out = grown[:50]
    return out


def check_python(guarded, cwd, code, argv):
    """Raise Blocked when `code` writes a guarded file."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return
    names, writes = Names(), Writes()
    names.visit(tree)
    writes.visit(tree)
    for m in ast.walk(tree):
        if (
            isinstance(m, ast.Call)
            and isinstance(m.func, ast.Attribute)
            and m.func.attr == "chdir"
            and m.args
            and isinstance(m.args[0], ast.Constant)
            and isinstance(m.args[0].value, str)
        ):
            cwd = os.path.join(cwd or "/", m.args[0].value)
    literals = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and "\n" not in n.value
        and len(n.value) < 300
    ]
    for path in writes.paths:
        for value in values_of(path, names):
            if value is not None:
                if domain := guarded.domain_of(value, cwd):
                    raise Blocked(domain, value)
                continue
            for text in [*literals, *argv]:
                domain = guarded.domain_of(text, cwd) or guarded.named_in(text)
                if domain:
                    raise Blocked(domain, text)
    for command in writes.commands:
        if isinstance(command, (ast.List, ast.Tuple)):
            words = [Word(values_of(e, names)[0] or "\0") for e in command.elts]
            if words:
                Shell(guarded, cwd, MAX_DEPTH).simple(words, Command())
        else:
            for value in values_of(command, names):
                if value:
                    Shell(guarded, cwd, MAX_DEPTH).run(value)


# --- The decision ---


class Blocked(Exception):
    def __init__(self, domain, path):
        super().__init__(path)
        self.domain = domain
        self.path = path


MESSAGE = """\
BLOCKED: {path} holds Home Assistant {domain}s, and those are written through {tool}, not by hand.
- New {domain}(s): write them to a file under /tmp, then `{tool} create <file> --to {path}`. It takes several at once and keeps your comments; a new file needs nothing created first.
- Change one: the Edit tool on the existing file, then `{tool} update <id>`.
- Move one to another file: `{tool} move <id> --to <path>`. Remove one: `{tool} delete <id>`.
- Undo your own edit: `git checkout -- <file>` where the config is in git.
The {skill} skill has the details. This is enforced by a hook and cannot be approved interactively.
"""


def check_payload(payload, guarded):
    tool = payload.get("tool_name")
    inp = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or ""
    if tool == "Bash":
        Shell(guarded, cwd).run(inp.get("command") or "")
        return
    path = inp.get("file_path") or ""
    if not path or tool not in ("Write", "Edit", "MultiEdit"):
        return
    domain = guarded.domain_of(path, cwd)
    # Edit with an empty old_string creates a file
    if domain and (tool == "Write" or not os.path.exists(path)):
        raise Blocked(domain, path)


def main():
    try:
        payload = json.load(sys.stdin)
        check_payload(payload, Guarded(CONFIG_DIR))
    except Blocked as b:
        tool, skill = TOOLS[b.domain]
        sys.stderr.write(
            MESSAGE.format(path=b.path, domain=b.domain, tool=tool, skill=skill)
        )
        return 2
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
