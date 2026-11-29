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
import bisect
import json
import os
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
    top_level_key,
)

CONFIG_DIR = os.environ.get("HA_CONFIG_DIR") or "/homeassistant"
# How long to wait for the entity after a reload, and the pause between looks
POLL_SECONDS = 15.0
POLL_INTERVAL = 0.5
MODES = ("single", "restart", "queued", "parallel")
HINT = "run `ha core check` for a full-config check; this tool never runs it"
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
        self.defs = []  # (name, character index)
        self.uses = []
        self.missing = []  # aliases whose anchor is not defined (before them)
        self.secrets = set()  # names given to !secret

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            self.uses.append((event.anchor, event.start_mark.index))
            if event.anchor not in self.anchors:
                self.get_event()
                self.missing.append(event.anchor)
                return yaml.ScalarNode(
                    "tag:yaml.org,2002:null", "", event.start_mark, event.end_mark
                )
        elif event.anchor is not None:
            self.defs.append((event.anchor, event.start_mark.index))
        return super().compose_node(parent, index)


def _placeholder(loader, suffix, node):
    if suffix == "secret" and isinstance(node, yaml.ScalarNode):
        loader.secrets.add(node.value)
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


class Lines(list):
    """Lines with their terminators, and the map from YAML marks to them.

    Only \\n ends a line here, but PyYAML marks also count \\x85, U+2028, U+2029
    and a lone \\r as breaks, so `mark.line` and `mark.column` drift on such
    text. The mark's character `index` is exact, and is mapped back through
    the start offset of every \\n-based line.
    """

    def __init__(self, parts, phantom):
        super().__init__(parts)
        # start offset of every line, and of the empty line after a final \\n
        self.offsets = [0]
        for part in parts:
            self.offsets.append(self.offsets[-1] + len(part))
        if not phantom:
            self.offsets.pop()

    def line_of(self, mark):
        return bisect.bisect_right(self.offsets, mark.index) - 1

    def col_of(self, mark):
        return mark.index - self.offsets[self.line_of(mark)]


def split_lines(text):
    """Lines with their terminators; only \\n ends a line."""
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return Lines(lines, not parts[-1])


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def is_blank(line):
    return not line.strip()


def eol_of(text):
    return "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"


def leaf_end(node, lines):
    """Last line index of a scalar leaf, from its end mark."""
    end = node.end_mark
    end_line = lines.line_of(end)
    start_line = lines.line_of(node.start_mark)
    # a block scalar's end mark sits at the next line's indentation; at EOF
    # without a final newline it sits right after the last character instead
    if lines.col_of(end) == 0 or (
        node.style in ("|", ">") and not lines[end_line][: lines.col_of(end)].strip()
    ):
        return max(end_line - 1, start_line)
    return end_line


