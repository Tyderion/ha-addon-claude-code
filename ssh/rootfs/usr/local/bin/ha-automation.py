#!/usr/bin/env python3
"""ha-automation — Read, create, apply and delete automations in the YAML file that holds them.

Usage:
  ha-automation files
  ha-automation get <id|entity_id>
  ha-automation create <file.yaml> --to <path>
  ha-automation update <id>
  ha-automation delete <id>

All commands accept --format yaml|json (default: yaml); `get` prints the
entry's own lines unless --format json is given.

Home Assistant's config API rewrites a whole automation file and drops every
comment in it. This tool finds each entry's lines with a YAML parse that
builds no values (so `!secret`, `!include` and anchors need no special
handling) and edits those lines of the original text: every line outside the
entry stays byte for byte as it was.

files    lists every automation source Home Assistant reads: the `automation`
         keys of configuration.yaml with `!include`, `!include_dir_merge_list`
         and `!include_dir_list`, their files, the entry count of each, and
         what Home Assistant silently ignores (non-list files, `.yml`, dot
         files, entries without an id, duplicate ids, `_named` tags, packages).
get      prints one entry's lines as they stand, with its file and line range
         in a first comment line, and names anchors it uses from other entries.
create   adds one automation (a mapping or a one-item list) after the last
         entry of --to, a file Home Assistant reads automations from, or a new
         `*.yaml` file under a `!include_dir_merge_list` directory.
update   applies an entry you edited in place (with the Edit tool): it checks
         and reloads the entry as it now stands, and takes no file.
delete   removes the entry, reloads its id, and only once the entity is gone
         removes its entity registry entry too.

A write parses the whole resulting file, validates the entry with Home
Assistant (`validate_config`; secrets and other tagged values are replaced by
placeholders and never read), writes atomically, reloads only that
automation, and checks the entity. A failed check puts the original text back
and exits 1. The config directory is /homeassistant, or $HA_CONFIG_DIR.
"""

import argparse
import json
import os
import re
import sys
import time

import yaml

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from ha_lib import (
    FORMAT_PARENT,
    ha_http,
    ha_result,
    print_output,
    run_cli,
)

CONFIG_DIR = os.environ.get("HA_CONFIG_DIR") or "/homeassistant"
# How long to wait for the entity after a reload, and the pause between looks
POLL_SECONDS = 15.0
POLL_INTERVAL = 0.5
MODES = ("single", "restart", "queued", "parallel")
HINT = "run `ha core check` for a full-config check; this tool never runs it"
# A top-level key as ha-secrets reads secret names: bare, or single- or double-quoted
TOP_LEVEL_KEY_RE = re.compile(r"""^(?:'([^']+)'|"([^"]+)"|([^\s#'"][^:]*?))\s*:""")
TAGS = {
    "!include": "include",
    "!include_dir_merge_list": "dir_merge_list",
    "!include_dir_list": "dir_list",
}
NAMED_TAGS = ("!include_dir_named", "!include_dir_merge_named")
SINGULAR = {"trigger": "triggers", "condition": "conditions", "action": "actions"}


# --- Parsing: positions only, no values ---


class Scan(yaml.SafeLoader):
    """A loader that records anchor definitions and uses with their lines.

    compose() resolves aliases but nodes keep no anchor names, so the two are
    noted as the composer passes them. The same class constructs one entry's
    value for validation, with every tag replaced by a placeholder.
    """

    def __init__(self, stream):
        super().__init__(stream)
        self.defs = []  # (name, 0-based line)
        self.uses = []

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            self.uses.append((event.anchor, event.start_mark.line))
        elif event.anchor is not None:
            self.defs.append((event.anchor, event.start_mark.line))
        return super().compose_node(parent, index)


def _placeholder(loader, suffix, node):
    return f"<{suffix}>"


Scan.add_multi_constructor("!", _placeholder)


def scan_text(text):
    """Compose `text`: (root node or None, anchor defs, anchor uses, loader)."""
    loader = Scan(text)
    try:
        root = loader.get_single_node()
    finally:
        loader.dispose()
    return root, loader.defs, loader.uses, loader


def split_lines(text):
    """Lines with their terminators; only \\n ends a line, as in YAML marks."""
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def is_blank(line):
    return not line.strip()


def eol_of(text):
    return "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"


def leaf_end(node, lines):
    """Last line index of a scalar leaf, from its end mark."""
    end = node.end_mark
    if end.column == 0 or (node.style in ("|", ">") and end.line < len(lines)):
        return max(end.line - 1, node.start_mark.line)
    return end.line


def content_end(node, floor, lines):
    """Last line any scalar of `node` sits on, ignoring aliased nodes of earlier lines."""
    best = floor
    stack, seen = [node], set()
    while stack:
        n = stack.pop()
        if id(n) in seen or n.start_mark.line < floor:
            continue
        seen.add(id(n))
        if isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                stack += [k, v]
        elif isinstance(n, yaml.SequenceNode):
            stack += n.value
        else:
            best = max(best, leaf_end(n, lines))
    return best


