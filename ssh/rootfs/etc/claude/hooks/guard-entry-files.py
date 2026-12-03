#!/usr/bin/env python3
"""PreToolUse[Bash|Write|Edit|MultiEdit] hook - automations and scripts change through their tools.

Blocks a hand-written write to a file Home Assistant reads automations or
scripts from, and names the command to use instead: `ha-automation` and
`ha-script` validate an entry, refuse a duplicate id, reload it and put the
file back when a check fails. Left alone: the Edit tool on an existing file
(the change workflow of both skills, followed by `update`), reads, the ha-*
tools themselves, git (the way back) and rm.

Guarded files: what configuration.yaml's `automation`, `script` and labelled
keys include. A new file is guarded only where the tools can create it, in a
merge directory. Without a readable configuration.yaml it is automations.yaml,
scripts.yaml, automations/ and scripts/. Only configuration.yaml is parsed, so
the hook stays fast.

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
MERGE_TAGS = {
    "automation": "!include_dir_merge_list",
    "script": "!include_dir_merge_named",
}
TOOLS = {
    "automation": ("ha-automation", "EditAutomation"),
    "script": ("ha-script", "EditScript"),
}
MAX_BYTES = 1024 * 1024
MAX_DEPTH = 4
PREFIXES = (
    "sudo",
    "command",
    "builtin",
    "time",
    "nohup",
    "env",
    "exec",
    "export",
    "local",
    "readonly",
    "declare",
)
KEYWORDS = ("if", "then", "else", "elif", "do", "while", "until", "!", "{")
SHELLS = ("bash", "sh", "zsh", "ash", "dash")
GREP_VALUE_FLAGS = ("-e", "-f", "-m", "-A", "-B", "-C", "--include", "-g", "--glob")
GREP_FILTERS = ("--include=", "--glob=")
GREP_FILTER_FLAGS = ("--include", "-g", "--glob")
# Options with an attached value, which can hold the `i` of an in-place flag
VALUE_FLAGS = {"perl": ("-M", "-m", "-I"), "ruby": ("-r", "-I")}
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
        self.dirs = {}  # directories whose files are guarded, new ones included
        self.read_only = {}  # directories whose existing files are guarded

    def load(self):
        """Read configuration.yaml, once and only when a path needs it."""
        if self.files is not None:
            return
        self.files = {}
        found = included(self.cfg)
        if found is None:
            found = [(d, "!include", f"{d}s.yaml") for d in DOMAINS]
            found += [(d, MERGE_TAGS[d], f"{d}s") for d in DOMAINS]
        for domain, tag, value in found:
            rel = os.path.relpath(os.path.join(self.cfg, value), self.cfg)
            if rel.startswith(".."):
                continue
            if tag == "!include":
                self.files[rel] = domain
            elif tag == MERGE_TAGS[domain]:
                self.dirs[rel] = domain
            else:
                self.read_only[rel] = domain

    def domain_of(self, path, cwd):
        """(domain, path under the config directory) of the guarded file `path`
        names, globs included, or None."""
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            # a path that starts with a command substitution can be anywhere
            if not cwd or "\0" in path.split("/")[0]:
                return None
            path = os.path.join(cwd, path)
        path = os.path.normpath(path.replace("\0", "*"))
        for candidate, root in [(path, r) for r in self.roots] + [
            (real(path), self.real_root)
        ]:
            if not candidate.startswith(root + os.sep):
                continue
            self.load()
            rel = os.path.relpath(candidate, root)
            for name, domain in self.files.items():
                # a missing include is the user's to create; the tools refuse it
                if glob_match(rel, name) and os.path.lexists(
                    os.path.join(self.cfg, name)
                ):
                    return domain, rel
            # an open end may still become .yaml, unless it is past it already
            if not rel.endswith((".yaml", ".yml")) and not (
                rel.endswith("*")
                and not re.search(r"\.ya?ml[^*]", os.path.basename(rel))
            ):
                continue
            for d, domain in self.dirs.items():
                if rel.startswith(d + os.sep):
                    return domain, rel
            for d, domain in self.read_only.items():
                if rel.startswith(d + os.sep) and (
                    "*" in rel or os.path.exists(candidate)
                ):
                    return domain, rel
        return None

    def is_directory(self, path, cwd):
        """Whether `path` is a directory, as far as can be told."""
        path = os.path.join(cwd, os.path.expanduser(path))
        if "\0" in path:
            return False
        if os.path.isdir(path):
            return True
        return self.directory(path, cwd) is not None

    def directory(self, path, cwd):
        """(domain, path) when `path` is a guarded directory itself, or None."""
        path = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
        self.load()
        for root in self.roots:
            for d, domain in self.dirs.items():
                if path == os.path.join(root, d):
                    return domain, d
        return None

    def named_in(self, text):
        """(domain, "") of a guarded file whose name appears in `text`, or None."""
        self.load()
        for name, domain in self.files.items():
            if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text):
                return domain, ""
        for d, domain in {**self.read_only, **self.dirs}.items():
            if re.search(rf"(?<![\w.-]){re.escape(d)}/[^\s'\"]*\.ya?ml", text):
                return domain, ""
        return None


def glob_match(pattern, name):
    return pattern.count("/") == name.count("/") and fnmatch.fnmatch(name, pattern)


def included(cfg):
    """(domain, tag, value) of every include of an automation or script key, or
    None when configuration.yaml cannot be read."""
    try:
        import yaml

        with open(os.path.join(cfg, "configuration.yaml"), encoding="utf-8") as f:
            root = yaml.compose(f, Loader=yaml.SafeLoader)
    except Exception:
        return None
    found = []
    for k, v in getattr(root, "value", None) or []:
        key = k.value if isinstance(k.value, str) else ""
        domain = key.partition(" ")[0]
        if domain in DOMAINS and v.tag.startswith("!include"):
            found.append((domain, v.tag, v.value))
    return found


# --- Shell text ---


class Command:
    """One simple command: its words, redirect targets and heredoc bodies."""

    def __init__(self):
        self.after = ""  # the operator that ends it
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


def read_word(text, i, subs):
    """(word without quotes, next index) of the shell word that starts at `i`.

    Its command substitutions are appended to `subs`.
    """
    out = []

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
    return "".join(out), i


def parse_shell(text):
    """The simple commands of `text`, in order, and "(" and ")" around subshells."""
    commands, cmd, pending = [], Command(), []
    i = 0

    def finish(operator=""):
        nonlocal cmd
        cmd.after = operator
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
        elif text.startswith(("<(", ">("), i):  # process substitution
            end = match_paren(text, i + 2)
            cmd.subs.append(text[i + 2 : end - 1])
            i = end
        elif text.startswith("<<<", i):
            word, i = read_word(text, skip_blank(text, i + 3), cmd.subs)
            cmd.heredocs.append(plain(word))
        elif text.startswith("<<", i):
            strip = text.startswith("<<-", i)
            word, i = read_word(text, skip_blank(text, i + (3 if strip else 2)), [])
            pending.append((cmd, plain(word), strip))
        elif c == ">" or text.startswith("&>", i):
            i += 2 if c == "&" else 1
            if text[i : i + 1] in (">", "|"):
                i += 1
            duplicate = text[i : i + 1] == "&"
            word, i = read_word(text, skip_blank(text, i + duplicate), cmd.subs)
            if not (duplicate and re.fullmatch(r"[0-9]*-?", word)):
                cmd.writes.append(word)
        elif c == "<":
            i += 1
            i = skip_blank(text, i + (text[i : i + 1] in ("&", ">")))
            _, i = read_word(text, i, [])
        elif c in "()":
            i += 1
            finish()
            commands.append(c)
        elif c in ";&|":
            operator = text[i : i + 2] if text[i + 1 : i + 2] in (c, "&") else c
            i += len(operator)
            finish(operator)
        else:
            word, n = read_word(text, i, cmd.subs)
            i = max(n, i + 1)
            # a file descriptor number belongs to the redirect after it
            if not (word.isdigit() and text[i : i + 1] in ("<", ">")):
                cmd.words.append(word)
    finish()
    return commands


def under(directory, names):
    return [os.path.join(directory, n) for n in names]


def braces(word):
    """The words one `{a,b}` in `word` stands for."""
    m = re.fullmatch(r"([^{}\s]*[^${}\s]|)\{([^{}\s]*,[^{}\s]*)\}([^{}\s]*)", word)
    return [m[1] + part + m[3] for part in m[2].split(",")] if m else [word]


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
        self.enter(cwd)
        self.scripts = {}  # .py files this command itself writes
        self.names = []  # file names that may come down the current pipeline

    def enter(self, cwd):
        """Track the directory; relative paths are not followed when it is ""."""
        self.cwd = cwd
        self.vars["PWD"] = [cwd or "\0"]

    def expand(self, word):
        """Every value `word` can have, as far as the variables are known."""
        values = [word]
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

    def check(self, word):
        for value in [v for b in braces(word) for v in self.expand(b)]:
            if hit := self.guarded.domain_of(value, self.cwd):
                raise Blocked(hit, value)

    def run(self, text):
        outer, piped = [], False
        for cmd in parse_shell(text):
            if cmd == "(":
                outer.append((self.cwd, dict(self.vars)))
            elif cmd == ")":
                if outer:
                    self.cwd, self.vars = outer.pop()
                # what a subshell prints is not followed
                piped, self.names = False, []
            else:
                cwd = self.cwd
                pipes = cmd.after in ("|", "|&")
                if not piped:
                    self.names = []
                self.command(cmd)
                self.names += self.printed(cmd.words)
                if piped or pipes:
                    self.enter(cwd)
                piped = pipes

    def printed(self, words):
        """The file names a command of a pipeline may print, from its operands."""
        if not words:
            return []
        name, args = os.path.basename(words[0]), words[1:]
        if name == "find":
            return self.found(args)
        if name not in ("grep", "egrep", "fgrep", "rg"):
            found = self.operands(args)
            return [w for f in found for w in (f, os.path.join(f, "\0"))]
        found = self.operands(args, GREP_VALUE_FLAGS)
        if not any(w in ("-e", "-f") for w in args):
            found = found[1:]  # the pattern
        if not found and (
            name == "rg" or any(re.match(r"-[A-Za-z]*[rR]", w) for w in args)
        ):
            found = ["."]
        only = [w.partition("=")[2] for w in args if w.startswith(GREP_FILTERS)]
        only += [v for w, v in zip(args, args[1:]) if w in GREP_FILTER_FLAGS]
        only = [w for w in only if not w.startswith("!")]
        return [w for f in found for w in (f, *under(f, only or ["\0"]))]

    def found(self, args):
        """The paths find can print: its -path, else its start directories with
        its -name."""
        starts = []
        for w in args:
            if w.startswith(("-", "!", "(")):
                break
            starts.append(w)

        def tests(*flags):
            return [
                args[i + 1]
                for i, w in enumerate(args[:-1])
                if w in flags and args[i - 1] not in ("!", "-not")
            ]

        paths = tests("-path", "-ipath", "-wholename")
        if paths and "-prune" not in args:
            return paths
        names = tests("-name", "-iname") or ["*"]
        return [w for s in starts or ["."] for w in under(s, names)]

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
            self.vars[words[1]] = [v for w in values for v in self.expand(w)]
            return
        if words[0] == "read" and self.names:
            values = [v for w in self.names for v in self.expand(w)]
            for w in words[1:]:
                self.vars[w] = values
            return
        self.simple(words, cmd)

    def absolute(self, path):
        return os.path.normpath(os.path.join(self.cwd or "/", path))

    def simple(self, words, cmd):
        name = os.path.basename(words[0])
        args = words[1:]
        if name in ("cd", "pushd", "popd"):
            found = [w for w in args if w == "-" or not w.startswith("-")]
            target = self.expand(found[0])[0] if found else "~"
            target = os.path.expanduser(target)
            known = os.path.isabs(target) or self.cwd
            if name != "cd" and (name == "popd" or not found):
                known = False
            if not known or "\0" in target or "$" in target or target == "-":
                self.enter("")
            else:
                self.enter(os.path.normpath(os.path.join(self.cwd, target)))
            return
        if name in ("xargs", "timeout", "nice", "stdbuf", "flock", "watch", "find"):
            # whatever command follows, its operands are still operands
            for i, w in enumerate(args):
                inner = os.path.basename(w)
                if WRITERS.get(inner) is Shell.write_in_place:
                    names = self.found(args) if name == "find" else self.names
                    extra = names if name in ("find", "xargs") else []
                    return self.simple([*args[i:], *extra], cmd)
                if inner in WRITERS or inner in SHELLS or PYTHON.fullmatch(inner):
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
        if name == "patch" and any(
            w.startswith(("-o", "--output", "--dry-run")) for w in args
        ):
            return
        for w in self.operands(args, ("-s", "-r", "--size", "--reference")):
            self.check(w)

    def write_dest(self, name, args):
        if name == "rsync" and any(
            w == "--dry-run" or re.match(r"-[A-Za-z]*n", w) for w in args
        ):
            return
        into, found = None, self.operands(args, COPY_VALUE_FLAGS)
        found = [b for f in found for b in braces(f)]
        for i, w in enumerate(args):
            if w in ("-t", "--target-directory") and i + 1 < len(args):
                into = args[i + 1]
                found = [f for f in found if f is not into]
            elif w.startswith("--target-directory="):
                into = w.partition("=")[2]
        if into is None:
            if len(found) < 2:
                return
            into = found.pop()
            for target in self.expand(into):
                if not (
                    len(found) > 1
                    or target.endswith("/")
                    or self.guarded.is_directory(target, self.cwd)
                ):
                    self.check(target)
                    return
        for source in [v for f in found for v in self.expand(f)]:
            # `dir/.` and rsync's `dir/` copy what is inside
            last = os.path.basename(source)
            self.check(os.path.join(into, "\0" if last in ("", ".") else last))
            if name in ("mv", "rsync") or any(
                re.match(r"--(archive|recursive)|-[A-Za-z]*[rRa]", w) for w in args
            ):
                for target in self.expand(into):
                    target = os.path.join(target, last)
                    if hit := self.guarded.directory(target, self.cwd):
                        raise Blocked(hit, target)

    def write_in_place(self, name, args):
        if name in ("awk", "gawk"):
            if "inplace" not in args:
                return
        elif not any(
            re.match(r"--in-?place|-[A-Za-z0-9]*i", w)
            and not w.startswith(VALUE_FLAGS.get(name, ("\0",)))
            for w in args
        ):
            return
        # the sed, perl or yq expression is an operand too, but no path
        for w in self.operands(args, ("-e", "-f", "--expression", "--file")):
            self.check(w)

    def write_dd(self, name, args):
        for w in args:
            if w.startswith("of="):
                self.check(w[3:])

    # --- Python ---

    def python(self, args, cmd):
        code, rest = None, []
        for i, w in enumerate(args):
            if re.fullmatch(r"-[A-Za-z]*c", w):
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


# Modules whose open() takes the path first
OPENERS = "io codecs os tarfile gzip bz2 lzma zipfile aiofiles".split()
TEMPORARY = ("mkstemp", "mkdtemp", "gettempdir", "mktemp")


class Names(ast.NodeVisitor):
    """Every expression a name is bound to, wherever in the code."""

    def __init__(self):
        self.values = {}  # name -> expressions; None is one nothing is known about

    def bind(self, target, value):
        if isinstance(target, ast.Name):
            self.values.setdefault(target.id, []).append(value)
        elif isinstance(target, ast.Starred):
            self.bind(target.value, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(
                target.elts
            ):
                for t, v in zip(target.elts, value.elts):
                    self.bind(t, v)
            else:
                # both halves of `fd, path = mkstemp()` stand for the path
                temporary = (
                    isinstance(value, ast.Call)
                    and getattr(value.func, "attr", getattr(value.func, "id", ""))
                    in TEMPORARY
                )
                for t in target.elts:
                    self.bind(t, value if temporary else None)

    def visit_Assign(self, node):
        for target in node.targets:
            self.bind(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.bind(node.target, node.value)
        self.generic_visit(node)

    visit_NamedExpr = visit_AnnAssign

    def visit_For(self, node):
        if isinstance(node.target, ast.Name) and isinstance(
            node.iter, (ast.List, ast.Tuple, ast.Set)
        ):
            for value in node.iter.elts:
                self.bind(node.target, value)
        elif isinstance(node.target, ast.Name) and isinstance(node.iter, ast.Call):
            self.bind(node.target, glob_call(node.iter))
        else:
            self.bind(node.target, None)
        self.generic_visit(node)

    def visit_arg(self, node):
        self.values.setdefault(node.arg, []).append(None)


class Writes(ast.NodeVisitor):
    """The path expressions code writes to, and the commands it starts."""

    def __init__(self):
        self.paths = []
        self.copies = []  # (source, destination), which may be a directory
        self.reads = set()  # constants that are only read from
        self.commands = []

    def visit_Call(self, node):
        self.generic_visit(node)
        f, args = node.func, node.args
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        owner = f.value if isinstance(f, ast.Attribute) else None
        if name == "open":
            on_path = owner is not None and getattr(owner, "id", "") not in OPENERS
            mode = args[0 if on_path else 1 :]
            mode = mode[0] if mode else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode = kw.value
            if mode is None:
                self.reads.update(map(id, args[:1]))
                return
            if isinstance(mode, ast.Constant):
                text = re.split("[:|]", str(mode.value))[0]
                if not re.fullmatch(r"[rwaxbtU+]+", text) or not set(text) & set(
                    "wax+"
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
            elif owner is not None and len(args) == 1:  # Path.replace(target)
                self.paths.append(args[0])
        elif name in ("copy", "copy2", "copyfile", "move"):
            if getattr(owner, "id", "shutil") == "shutil" and len(args) >= 2:
                self.paths.append(args[1])
                self.copies.append((args[0], args[1]))
        elif name in ("run", "call", "check_call", "check_output", "Popen", "system"):
            self.commands += args[:1]


def call_name(node):
    f = node.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def glob_call(node):
    """The glob call a loop runs over, looking through sorted() and the like."""
    while (
        isinstance(node, ast.Call)
        and call_name(node) in ("sorted", "list", "set", "reversed", "iter")
        and node.args
    ):
        node = node.args[0]
    if isinstance(node, ast.Call) and call_name(node) in GLOBS and node.args:
        return node
    return None


PATH_METHODS = "resolve absolute expanduser format with_suffix with_name".split()
GLOBS = ("glob", "iglob", "rglob")


def method_values(name, owner, args, names, depth):
    """values_of for the string and Path methods that keep a path known."""
    own = values_of(owner, names, depth + 1)
    if name in ("resolve", "absolute", "expanduser"):
        return own
    if name == "format":
        return [v and re.sub(r"\{[^{}]*\}", "\0", v) for v in own]
    other = values_of(args[0], names, depth + 1)[0] if args else None
    other = "\0" if other is None else other
    if name == "with_suffix":
        return [v and os.path.splitext(v)[0] + other for v in own]
    return [v and os.path.join(os.path.dirname(v), other) for v in own]


def values_of(node, names, depth=0):
    """Strings `node` can evaluate to, an unknown part as "\\0"; None in the list
    stands for wholly unknown."""
    if depth > 6:
        return [None]
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else [None]
    if isinstance(node, ast.Name):
        bound = names.values.get(node.id, [])
        out = [v for b in bound for v in values_of(b, names, depth + 1)]
        return out or [None]
    if isinstance(node, ast.Call):
        name = call_name(node)
        owner = node.func.value if isinstance(node.func, ast.Attribute) else None
        if owner is not None and name == "joinpath" or name in ("glob", "rglob"):
            if owner is None or getattr(owner, "id", "") == "glob":
                return joined(node.args[:1], "/", names, depth)
            return joined([owner, *node.args], "/", names, depth)
        if name == "iglob":
            return joined(node.args[:1], "/", names, depth)
        if (
            owner is not None
            and name in PATH_METHODS
            and getattr(owner, "attr", getattr(owner, "id", "")) not in ("os", "path")
        ):
            return method_values(name, owner, node.args, names, depth)
        if name in ("Path", "PurePath", "join", "expanduser", "abspath", "str"):
            return joined(node.args, "/", names, depth)
        return ["/tmp/\0"] if name in TEMPORARY else [None]
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        own = values_of(node.value, names, depth + 1)
        return [v and os.path.dirname(v) for v in own]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        own = values_of(node.left, names, depth + 1)
        return [v and re.sub(r"%(\(\w+\))?[-+ #0-9.]*[a-zA-Z]", "\0", v) for v in own]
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
    for node in nodes:
        grown = []
        for head in out:
            for tail in values_of(node, names, depth + 1)[:20]:
                tail = "\0" if tail is None else tail
                grown.append(os.path.join(head, tail) if separator else head + tail)
        out = grown[:50]
    return [None if v.startswith("\0") else v for v in out]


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
        and id(n) not in writes.reads
        # a bare `*.yaml` says nothing about where it is looked for
        and ("/" in n.value or not set(n.value) & set("*?["))
    ]
    found = [v for path in writes.paths for v in values_of(path, names)]
    for source, target in writes.copies:
        for t in values_of(target, names):
            if t and (t.endswith("/") or guarded.is_directory(t, cwd)):
                found += [
                    os.path.join(t, os.path.basename(v))
                    for v in values_of(source, names)
                    if v
                ]
    for value in found:
        if value is None or value.startswith("\0"):
            for text in [*literals, *argv]:
                hit = guarded.domain_of(text, cwd) or guarded.named_in(text)
                if hit:
                    raise Blocked(hit, text)
            continue
        # a known directory and an unknown name is a hit in a guarded
        # directory; among other files only when the code names one
        named = "\0" not in value or any(
            guarded.named_in(t) for t in [*literals, *argv]
        )
        probe = value if named else value.replace("\0", "x")
        if hit := guarded.domain_of(probe, cwd):
            raise Blocked(hit, value)
    for command in writes.commands:
        if isinstance(command, (ast.List, ast.Tuple)):
            words = [values_of(e, names)[0] or "\0" for e in command.elts]
            if words:
                Shell(guarded, cwd, MAX_DEPTH).simple(words, Command())
        else:
            for value in values_of(command, names):
                if value:
                    Shell(guarded, cwd, MAX_DEPTH).run(value)


# --- The decision ---


class Blocked(Exception):
    def __init__(self, hit, written):
        super().__init__(written)
        self.domain, self.path = hit
        self.written = written  # as it stands in the command


MESSAGE = """\
BLOCKED: {path} holds Home Assistant {domain}s, and those are written through {tool}, not by hand.
- New {domain}(s): write them to a file under /tmp, then `{tool} create <file> --to {target}`. It takes several at once and keeps your comments; a new file needs nothing created first.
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
    hit = guarded.domain_of(path, cwd)
    # Edit with an empty old_string creates a file
    if hit and (tool == "Write" or not os.path.exists(path)):
        raise Blocked(hit, path)


def main():
    try:
        payload = json.load(sys.stdin)
        check_payload(payload, Guarded(CONFIG_DIR))
    except Blocked as b:
        tool, skill = TOOLS[b.domain]
        path = b.path or b.written
        target = "<path>" if not b.path or "*" in path else path
        sys.stderr.write(
            MESSAGE.format(
                path=path.replace("\0", "$(...)"),
                target=target,
                domain=b.domain,
                tool=tool,
                skill=skill,
            )
        )
        return 2
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