def content_end(node, floor, lines):
    """Last line any scalar of `node` sits on, ignoring aliased nodes of earlier lines."""
    best = floor
    stack, seen = [node], set()
    while stack:
        n = stack.pop()
        if id(n) in seen or lines.line_of(n.start_mark) < floor:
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
        self.uses = []  # (name, defined_in_entry_or_None)
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == "id":
                if isinstance(v, yaml.ScalarNode) and v.tag.startswith("tag:yaml"):
                    self.id = v.value.strip() or None

    @property
    def path(self):
        return self.fi.path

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
        # a UTF-8 BOM is not part of the YAML: columns count without it
        self.bom = "\ufeff" if self.text.startswith("\ufeff") else ""
        self.text = self.text[len(self.bom) :]
        self.lines = split_lines(self.text)
        self.error = None
        self.root = None
        self.defs = self.uses = []
        self.loader = None
        try:
            self.root, defs, uses, self.loader = scan_text(self.text)
        except yaml.YAMLError as e:
            self.error = " ".join(str(e).split())
            return
        self.defs = [(n, self.line_at(i)) for n, i in defs]
        self.uses = [(n, self.line_at(i)) for n, i in uses]
        if self.loader.missing:
            found = self.entries({"writable": True})
            parts = []
            for name in dict.fromkeys(self.loader.missing):
                users = [e.label() for e in found if any(n == name for n, _ in e.uses)]
                parts.append(
                    f"&{name} is no longer defined"
                    + (f"; used by {', '.join(users)}" if users else "")
                )
            self.error = "; ".join(parts)
            self.root = None

    def line_at(self, index):
        """The \\n-based line a character index falls on."""
        return bisect.bisect_right(self.lines.offsets, index) - 1

    @property
    def splicable(self):
        """Whether entries can be added to or removed from this file's text."""
        root = self.root
        return root is None or (
            isinstance(root, yaml.SequenceNode) and not (root.flow_style and root.value)
        )

    def entries(self, source, root=None, read_only=False):
        """Entries of a list file (or the single entry of a mapping file).

        `root` is a node inside the file (an inline automation key); `read_only`
        keeps a list's entries from being spliced.
        """
        passed = root is not None
        root = root or self.root
        if root is None:
            return []
        if isinstance(root, yaml.MappingNode):
            e = Entry(self, root, None, source)
            head = self.lines.line_of(root.start_mark)
            e.first = head if passed else 0
            e.end = e.last = content_end(root, head, self.lines)
            self.annotate([e])
            return [e]
        if not isinstance(root, yaml.SequenceNode):
            return []
        mappings = [
            (i, n) for i, n in enumerate(root.value) if isinstance(n, yaml.MappingNode)
        ]
        if read_only or root.flow_style:
            found = []
            for _i, n in mappings:
                e = Entry(self, n, None, source)
                head = self.lines.line_of(n.start_mark)
                e.first = head if root.flow_style else self.dash_of(n)[0]
                e.last = last_nonblank(
                    self.lines, e.first, content_end(n, head, self.lines)
                )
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
        line = self.lines.line_of(item.start_mark)
        col = self.lines.col_of(item.start_mark)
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
        """Record each entry's uses of anchors, with the entry that defines each."""

        def owner(line):
            for e in entries:
                if e.first <= line <= e.end:
                    return e
            return None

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
        self.packages = False
        self.files = {}
        # every file seen: None when a create or delete may write it, else why not
        self.targets = {}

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
                    self.packages = True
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

    def read_only(self, path, src):
        return (
            f"{path} is a read-only source ({src['key']}: {src.get('tag') or 'inline'}); "
            "v1 writes to `!include` files and `!include_dir_merge_list` directories"
        )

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
        self.targets[cfg.path] = self.read_only(cfg.path, src)
        if isinstance(node, (yaml.SequenceNode, yaml.MappingNode)):
            self.add(src, cfg.entries(src, node, read_only=True))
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
            self.targets[path] = f"{path} is a read-only source; missing"
            self.warn(f"`{key}: {tag}` points at {path}, which does not exist")
            return
        except (OSError, RuntimeError) as e:
            src["error"] = f"cannot be read: {e}"
            src["writable"] = False
            self.targets[path] = f"{path} is a read-only source; it cannot be read: {e}"
            self.warn(f"{path} cannot be read: {e}")
            return
        if fi.error:
            src["error"] = fi.error
            src["writable"] = False
            self.targets[path] = f"{path} is a read-only source; {fi.error}"
            self.warn(f"{path} does not parse: {fi.error}")
            return
        src["writable"] = fi.splicable
        self.targets[path] = None if fi.splicable else self.read_only(path, src)
        self.add(src, fi.entries(src))

    def include_dir(self, key, tag, path):
        writable = tag == "!include_dir_merge_list"
        src = self.new_source(key, tag, path, "directory", writable)
        src["files"] = []
        if not os.path.isdir(path):
            src["error"] = "missing"
            self.warn(f"`{key}: {tag}` points at {path}, which is not a directory")
            return
        files, ignored = dir_files(path)
        for p, why in ignored:
            self.targets[p] = f"{p}: ignored by Home Assistant under {tag} ({why})"
            self.warn(f"{p}: ignored by Home Assistant under {tag} ({why})")
            src["files"].append({"file": p, "entries": 0, "ignored": why})
        for p in files:
            row = {"file": p, "entries": 0}
            src["files"].append(row)
            try:
                fi = self.load(p)
            except (OSError, RuntimeError) as e:
                row["error"] = f"cannot be read: {e}"
                self.targets[p] = f"{p} cannot be read: {e}"
                self.warn(f"{p} cannot be read: {e}")
                continue
            self.targets[p] = (
                f"{p} exists but Home Assistant does not read automations from it "
                "(see `ha-automation files`)"
                if writable
                else f"{p} is under an `!include_dir_list` directory, which is read-only in v1"
            )
            if fi.error:
                row["error"] = fi.error
                self.warn(f"{p} does not parse: {fi.error}")
                continue
            if writable:
                if fi.root is None:
                    self.targets[p] = None
                    continue
                if not isinstance(fi.root, yaml.SequenceNode):
                    row["ignored"] = "top level is not a list"
                    self.warn(
                        f"{p}: top level is not a list, so Home Assistant ignores "
                        f"it under {tag} without an error"
                    )
                    continue
                entries = fi.entries(src)
                self.targets[p] = None if fi.splicable else self.read_only(p, src)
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