def walk_tags(node, tag):
    """Every scalar under `node` (aliases followed) with the given tag."""
    stack, seen, found = [node], set(), []
    while stack:
        n = stack.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        if isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                stack += [k, v]
        elif isinstance(n, yaml.SequenceNode):
            stack += n.value
        elif n.tag == tag:
            found.append(n.value)
    return found


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def decode(raw, path):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError(f"{path} is not UTF-8") from None


class Entry:
    """One automation: where its lines are and how it is included."""

    def __init__(self, fi, node, index, source):
        self.fi = fi
        self.node = node
        self.index = index  # position in the file's list, None for a mapping file
        self.source = source
        self.id = None
        self.first = self.last = self.end = 0
        self.dash_col = 0
        self.dash_line = 0
        self.content_end = 0
        self.defs = []
        self.uses = []  # (name, defined_in_entry_or_None)
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == "id":
                if isinstance(v, yaml.ScalarNode) and v.tag.startswith("tag:yaml"):
                    self.id = v.value.strip() or None

    @property
    def path(self):
        return self.fi.path

    @property
    def writable(self):
        return self.source["writable"] and self.index is not None

    def lines(self):
        return "".join(self.fi.lines[self.first : self.last + 1])

    def label(self):
        return self.id or f"entry {self.index + 1 if self.index is not None else 1}"


class FileInfo:
    """A parsed YAML file and the automation entries it holds."""

    def __init__(self, path, raw):
        self.path = path
        self.raw = raw
        self.text = decode(raw, path)
        self.lines = split_lines(self.text)
        self.error = None
        self.root = None
        self.defs = self.uses = []
        self.loader = None
        self.inline = False
        try:
            self.root, self.defs, self.uses, self.loader = scan_text(self.text)
        except yaml.YAMLError as e:
            self.error = " ".join(str(e).split())

    def entries(self, source):
        """Entries of a list file (or the single entry of a mapping file)."""
        if self.root is None:
            return []
        if isinstance(self.root, yaml.MappingNode):
            e = Entry(self, self.root, None, source)
            e.first = self.root.start_mark.line if self.inline else 0
            e.end = e.last = content_end(
                self.root, self.root.start_mark.line, self.lines
            )
            self.annotate([e])
            return [e]
        if not isinstance(self.root, yaml.SequenceNode):
            return []
        mappings = [
            (i, n)
            for i, n in enumerate(self.root.value)
            if isinstance(n, yaml.MappingNode)
        ]
        if self.root.flow_style:
            found = []
            for _i, n in mappings:
                e = Entry(self, n, None, source)
                e.first, e.last = n.start_mark.line, n.end_mark.line
                e.end = e.last
                found.append(e)
            self.annotate(found)
            return found
        found = []
        floor = 0
        for index, item in mappings:
            e = Entry(self, item, index, source)
            e.dash_line, e.dash_col = self.dash_of(item)
            e.content_end = content_end(item, e.dash_line, self.lines)
            e.first = owned_start(self.lines, e.dash_line, e.dash_col, floor)
            floor = e.content_end + 1
            found.append(e)
        for i, e in enumerate(found):
            j = e.content_end + 1
            while j < len(self.lines) and (
                is_blank(self.lines[j]) or indent_of(self.lines[j]) > e.dash_col
            ):
                j += 1
            e.end = j - 1
            if i + 1 < len(found):
                e.end = min(e.end, found[i + 1].first - 1)
            e.last = last_nonblank(self.lines, e.first, e.end)
        self.annotate(found)
        return found

    def dash_of(self, item):
        """(line, column) of the `-` that opens a list item."""
        line, col = item.start_mark.line, item.start_mark.column
        before = self.lines[line][:col]
        if before.strip() == "-" or before.strip().endswith("-"):
            return line, before.rindex("-")
        j = line - 1
        while j >= 0:
            s = self.lines[j].strip()
            if s.startswith("-"):
                return j, self.lines[j].index("-")
            if s and not s.startswith("#"):
                break
            j -= 1
        return line, max(col - 2, 0)

    def annotate(self, entries):
        """Record each entry's anchor definitions and its uses of others' anchors."""

        def owner(line):
            for e in entries:
                if e.first <= line <= e.end:
                    return e
            return None

        for name, line in self.defs:
            e = owner(line)
            if e:
                e.defs.append(name)
        for name, line in self.uses:
            e = owner(line)
            if not e:
                continue
            origin = None
            for dname, dline in sorted(self.defs, key=lambda d: d[1]):
                if dname == name and dline <= line:
                    origin = owner(dline)
            e.uses.append((name, origin))


def last_nonblank(lines, first, end):
    j = min(end, len(lines) - 1)
    while j > first and is_blank(lines[j]):
        j -= 1
    return j


def owned_start(lines, dash_line, dash_col, floor):
    """First line an entry owns: comment lines directly above its `-`."""
    i = dash_line
    while (
        i - 1 >= floor
        and lines[i - 1].strip().startswith("#")
        and indent_of(lines[i - 1]) <= dash_col
    ):
        i -= 1
    return i


# --- Discovery ---


class Discovery:
    def __init__(self):
        self.cfg = os.path.abspath(CONFIG_DIR)
        self.sources = []
        self.entries = []
        self.warnings = []
        self.files = {}
        self.dirs = []  # (abs dir, kind)

    def load(self, path):
        if path not in self.files:
            self.files[path] = FileInfo(path, read_bytes(path))
        return self.files[path]

    def warn(self, text):
        self.warnings.append(text)

    def run(self):
        cfg_path = os.path.join(self.cfg, "configuration.yaml")
        try:
            cfg = self.load(cfg_path)
        except FileNotFoundError:
            raise RuntimeError(f"no configuration.yaml in {self.cfg}") from None
        if cfg.error:
            raise RuntimeError(f"{cfg_path} does not parse: {cfg.error}")
        if not isinstance(cfg.root, yaml.MappingNode):
            raise RuntimeError(f"{cfg_path} is not a mapping")
        for k, v in cfg.root.value:
            key = k.value if isinstance(k, yaml.ScalarNode) else ""
            domain, _, label = key.partition(" ")
            if domain == "automation" and (key == "automation" or label.strip()):
                self.automation_key(cfg, key, v)
            elif key == "homeassistant" and isinstance(v, yaml.MappingNode):
                if any(
                    isinstance(pk, yaml.ScalarNode) and pk.value == "packages"
                    for pk, _ in v.value
                ):
                    self.warn(
                        "homeassistant: packages is set; packages can carry "
                        "automations too, and v1 does not read them"
                    )
        self.check_ids()
        return self

    def path_of(self, value):
        return os.path.abspath(os.path.join(self.cfg, value))

    def new_source(self, key, tag, path, kind, writable):
        src = {
            "key": key,
            "tag": tag,
            "kind": kind,
            "file": path,
            "entries": 0,
            "writable": writable,
        }
        self.sources.append(src)
        return src

    def automation_key(self, cfg, key, node):
        if isinstance(node, yaml.ScalarNode):
            tag = node.tag
            if tag in NAMED_TAGS:
                src = self.new_source(key, tag, node.value, "invalid", False)
                src["error"] = "a dict, which is not valid automation config"
                self.warn(
                    f"`{key}: {tag} {node.value}` yields a dict, which is not "
                    "valid automation config"
                )
            elif tag == "!include":
                self.include_file(key, tag, self.path_of(node.value))
            elif tag in ("!include_dir_merge_list", "!include_dir_list"):
                self.include_dir(key, tag, self.path_of(node.value))
            return
        src = self.new_source(key, None, cfg.path, "inline", False)
        if isinstance(node, yaml.SequenceNode) or isinstance(node, yaml.MappingNode):
            part = FileInfo.__new__(FileInfo)
            part.__dict__.update(cfg.__dict__)
            part.root, part.inline = node, True
            if isinstance(node, yaml.SequenceNode):
                node.flow_style = True  # never spliced from configuration.yaml
            self.add(src, part.entries(src))
        else:
            self.warn(f"`{key}` has a value this tool does not read")

    def add(self, src, entries):
        for e in entries:
            src["entries"] += 1
            self.entries.append(e)
            if e.id is None:
                self.warn(
                    f"{e.path}:{e.first + 1} has no id: it cannot be addressed "
                    "and Home Assistant gives it no registry entry"
                )

    def include_file(self, key, tag, path):
        src = self.new_source(key, tag, path, "file", True)
        try:
            fi = self.load(path)
        except FileNotFoundError:
            src["error"] = "missing"
            src["writable"] = False
            self.warn(f"`{key}: {tag}` points at {path}, which does not exist")
            return
        if fi.error:
            src["error"] = explain(fi)
            src["writable"] = False
            self.warn(f"{path} does not parse: {explain(fi)}")
            return
        if isinstance(fi.root, yaml.MappingNode):
            src["writable"] = False  # a single automation, read-only
        elif fi.root is not None and (
            not isinstance(fi.root, yaml.SequenceNode) or fi.root.flow_style
        ):
            if not (isinstance(fi.root, yaml.SequenceNode) and not fi.root.value):
                src["writable"] = False
        self.add(src, fi.entries(src))

    def include_dir(self, key, tag, path):
        kind = TAGS[tag]
        writable = kind == "dir_merge_list"
        src = self.new_source(key, tag, path, "directory", writable)
        src["dir_kind"] = kind
        src["files"] = []
        self.dirs.append((os.path.abspath(path), kind))
        if not os.path.isdir(path):
            src["error"] = "missing"
            self.warn(f"`{key}: {tag}` points at {path}, which is not a directory")
            return
        files, ignored = dir_files(path)
        for p, why in ignored:
            self.warn(f"{p}: ignored by Home Assistant under {tag} ({why})")
            src["files"].append({"file": p, "entries": 0, "ignored": why})
        for p in files:
            fi = self.load(p)
            row = {"file": p, "entries": 0}
            src["files"].append(row)
            if fi.error:
                row["error"] = explain(fi)
                self.warn(f"{p} does not parse: {explain(fi)}")
                continue
            if kind == "dir_merge_list":
                if fi.root is None:
                    continue
                if not isinstance(fi.root, yaml.SequenceNode):
                    row["ignored"] = "top level is not a list"
                    self.warn(
                        f"{p}: top level is not a list, so Home Assistant ignores "
                        f"it under {tag} without an error"
                    )
                    continue
                entries = fi.entries(src)
                if fi.root.flow_style and fi.root.value:
                    for e in entries:
                        e.index = None  # flow list: not spliced
            else:
                if fi.root is None:
                    continue
                if not isinstance(fi.root, yaml.MappingNode):
                    row["ignored"] = "not one automation mapping"
                    self.warn(
                        f"{p}: under {tag} each file must be one automation mapping"
                    )
                    continue
                entries = fi.entries(src)
            row["entries"] = len(entries)
            self.add(src, entries)

    def check_ids(self):
        seen = {}
        for e in self.entries:
            if e.id is not None:
                seen.setdefault(e.id, []).append(e)
        for ident, es in seen.items():
            if len(es) > 1:
                where = ", ".join(f"{e.path}:{e.first + 1}" for e in es)
                self.warn(f"id {ident} occurs {len(es)} times ({where})")

    def by_id(self, ident):
        return [e for e in self.entries if e.id == ident]