def skip_reason(name):
    """Why Home Assistant skips a file of this name in an include directory, or None."""
    if name.startswith("."):
        return "name starts with a dot"
    if name.endswith(".yml"):
        return ".yml; only .yaml is read"
    if not name.endswith(".yaml"):
        return "not a .yaml file"
    if name == "secrets.yaml":
        return "secrets.yaml is never read as automations"
    return None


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
            why = skip_reason(name)
            if why is None:
                found.append(p)
            elif name.endswith((".yaml", ".yml")) and name != "secrets.yaml":
                ignored.append((p, why))
    return found, ignored


# --- Home Assistant side ---


def registry():
    return ha_result({"type": "config/entity_registry/list"}) or []


def row_for(ident):
    """The entity registry row of the automation with this id, or None."""
    for r in registry():
        if r.get("platform") == "automation" and str(r.get("unique_id")) == ident:
            return r
    return None


def entity_for(ident):
    row = row_for(ident)
    return row["entity_id"] if row else None


def id_for_entity(entity_id):
    for r in registry():
        if r.get("entity_id") == entity_id and r.get("platform") == "automation":
            return str(r.get("unique_id"))
    raise RuntimeError(f"no automation registered as {entity_id}")


def state_of(entity_id):
    """The entity's live state, or None when there is no live entity.

    An automation whose config is gone but whose registry row remains shows up
    as an `unavailable` placeholder with `restored: true` until the row is
    removed; that is no live entity either (seen on HA 2026.11)."""
    try:
        reply = ha_http("GET", f"/api/states/{entity_id}")
    except RuntimeError as e:
        if getattr(e, "status", None) == 404:
            return None
        raise
    reply = reply or {}
    if (reply.get("attributes") or {}).get("restored"):
        return None
    return reply.get("state")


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
    """Poll until the automation's entity is up (or gone): (entity_id, note).

    A registry-disabled automation has no state, so it counts as present as soon
    as its row exists, with a note saying the state could not be confirmed.
    RuntimeError at the deadline.
    """
    deadline = time.monotonic() + POLL_SECONDS
    while True:
        row = row_for(ident)
        entity_id = row["entity_id"] if row else None
        if want_present and row and row.get("disabled_by"):
            return entity_id, (
                f"{entity_id} is disabled in the entity registry "
                f"({row['disabled_by']}), so its state cannot be confirmed"
            )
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
            raise RuntimeError(problem)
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
                    if name := top_level_key(line):
                        names.add(name)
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
    data = jsonable(fi.loader.construct_object(entry.node, deep=True))
    missing = sorted(fi.loader.secrets - secret_names(fi.path, cfg))
    if missing:
        raise RuntimeError(
            "secret(s) not in secrets.yaml: "
            + ", ".join(missing)
            + " (names are listed by `ha-secrets keys`)"
        )
    if entry.id is None or data.get("id") is None:
        raise RuntimeError("the entry needs an id (a plain scalar)")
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
    path = os.path.realpath(path)  # write through a symlinked include file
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
    fi = FileInfo(path, text.encode("utf-8"))
    if fi.error:
        raise RuntimeError(f"the result would not parse: {fi.error}")
    return fi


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


def commit_change(disc, entry_path, old_raw, new_text, ident, expect_ids, want_present):
    """Write `new_text`, reload `ident`, confirm; undo from memory on failure."""
    new_fi = parse_whole(entry_path, new_text)
    new_entries = whole_checks(disc, entry_path, new_fi, expect_ids)
    target = next((e for e in new_entries if e.id == ident), None)
    had_row = True  # unknown counts as "had one", so a rollback never removes it
    if want_present:
        validate_entry(target, disc.cfg)
        try:
            had_row = row_for(ident) is not None
        except (RuntimeError, OSError, SystemExit):
            pass
    atomic_write(entry_path, new_text.encode("utf-8"))
    try:
        reload_id(ident)
        entity_id, note = wait_for(ident, want_present)
    except BaseException as e:
        why = str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}"
        message = restore(entry_path, old_raw, ident, why)
        if not had_row:
            message += drop_new_row(ident)
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        raise RuntimeError(message) from None
    return new_entries, entity_id, note