def dir_files(directory):
    """Files an include directory yields (as HA walks it) and what it ignores."""
    found, ignored = [], []
    for root, dirs, names in os.walk(directory):
        for d in sorted(dirs):
            if d.startswith("."):
                ignored.append((os.path.join(root, d), "dot directory"))
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            p = os.path.join(root, name)
            if name.startswith("."):
                if name.endswith((".yaml", ".yml")):
                    ignored.append((p, "name starts with a dot"))
            elif name.endswith(".yml"):
                ignored.append((p, ".yml; only .yaml is read"))
            elif name.endswith(".yaml") and name != "secrets.yaml":
                found.append(p)
    return found, ignored


# --- Home Assistant side ---


def registry():
    return ha_result({"type": "config/entity_registry/list"}) or []


def entity_for(ident):
    for r in registry():
        if r.get("platform") == "automation" and str(r.get("unique_id")) == ident:
            return r["entity_id"]
    return None


def id_for_entity(entity_id):
    for r in registry():
        if r.get("entity_id") == entity_id and r.get("platform") == "automation":
            return str(r.get("unique_id"))
    raise RuntimeError(f"no automation registered as {entity_id}")


def state_of(entity_id):
    try:
        reply = ha_http("GET", f"/api/states/{entity_id}")
    except RuntimeError as e:
        if getattr(e, "status", None) == 404:
            return None
        raise
    return (reply or {}).get("state")


def reload_id(ident):
    ha_result(
        {
            "type": "call_service",
            "domain": "automation",
            "service": "reload",
            "service_data": {"id": ident},
        }
    )


def wait_for(ident, want_present):
    """Poll until the automation's entity is up (or gone); (entity_id, problem)."""
    deadline = time.monotonic() + POLL_SECONDS
    while True:
        entity_id = entity_for(ident)
        state = state_of(entity_id) if entity_id else None
        if want_present:
            if entity_id and state is not None and state != "unavailable":
                return entity_id, None
            problem = (
                f"{entity_id} is {state}"
                if entity_id and state is not None
                else "no entity appeared for this id"
            )
        else:
            if state is None:
                return entity_id, None
            problem = f"{entity_id} still exists ({state})"
        if time.monotonic() >= deadline:
            return entity_id, problem
        time.sleep(POLL_INTERVAL)


# --- Validation ---


def secret_names(path, cfg):
    """Names (never values) in the secrets.yaml files that apply to `path`."""
    names = set()
    d = os.path.dirname(os.path.abspath(path))
    cfg = os.path.abspath(cfg)
    while True:
        try:
            with open(os.path.join(d, "secrets.yaml"), encoding="utf-8") as f:
                for line in f:
                    if line.startswith((" ", "\t", "#")):
                        continue
                    m = TOP_LEVEL_KEY_RE.match(line)
                    if m:
                        names.add(next(g for g in m.groups() if g is not None))
        except OSError:
            pass
        if d == cfg or os.path.dirname(d) == d:
            return names
        d = os.path.dirname(d)