def drop_new_row(ident):
    """Remove the registry row a failed create left behind (HA registers the id
    even when the entry fails to load, and keeps it as an unavailable entity)."""
    try:
        row = row_for(ident)
        if row is None:
            return ""
        ha_result(
            {"type": "config/entity_registry/remove", "entity_id": row["entity_id"]}
        )
        return f"; removed the registry entry {row['entity_id']} it had created"
    except (RuntimeError, OSError, SystemExit) as e:
        return f" (removing its registry entry failed: {e})"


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
    except (RuntimeError, OSError) as e:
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
        head = lines.line_of(root.start_mark)
    elif isinstance(root, yaml.MappingNode):
        mapping = root
        head = lines.line_of(mapping.start_mark)
    else:
        raise RuntimeError(
            "the input must be one automation: a mapping or a one-item list"
        )
    if mapping.flow_style:
        raise RuntimeError("write the automation as a block mapping, not in {...} form")
    comments = [ln.strip() for ln in lines[:head] if ln.strip().startswith("#")]
    first, col = lines.line_of(mapping.start_mark), lines.col_of(mapping.start_mark)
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
    k, v = id_pair(mapping)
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
    where = split_lines(text)
    s, e = v.start_mark, v.end_mark
    n = where.line_of(s)
    line = lines[n]
    if s.index == e.index:  # `id:` with no value: the id goes after the colon
        lines[n] = (
            line[: where.col_of(s)].rstrip() + " " + quoted + line[where.col_of(e) :]
        )
        return lines[:-1]
    lines[n] = line[: where.col_of(s)] + quoted + line[where.col_of(e) :]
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
        start = e.node.start_mark
        same_line = fi.lines.line_of(start) == e.dash_line
        return e.dash_col, max(
            fi.lines.col_of(start) - e.dash_col, 2
        ) if same_line else 2
    return 0, 2


def ends_in_keep_scalar(fi):
    """Whether the file's last scalar is a block scalar with a `+` (keep) indicator.

    Its trailing blank lines are content, so a separating blank line would
    change the value.
    """
    last, stack, seen = None, [fi.root], set()
    while stack:
        n = stack.pop()
        if n is None or id(n) in seen:
            continue
        seen.add(id(n))
        if isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                stack += [k, v]
        elif isinstance(n, yaml.SequenceNode):
            stack += n.value
        elif last is None or n.end_mark.index > last.end_mark.index:
            last = n
    if last is None or last.style not in ("|", ">"):
        return False
    start = last.start_mark.index
    stop = fi.text.find("\n", start)
    header = fi.text[start : stop if stop >= 0 else len(fi.text)].split("#")[0]
    return "+" in header


def append_text(fi, new_lines, eol):
    """The file's text with `new_lines` after its last entry, one blank line between."""
    if isinstance(fi.root, yaml.SequenceNode) and fi.root.flow_style:
        s, e = fi.root.start_mark.index, fi.root.end_mark.index
        after = fi.text[e:]
        return (
            fi.bom
            + fi.text[:s]
            + "".join(new_lines)
            + ("" if not after.strip() else after)
        )
    lines = list(fi.lines)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    if lines and not is_blank(lines[-1]) and not ends_in_keep_scalar(fi):
        lines.append(eol)
    return fi.bom + "".join(lines + new_lines)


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
    if path in disc.targets:
        if disc.targets[path]:
            raise RuntimeError(disc.targets[path])
        return path
    for src in disc.sources:
        d = os.path.abspath(src["file"])
        if src["kind"] != "directory" or not path.startswith(d + os.sep):
            continue
        if src["tag"] == "!include_dir_list":
            raise RuntimeError(
                f"{path} is under an `!include_dir_list` directory, which is read-only in v1"
            )
        rel = os.path.relpath(path, d).split(os.sep)
        why = (
            "name starts with a dot"
            if any(part.startswith(".") for part in rel)
            else skip_reason(rel[-1])
        )
        if why:
            raise RuntimeError(f"{path}: Home Assistant skips it ({why})")
        if os.path.exists(path):
            raise RuntimeError(
                f"{path} exists but Home Assistant does not read automations from it "
                "(see `ha-automation files`)"
            )
        return path
    dirs = [
        os.path.relpath(src["file"], disc.cfg) + "/"
        for src in disc.sources
        if src["kind"] == "directory" and src["tag"] == "!include_dir_merge_list"
    ]
    if dirs:
        hint = (
            "Put it in a `*.yaml` file under "
            + " or ".join(f"`{d}`" for d in dirs)
            + ", which Home Assistant already reads."
        )
    else:
        hint = (
            "To register a directory, add `automation split: !include_dir_merge_list "
            "automations/` to configuration.yaml and create the directory (ask the "
            "user first, since that edits configuration.yaml)."
        )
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
    except (RuntimeError, OSError, SystemExit):
        return None