def jsonable(value):
    if isinstance(value, dict):
        return {
            (k if isinstance(k, str) else json.dumps(k)): jsonable(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def validate_entry(entry, cfg):
    """Check one entry locally and with Home Assistant; raise RuntimeError."""
    fi = entry.fi
    known = secret_names(fi.path, cfg)
    missing = sorted({n for n in walk_tags(entry.node, "!secret") if n not in known})
    if missing:
        raise RuntimeError(
            "secret(s) not in secrets.yaml: "
            + ", ".join(missing)
            + " (names are listed by `ha-secrets keys`)"
        )
    data = jsonable(fi.loader.construct_object(entry.node, deep=True))
    if not isinstance(data.get("id"), str) or not data["id"]:
        raise RuntimeError("the entry needs a string id")
    if "mode" in data and data["mode"] not in MODES:
        raise RuntimeError(
            f"mode must be one of {', '.join(MODES)}, not {data['mode']!r}"
        )
    payload = {}
    for singular, plural in SINGULAR.items():
        for key in (plural, singular):
            if key in data:
                value = data[key]
                if isinstance(value, str):
                    break  # a tagged value: nothing to validate
                payload[plural] = value if isinstance(value, list) else [value]
                break
    if not payload:
        return
    result = ha_result({"type": "validate_config", **payload}) or {}
    problems = [
        f"{key}: {r.get('error')}"
        for key, r in result.items()
        if isinstance(r, dict) and not r.get("valid", True)
    ]
    if problems:
        raise RuntimeError("Home Assistant rejects the entry: " + "; ".join(problems))


# --- Writing ---


def atomic_write(path, raw):
    """Write via a same-directory temp name that no include or git picks up."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.tmp")
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
    else:
        os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def parse_whole(path, text):
    """Parse the file as it would be after a write; RuntimeError names a break."""
    try:
        raw = text.encode("utf-8")
        fi = FileInfo(path, raw)
    except UnicodeEncodeError:
        raise RuntimeError("the result is not valid UTF-8") from None
    if fi.error:
        raise RuntimeError(f"the result would not parse: {explain(fi)}")
    return fi


def explain(fi):
    """The parse error of `fi`, naming the entries that use a vanished anchor."""
    m = re.search(r"found undefined alias '?\"?([^'\"\s]+)", fi.error)
    if not m:
        return fi.error
    name = m.group(1)
    try:
        events = list(yaml.parse(fi.text, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        events = []
    depth, items, key, expect_key = 0, [], None, True
    users = []
    for ev in events:
        if isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth == 2 and isinstance(ev, yaml.MappingStartEvent):
                items.append({"line": ev.start_mark.line, "id": None})
                expect_key = True
        elif isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
            if depth == 2:
                expect_key = True
        elif isinstance(ev, yaml.ScalarEvent) and depth == 2 and items:
            if expect_key:
                key = ev.value
            elif key == "id":
                items[-1]["id"] = ev.value
            expect_key = not expect_key
        elif isinstance(ev, yaml.AliasEvent):
            if ev.anchor == name and items:
                users.append(items[-1])
            if depth == 2:
                expect_key = not expect_key
    names = ", ".join(
        f'"{u["id"]}"' if u["id"] else f"the entry at line {u['line'] + 1}"
        for u in users
    )
    suffix = f"; used by {names}" if names else ""
    return f"{fi.error} (anchor &{name} is no longer defined{suffix})"


def whole_checks(disc, entry_path, new_fi, expect_ids):
    """Cross-source id check on the file as it would be; ids must match `expect_ids`."""
    new_entries = new_fi.entries({"writable": True})
    got = [e.id for e in new_entries]
    if got != expect_ids:
        raise RuntimeError(
            "the edit would change other entries of the file "
            f"(ids {got} instead of {expect_ids}); nothing was written"
        )
    others = {e.id for e in disc.entries if e.path != entry_path and e.id}
    seen = set()
    for ident in got:
        if ident is None:
            continue
        if ident in seen or ident in others:
            raise RuntimeError(f"id {ident} would occur twice; nothing was written")
        seen.add(ident)
    return new_entries


def other_uses(entry):
    """(anchor, entry) pairs: entries of the file that use an anchor `entry` defines."""
    users = []
    for e in entry.fi.entries(entry.source):
        if e.index == entry.index:
            continue
        for name, origin in e.uses:
            if origin is not None and origin.index == entry.index:
                users.append((name, e))
    return users


def commit_change(disc, entry_path, old_raw, new_text, ident, expect_ids, want_present):
    """Write `new_text`, reload `ident`, confirm; undo from memory on failure."""
    new_fi = parse_whole(entry_path, new_text)
    new_entries = whole_checks(disc, entry_path, new_fi, expect_ids)
    target = next((e for e in new_entries if e.id == ident), None)
    if want_present:
        validate_entry(target, disc.cfg)
    atomic_write(entry_path, new_text.encode("utf-8"))
    try:
        reload_id(ident)
        entity_id, problem = wait_for(ident, want_present)
        if problem:
            raise RuntimeError(problem)
    except RuntimeError as e:
        raise RuntimeError(restore(entry_path, old_raw, ident, str(e))) from None
    return new_entries, entity_id


def restore(path, old_raw, ident, error):
    if old_raw is None:
        try:
            os.remove(path)
        except OSError:
            pass
        what = f"restored the original state: removed the new file {path}"
    else:
        atomic_write(path, old_raw)
        what = f"restored the original {path}"
    note = ""
    try:
        reload_id(ident)
    except RuntimeError as e:
        note = f" (reloading it again failed: {e})"
    return f"{error}; {what}{note}"


# --- Entry text for create ---


def id_pair(mapping):
    for k, v in mapping.value:
        if isinstance(k, yaml.ScalarNode) and k.value == "id":
            return k, v
    return None, None


def prepare_input(text):
    """(comment lines, body lines at column 0, id candidate) of the input automation."""
    try:
        root, _, _, _ = scan_text(text)
    except yaml.YAMLError as e:
        raise RuntimeError(
            f"the input does not parse: {' '.join(str(e).split())}"
        ) from None
    lines = split_lines(text)
    if isinstance(root, yaml.SequenceNode):
        if len(root.value) != 1 or not isinstance(root.value[0], yaml.MappingNode):
            raise RuntimeError(
                "the input must be one automation: a mapping or a one-item list"
            )
        mapping = root.value[0]
        head = root.start_mark.line
    elif isinstance(root, yaml.MappingNode):
        mapping = root
        head = mapping.start_mark.line
    else:
        raise RuntimeError(
            "the input must be one automation: a mapping or a one-item list"
        )
    if mapping.flow_style:
        raise RuntimeError("write the automation as a block mapping, not in {...} form")
    comments = [ln.strip() for ln in lines[:head] if ln.strip().startswith("#")]
    first, col = mapping.start_mark.line, mapping.start_mark.column
    body = []
    for i, ln in enumerate(lines[first:]):
        raw = ln.rstrip("\r\n")
        if i == 0:
            body.append(raw[col:])
        elif is_blank(raw):
            body.append("")
        elif indent_of(raw) >= col:
            body.append(raw[col:])
        else:
            raise RuntimeError("the input is indented unevenly; re-indent it first")
    while body and is_blank(body[-1]):
        body.pop()
    body_text = "\n".join(body) + "\n"
    try:
        b_root, _, _, _ = scan_text(body_text)
    except yaml.YAMLError as e:
        raise RuntimeError(
            f"the input does not parse: {' '.join(str(e).split())}"
        ) from None
    k, v = id_pair(b_root)
    candidate = None
    if v is not None:
        if not isinstance(v, yaml.ScalarNode) or not v.tag.startswith("tag:yaml"):
            raise RuntimeError(
                "the input's id must be a plain value, not a tag or alias"
            )
        candidate = v.value.strip() or None
    return comments, body, candidate


def with_id(body, ident):
    """The body with its id written quoted (added as the first key when missing)."""
    text = "\n".join(body) + "\n"
    root, _, _, _ = scan_text(text)
    k, v = id_pair(root)
    quoted = json.dumps(ident, ensure_ascii=False)
    if v is None:
        return [f"id: {quoted}"] + body
    lines = text.split("\n")
    s, e = v.start_mark, v.end_mark
    line = lines[s.line]
    lines[s.line] = line[: s.column] + quoted + line[e.column :]
    return lines[:-1]


def render_entry(comments, body, dash_col, offset, eol):
    pad = " " * dash_col
    out = [pad + c + eol for c in comments]
    for i, line in enumerate(body):
        if i == 0:
            out.append(pad + "-" + " " * (offset - 1) + line + eol)
        elif is_blank(line):
            out.append(eol)
        else:
            out.append(pad + " " * offset + line + eol)
    return out


def file_style(fi):
    """(dash column, content offset) of a file's first entry; (0, 2) when empty."""
    for e in fi.entries({"writable": True}):
        same_line = e.node.start_mark.line == e.dash_line
        return e.dash_col, max(
            e.node.start_mark.column - e.dash_col, 2
        ) if same_line else 2
    return 0, 2


def append_text(fi, new_lines, eol):
    """The file's text with `new_lines` after its last entry, one blank line between."""
    if isinstance(fi.root, yaml.SequenceNode) and fi.root.flow_style:
        if fi.root.value:
            raise RuntimeError(
                "the file is a flow-style list ([...]); rewrite it as a block list first"
            )
        s, e = fi.root.start_mark.index, fi.root.end_mark.index
        after = fi.text[e:]
        return fi.text[:s] + "".join(new_lines) + ("" if not after.strip() else after)
    if fi.root is not None and not isinstance(fi.root, yaml.SequenceNode):
        raise RuntimeError("the file is not a list of automations")
    lines = list(fi.lines)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    if lines and not is_blank(lines[-1]):
        lines.append(eol)
    return "".join(lines + new_lines)


# --- Locating things ---


def resolve_ident(ident):
    if ident.startswith("automation."):
        return id_for_entity(ident)
    return ident


def find_entry(disc, ident):
    found = disc.by_id(ident)
    if not found:
        broken = [w for w in disc.warnings if "does not parse" in w]
        extra = ("; " + "; ".join(broken)) if broken else ""
        raise RuntimeError(
            f"no automation with id {ident} in any source (see `ha-automation files`){extra}"
        )
    if len(found) > 1:
        where = ", ".join(f"{e.path}:{e.first + 1}" for e in found)
        raise RuntimeError(
            f"id {ident} is ambiguous ({where}); make the ids unique first"
        )
    return found[0]


def resolve_target(disc, to):
    path = os.path.abspath(os.path.join(disc.cfg, to))
    hint = (
        "To register a directory, add `automation split: !include_dir_merge_list "
        "automations/` to configuration.yaml and create the directory (ask the "
        "user first, since that edits configuration.yaml)."
    )
    for e in disc.entries:
        if os.path.abspath(e.path) == path:
            if e.writable:
                return path
            raise RuntimeError(
                f"{path} is a read-only source ({e.source['key']}: "
                f"{e.source.get('tag') or 'inline'}); v1 writes to `!include` files "
                "and `!include_dir_merge_list` directories"
            )
    for src in disc.sources:
        if src["kind"] == "file" and os.path.abspath(src["file"]) == path:
            if src["writable"]:
                return path
            raise RuntimeError(
                f"{path} is a read-only source; {src.get('error') or ''}".strip()
            )
    for d, kind in disc.dirs:
        if not path.startswith(d + os.sep):
            continue
        rel = os.path.relpath(path, d).split(os.sep)
        if kind == "dir_list":
            raise RuntimeError(
                f"{path} is under an `!include_dir_list` directory, which is read-only in v1"
            )
        if any(part.startswith(".") for part in rel):
            raise RuntimeError(
                f"{path}: Home Assistant skips names starting with a dot"
            )
        if rel[-1].endswith(".yml"):
            raise RuntimeError(
                f"{path}: Home Assistant reads only .yaml files here, not .yml"
            )
        if not rel[-1].endswith(".yaml") or rel[-1] == "secrets.yaml":
            raise RuntimeError(f"{path} must be a new *.yaml file (not secrets.yaml)")
        if os.path.exists(path):
            fi = disc.files.get(path)
            if fi and fi.root is None and not fi.error:
                return path
            raise RuntimeError(
                f"{path} exists but Home Assistant does not read automations from it "
                "(see `ha-automation files`)"
            )
        return path
    raise RuntimeError(f"{path} is outside every automation include. {hint}")


def pick_id(disc, candidate):
    if candidate is not None:
        if disc.by_id(candidate):
            raise RuntimeError(
                f"id {candidate} already exists; ids must be unique across all files"
            )
        return candidate
    taken = {e.id for e in disc.entries}
    n = int(time.time() * 1000)
    while str(n) in taken:
        n += 1
    return str(n)


# --- Commands ---


def discover():
    return Discovery().run()


def cmd_files(args):
    disc = discover()
    sources = []
    for s in disc.sources:
        row = {k: v for k, v in s.items() if v is not None}
        sources.append(row)
    print_output(
        {
            "config_dir": disc.cfg,
            "total_entries": len(disc.entries),
            "sources": sources,
            "warnings": disc.warnings,
        },
        args.format,
    )


def entity_for_output(ident):
    try:
        return entity_for(ident)
    except (RuntimeError, SystemExit):
        return None


def cmd_get(args):
    disc = discover()
    ident = resolve_ident(args.ident)
    e = find_entry(disc, ident)
    note = ""
    used = [(n, o) for n, o in e.uses if o is not e and o is not None]
    if used:
        parts = ", ".join(
            f'&{n} (defined in "{o.label()}")' for n, o in dict(used).items()
        )
        note = f" (uses anchors from other entries: {parts})"
    if args.format == "json":
        print_output(
            {
                "id": e.id,
                "entity_id": args.ident
                if args.ident.startswith("automation.")
                else entity_for_output(ident),
                "file": e.path,
                "first_line": e.first + 1,
                "last_line": e.last + 1,
                "yaml": "".join(e.fi.lines[e.first : e.last + 1]),
            },
            "json",
        )
        return
    header = f"# ha-automation: {e.path}:{e.first + 1}-{e.last + 1}{note}"
    print(header)
    text = "".join(e.fi.lines[e.first : e.last + 1])
    print(text, end="" if text.endswith("\n") else "\n")


def cmd_create(args):
    disc = discover()
    path = resolve_target(disc, args.to)
    with open(args.file, encoding="utf-8") as f:
        comments, body, candidate = prepare_input(f.read())
    ident = pick_id(disc, candidate)
    body = with_id(body, ident)
    if os.path.exists(path):
        old_raw = read_bytes(path)
        fi = disc.files.get(path) or FileInfo(path, old_raw)
        if fi.error:
            raise RuntimeError(f"{path} does not parse: {fi.error}")
        known = [e.id for e in fi.entries({"writable": True})]
    else:
        old_raw, fi, known = None, FileInfo(path, b""), []
    eol = eol_of(fi.text)
    dash_col, offset = file_style(fi)
    new_lines = render_entry(comments, body, dash_col, offset, eol)
    new_text = append_text(fi, new_lines, eol)
    _, entity_id = commit_change(
        disc, path, old_raw, new_text, ident, known + [ident], True
    )
    created = next(
        e
        for e in parse_whole(path, new_text).entries({"writable": True})
        if e.id == ident
    )
    print_output(
        {
            "id": ident,
            "entity_id": entity_id,
            "file": path,
            "first_line": created.first + 1,
            "last_line": created.last + 1,
            "hint": HINT,
        },
        args.format,
    )


def cmd_update(args):
    disc = discover()
    ident = resolve_ident(args.ident)
    e = find_entry(disc, ident)
    validate_entry(e, disc.cfg)
    try:
        reload_id(ident)
        entity_id, problem = wait_for(ident, True)
    except RuntimeError as err:
        raise RuntimeError(f"{err}; the file is left as you edited it") from None
    if problem:
        raise RuntimeError(f"{problem}; the file is left as you edited it")
    print_output(
        {
            "id": ident,
            "entity_id": entity_id,
            "file": e.path,
            "first_line": e.first + 1,
            "last_line": e.last + 1,
            "reloaded": ident,
            "hint": HINT,
        },
        args.format,
    )


def cmd_delete(args):
    disc = discover()
    ident = resolve_ident(args.ident)
    e = find_entry(disc, ident)
    if not e.writable:
        raise RuntimeError(
            f"{e.path} is a read-only source ({e.source['key']}); v1 deletes only from "
            "`!include` files and `!include_dir_merge_list` directories"
        )
    users = other_uses(e)
    if users:
        names = ", ".join(sorted({f'"{u.label()}" (&{n})' for n, u in users}))
        raise RuntimeError(
            f"refusing to delete: it defines anchors other entries still use: {names}"
        )
    entity_id = entity_for(ident)
    old_raw = e.fi.raw
    lines = e.fi.lines
    new_text = "".join(lines[: e.first] + lines[e.end + 1 :])
    known = [x.id for x in e.fi.entries({"writable": True}) if x.index != e.index]
    commit_change(disc, e.path, old_raw, new_text, ident, known, False)
    removed = False
    if entity_id:
        ha_result({"type": "config/entity_registry/remove", "entity_id": entity_id})
        removed = True
    print_output(
        {
            "id": ident,
            "entity_id": entity_id,
            "file": e.path,
            "deleted": True,
            "registry_entry_removed": removed,
            "hint": HINT,
        },
        args.format,
    )


def main():
    parser = argparse.ArgumentParser(
        prog="ha-automation",
        description="Read, create, apply and delete automations in their YAML files.",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    p = sub.add_parser(
        "files", parents=[FORMAT_PARENT], help="List every automation source"
    )
    p.set_defaults(func=cmd_files)

    p = sub.add_parser("get", parents=[FORMAT_PARENT], help="Print one entry's lines")
    p.add_argument("ident", metavar="id|entity_id")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("create", parents=[FORMAT_PARENT], help="Add an automation")
    p.add_argument("file", help="YAML file holding one automation")
    p.add_argument("--to", required=True, help="File or new *.yaml path to add it to")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser(
        "update", parents=[FORMAT_PARENT], help="Apply an entry edited in place"
    )
    p.add_argument("ident", metavar="id")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser(
        "delete", parents=[FORMAT_PARENT], help="Remove an entry and its registry entry"
    )
    p.add_argument("ident", metavar="id")
    p.set_defaults(func=cmd_delete)

    run_cli(parser, extra_errors=(KeyError, TypeError, AttributeError))


if __name__ == "__main__":
    main()