def dependents(disc, e):
    """Other entries of the same file whose anchors are defined in entry `e`.

    Entry objects are rebuilt per call, so origins are compared by position.
    """
    return [
        x
        for x in disc.entries
        if x.fi is e.fi
        and x.first != e.first
        and any(o is not None and o.first == e.first for _, o in x.uses)
    ]


def orphans(disc):
    """(rows of loaded automations that no discovered entry holds, note).

    A row counts when its platform is automation, its unique_id is in no
    discovered entry and its entity still has a state. A lookup failure
    yields a note instead of rows.
    """
    if disc.packages:
        return (
            [],
            "orphan check skipped: homeassistant: packages is set and packages are not read",
        )
    known = {x.id for x in disc.entries if x.id}
    try:
        found = []
        for r in registry():
            if r.get("platform") != "automation" or str(r.get("unique_id")) in known:
                continue
            if state_of(r["entity_id"]) is not None:
                found.append(
                    {"id": str(r.get("unique_id")), "entity_id": r["entity_id"]}
                )
    except (RuntimeError, OSError, SystemExit) as err:
        return [], f"orphan check failed: {err}"
    return found, None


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
    users = [x.label() for x in dependents(disc, e)]
    if users:
        note += f" (defines anchors used by: {', '.join(users)})"
    text = e.lines()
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
                "used_by": users,
                "yaml": text,
            },
            "json",
        )
        return
    header = f"# ha-automation: {e.path}:{e.first + 1}-{e.last + 1}{note}"
    print(header)
    print(text, end="" if text.endswith("\n") else "\n")


def cmd_create(args):
    disc = discover()
    path = resolve_target(disc, args.to)
    with open(args.file, encoding="utf-8") as f:
        comments, body, candidate = prepare_input(f.read())
    ident = pick_id(disc, candidate)
    body = with_id(body, ident)
    fi = disc.files.get(path)
    if fi:
        old_raw = fi.raw
    else:
        old_raw, fi = None, FileInfo(path, b"")
    known = [e.id for e in fi.entries({"writable": True})]
    eol = eol_of(fi.text)
    dash_col, offset = file_style(fi)
    new_lines = render_entry(comments, body, dash_col, offset, eol)
    new_text = append_text(fi, new_lines, eol)
    new_entries, entity_id, note = commit_change(
        disc, path, old_raw, new_text, ident, known + [ident], True
    )
    created = next(e for e in new_entries if e.id == ident)
    print_output(
        {
            "id": ident,
            "entity_id": entity_id,
            "file": path,
            "first_line": created.first + 1,
            "last_line": created.last + 1,
            **({"note": note} if note else {}),
            "hint": HINT,
        },
        args.format,
    )


def cmd_update(args):
    disc = discover()
    ident = resolve_ident(args.ident)
    e = find_entry(disc, ident)
    deps = [x for x in dependents(disc, e) if x.id]
    validate_entry(e, disc.cfg)
    for x in deps:
        try:
            validate_entry(x, disc.cfg)
        except RuntimeError as err:
            raise RuntimeError(
                f"{x.id}, which uses an anchor of {ident}: {err}; "
                "the file is left as you edited it"
            ) from None
    notes = []
    for target in [e] + deps:
        try:
            reload_id(target.id)
            entity_id, note = wait_for(target.id, True)
        except RuntimeError as err:
            who = (
                "" if target is e else f"{target.id}, which uses an anchor of {ident}: "
            )
            raise RuntimeError(
                f"{who}{err}; the file is left as you edited it"
            ) from None
        if target is e:
            main_entity = entity_id
        if note:
            notes.append(note)
    lost, orphan_note = orphans(disc)
    if orphan_note:
        notes.append(orphan_note)
    print_output(
        {
            "id": ident,
            "entity_id": main_entity,
            "file": e.path,
            "first_line": e.first + 1,
            "last_line": e.last + 1,
            "reloaded": ident,
            **({"also_reloaded": [x.id for x in deps]} if deps else {}),
            **(
                {
                    "orphaned": lost,
                    "orphaned_hint": "these automations are loaded but no longer "
                    "in any file; an id changed in place leaves the old one behind",
                }
                if lost
                else {}
            ),
            **({"note": "; ".join(notes)} if notes else {}),
            "hint": HINT,
        },
        args.format,
    )


def cmd_delete(args):
    disc = discover()
    ident = resolve_ident(args.ident)
    e = find_entry(disc, ident)
    if disc.targets[e.path]:
        raise RuntimeError(disc.targets[e.path])
    entity_id = entity_for(ident)
    old_raw = e.fi.raw
    lines = e.fi.lines
    new_text = e.fi.bom + "".join(lines[: e.first] + lines[e.end + 1 :])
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
