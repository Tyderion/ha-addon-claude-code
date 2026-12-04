"""ha_entries — the engine behind ha-automation and ha-script.

Both tools read, create, move, apply and delete the entries of one Home
Assistant domain in the YAML files that hold them, editing only the lines of
the entry and leaving every other byte of the file alone. What differs between
the domains is one `Kind` object that a tool script hands to run(): its names,
its include tags, how entries sit in a file (a list of mappings, or a mapping
of key to mapping), how identity and reload work, and what a valid entry is.
Everything else lives here.
"""

import argparse
import bisect
import json
import os
import re
import time

import yaml
from ha_lib import (
    FORMAT_PARENT,
    ha_http,
    ha_result,
    print_output,
    run_cli,
    top_level_key,
)

CONFIG_DIR = os.environ.get("HA_CONFIG_DIR") or "/homeassistant"
# How long to wait for an entity after a reload, and the pause between looks
POLL_SECONDS = 15.0
POLL_INTERVAL = 0.5
MODES = ("single", "restart", "queued", "parallel")
HINT = "run `ha core check` for a full-config check; this tool never runs it"
STR_TAG = "tag:yaml.org,2002:str"

# The Kind of the tool that is running; set by run()
KIND = None


# --- Parsing: positions only, no values ---


class Scan(yaml.SafeLoader):
    """A loader that records anchor definitions and uses with their lines.

    compose() resolves aliases but nodes keep no anchor names, so the two are
    noted as the composer passes them. The same class constructs one entry's
    value for validation, with every tag replaced by a placeholder.
    """

    def __init__(self, stream):
        super().__init__(stream)
        self.defs = []  # (name, mark), in document order
        self.uses = []
        self.missing = []  # aliases whose anchor is not defined (before them)

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            self.uses.append((event.anchor, event.start_mark))
            if event.anchor not in self.anchors:
                self.get_event()
                self.missing.append(event.anchor)
                return yaml.ScalarNode(
                    "tag:yaml.org,2002:null", "", event.start_mark, event.end_mark
                )
        elif event.anchor is not None:
            self.defs.append((event.anchor, event.start_mark))
        return super().compose_node(parent, index)


def _placeholder(loader, suffix, node):
    return f"<{suffix}>"


Scan.add_multi_constructor("!", _placeholder)


def scan_text(text):
    """Compose `text`: (root node or None, the loader with its anchor notes)."""
    loader = Scan(text)
    try:
        root = loader.get_single_node()
    finally:
        loader.dispose()
    return root, loader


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
            continue
        if n.flow_style:  # a closing bracket can sit on a line of its own
            best = max(best, lines.line_of(n.end_mark))
    return best


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def decode(raw, path):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError(f"{path} is not UTF-8") from None


def last_nonblank(lines, first, end):
    j = min(end, len(lines) - 1)
    while j > first and is_blank(lines[j]):
        j -= 1
    return j


def block_end(lines, end, col):
    """Last line of the block that goes on after line `end`: the following lines
    that are blank or indented deeper than `col`."""
    j = end + 1
    while j < len(lines) and (is_blank(lines[j]) or indent_of(lines[j]) > col):
        j += 1
    return j - 1


def scalars(node):
    """Each scalar under `node` once, aliased parts included."""
    stack, seen = [node], set()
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
        else:
            yield n


def value_of(mapping, name):
    """The value node under `name` in a mapping node (the last, if repeated), or None."""
    found = None
    for k, v in mapping.value:
        if isinstance(k, yaml.ScalarNode) and k.value == name:
            found = v
    return found


def owned_start(lines, line, col, floor):
    """First line an entry owns: comment lines directly above its `-` or key."""
    i = line
    while (
        i - 1 >= floor
        and lines[i - 1].strip().startswith("#")
        and indent_of(lines[i - 1]) <= col
    ):
        i -= 1
    return i


def dash_of(lines, item):
    """(line, column) of the `-` that opens a list item."""
    line = lines.line_of(item.start_mark)
    col = lines.col_of(item.start_mark)
    before = lines[line][:col]
    if before.strip() == "-" or before.strip().endswith("-"):
        return line, before.rindex("-")
    j = line - 1
    while j >= 0:
        s = lines[j].strip()
        if s.startswith("-"):
            return j, lines[j].index("-")
        if s and not s.startswith("#"):
            break
        j -= 1
    return line, max(col - 2, 0)


class Entry:
    """One entry: where its lines are and how it is included."""

    def __init__(self, fi, node, index, ident):
        self.fi = fi
        self.node = node
        self.index = index  # position among the file's entries, None when read-only
        self.id = ident
        self.first = self.last = self.end = 0
        self.line = 0  # line of the `-` or key that opens the entry
        self.col = 0  # its column
        self.content_end = 0
        self.uses = []  # (name, defined_in_entry_or_None)

    @property
    def path(self):
        return self.fi.path

    def lines(self):
        return "".join(self.fi.lines[self.first : self.last + 1])

    def label(self):
        return self.id or f"entry {self.index + 1 if self.index is not None else 1}"


def whole_file_entry(fi, node, ident, first):
    """The one entry a whole file (or an inline mapping) is."""
    e = Entry(fi, node, None, ident)
    e.line = e.first = first
    head = fi.lines.line_of(node.start_mark)
    e.end = e.last = e.content_end = content_end(node, head, fi.lines)
    fi.annotate([e])
    return e


class FileInfo:
    """A parsed YAML file and the entries it holds."""

    def __init__(self, path, raw):
        self.path = path
        self.raw = raw
        self.text = decode(raw, path)
        # a UTF-8 BOM is not part of the YAML: columns count without it
        self.bom = "﻿" if self.text.startswith("﻿") else ""
        self.text = self.text[len(self.bom) :]
        self.lines = split_lines(self.text)
        self.error = None
        self.root = None
        self.defs = self.uses = []  # (anchor name, line)
        self.loader = None
        self.skipped = []  # why some keys are no entry; refilled by entries()
        self.hidden = []  # (name, line) of those keys that have a name
        try:
            self.root, self.loader = scan_text(self.text)
        except yaml.YAMLError as e:
            self.error = " ".join(str(e).split())
            return
        root = self.root
        if (
            isinstance(root, yaml.ScalarNode)
            and root.tag == "tag:yaml.org,2002:null"
            and not root.value
            and not self.loader.defs
        ):
            self.root = None  # a file of only `---` (and comments) is empty
        self.defs = [(n, self.lines.line_of(m)) for n, m in self.loader.defs]
        self.uses = [(n, self.lines.line_of(m)) for n, m in self.loader.uses]
        if self.loader.missing:
            found = self.entries()
            parts = []
            for name in dict.fromkeys(self.loader.missing):
                users = [e.label() for e in found if any(n == name for n, _ in e.uses)]
                parts.append(
                    f"&{name} is no longer defined"
                    + (f"; used by {', '.join(users)}" if users else "")
                )
            self.error = "; ".join(parts)
            self.root = None

    @property
    def splicable(self):
        """Whether entries can be added to or removed from this file's text."""
        return KIND.splicable(self.root)

    def entries(self, root=None):
        """The file's entries; `root` is a node inside the file (an inline key's
        value), whose entries are never spliced."""
        return KIND.entries(self, root)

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
            for dname, dline in self.defs:
                if dname == name and dline <= line:
                    origin = owner(dline)
            e.uses.append((name, origin))


# --- Kinds: what differs between automations and scripts ---


class Kind:
    """What a tool supplies. Subclass ListKind or MapKind (how its entries sit in
    a file) and fill in the names, tags and checks."""

    domain = ""  # config key, registry platform, entity prefix, reload service
    tool = ""  # the command's name, for messages
    noun = ""
    plural = ""
    id_word = "id"
    merge_tag = ""  # directory include whose files are written and created in
    single_tag = ""  # directory include of one entry per file; read-only
    bad_tags = ()  # tags that yield a shape this domain cannot use
    bad_yields = ""  # what those tags yield, for the message
    example_dir = ""  # the directory a hint proposes to add
    per_id_reload = True  # whether a reload covers one id (else the whole domain)
    root_node = None  # node class of a file's top level
    root_word = ""
    id_key = None  # the key inside an entry that holds its id, if any

    def splicable(self, root):
        """Whether entries can be added to or removed from a file with this top level."""
        return root is None or (
            isinstance(root, self.root_node) and not (root.flow_style and root.value)
        )

    def check_ident(self, ident):
        """RuntimeError when `ident` cannot be used as this domain's id."""

    def resolve(self, ident):
        """The id behind what the user typed (an id or an entity_id)."""
        return ident

    def check(self, entry, data):
        """RuntimeError for an invalid entry (`data`: its value with tags as
        placeholders); else the validate_config payload, {} to skip it."""
        raise NotImplementedError

    def reload_command(self, ident):
        command = {"type": "call_service", "domain": self.domain, "service": "reload"}
        if self.per_id_reload:
            command["service_data"] = {"id": ident}
        return command

    def input_error(self, root):
        """RuntimeError when the input's top level is a misunderstanding."""


class ListKind(Kind):
    """Entries are mappings in a list; each carries its own `id:`."""

    root_node = yaml.SequenceNode
    root_word = "a list"
    id_key = "id"

    def node_id(self, node):
        v = value_of(node, "id")
        if isinstance(v, yaml.ScalarNode) and v.tag.startswith("tag:yaml"):
            return v.value.strip() or None
        return None

    def file_problem(self, fi):
        return None

    def single_entries(self, fi, path):
        return self.entries(fi)

    def entries(self, fi, root=None):
        fi.skipped = []
        passed = root is not None
        root = root or fi.root
        if root is None:
            return []
        if isinstance(root, yaml.MappingNode):
            head = fi.lines.line_of(root.start_mark)
            return [
                whole_file_entry(fi, root, self.node_id(root), head if passed else 0)
            ]
        if not isinstance(root, yaml.SequenceNode):
            return []
        lines = fi.lines
        mappings = [
            (i, n) for i, n in enumerate(root.value) if isinstance(n, yaml.MappingNode)
        ]
        if passed or root.flow_style:
            found = []
            for _i, n in mappings:
                e = Entry(fi, n, None, self.node_id(n))
                head = lines.line_of(n.start_mark)
                e.first = head if root.flow_style else dash_of(lines, n)[0]
                e.last = last_nonblank(lines, e.first, content_end(n, head, lines))
                e.end = e.last
                found.append(e)
            fi.annotate(found)
            return found
        found = []
        floor = 0
        for index, item in mappings:
            e = Entry(fi, item, index, self.node_id(item))
            e.line, e.col = dash_of(lines, item)
            e.content_end = content_end(item, e.line, lines)
            e.first = owned_start(lines, e.line, e.col, floor)
            floor = e.content_end + 1
            found.append(e)
        for i, e in enumerate(found):
            e.end = block_end(lines, e.content_end, e.col)
            if i + 1 < len(found):
                e.end = min(e.end, found[i + 1].first - 1)
            e.last = last_nonblank(lines, e.first, e.end)
        fi.annotate(found)
        return found

    def style(self, fi):
        """(dash column, content offset) of a file's first entry; (0, 2) when empty."""
        for e in fi.entries():
            start = e.node.start_mark
            same_line = fi.lines.line_of(start) == e.line
            return e.col, max(fi.lines.col_of(start) - e.col, 2) if same_line else 2
        return 0, 2

    def input_items(self, root, lines):
        if isinstance(root, yaml.SequenceNode):
            nodes = root.value
        elif isinstance(root, yaml.MappingNode):
            nodes = [root]
        else:
            nodes = []
        if not nodes or not all(isinstance(n, yaml.MappingNode) for n in nodes):
            raise RuntimeError(
                f"the input must be one or more {self.plural}: a mapping, "
                "or a list of mappings"
            )
        items = []
        for n in nodes:
            if n.flow_style:
                raise RuntimeError(
                    f"write the {self.noun} as a block mapping, not in {{...}} form"
                )
            v = value_of(n, "id")
            ident = None
            if v is not None:
                if not isinstance(v, yaml.ScalarNode) or not v.tag.startswith(
                    "tag:yaml"
                ):
                    raise RuntimeError(
                        "the input's id must be a plain value, not a tag or alias"
                    )
                ident = v.value.strip() or None
            lead = dash_of(lines, n)[1] if root is not n else -1
            items.append(
                Item(
                    n,
                    None,
                    lines.line_of(n.start_mark),
                    lines.col_of(n.start_mark),
                    lead,
                    ident,
                )
            )
        return items

    def render_entry(self, body, style, eol):
        pad, offset = " " * style[0], style[1]
        out = []
        for i, line in enumerate(body):
            if i == 0:
                out.append(pad + "-" + " " * (offset - 1) + line + eol)
            elif line == "":
                out.append(eol)
            else:
                out.append(pad + " " * offset + line + eol)
        return out

    def new_ident(self, taken):
        n = int(time.time() * 1000)
        while str(n) in taken:
            n += 1
        return str(n)

    def fix_ident(self, item):
        return with_id(item.body, item.ident)


class MapKind(Kind):
    """Entries are the values of a mapping; the key is the id."""

    root_node = yaml.MappingNode
    root_word = "a mapping"

    def file_problem(self, fi):
        if fi.root is None or isinstance(fi.root, yaml.MappingNode):
            return None
        return f"top level is not a mapping of {self.plural}"

    def single_entries(self, fi, path):
        """The whole file is one entry, named after the file."""
        fi.skipped = []
        stem = os.path.splitext(os.path.basename(path))[0]
        return [whole_file_entry(fi, fi.root, stem, 0)]

    def non_entry(self, k, v):
        """Why this key/value pair is not an entry this tool can address, or None."""
        if not isinstance(k, yaml.ScalarNode):
            return "a complex key"
        if k.tag == "tag:yaml.org,2002:merge" or k.value == "<<":
            return "a merge key"
        if v.start_mark.index < k.start_mark.index:
            return "an alias"
        if isinstance(v, yaml.ScalarNode) and not v.tag.startswith("tag:yaml"):
            return f"a {v.tag} value"
        if not isinstance(v, yaml.MappingNode):
            return "not a mapping"
        return None

    def entries(self, fi, root=None):
        fi.skipped, fi.hidden = [], []
        root = root or fi.root
        if not isinstance(root, yaml.MappingNode):
            return []
        lines = fi.lines
        slots = []  # every key, entries or not, so no entry swallows a neighbour
        floor = 0
        for k, v in root.value:
            line = lines.line_of(k.start_mark)
            col = lines.col_of(k.start_mark)
            end = content_end(v, line, lines)
            slots.append((k, v, line, col, owned_start(lines, line, col, floor), end))
            floor = end + 1
        found = []
        for i, (k, v, line, col, first, end) in enumerate(slots):
            why = self.non_entry(k, v)
            if why:
                name = k.value if isinstance(k, yaml.ScalarNode) else "?"
                fi.skipped.append(
                    f"{fi.path}:{line + 1}: `{name}` is {why}: this tool does not "
                    f"read or edit it as a {self.noun}"
                )
                if isinstance(k, yaml.ScalarNode) and why != "a merge key":
                    fi.hidden.append((name, line))
                continue
            e = Entry(fi, v, len(found), k.value)
            e.line, e.col, e.first, e.content_end = line, col, first, end
            e.end = block_end(lines, end, col)
            if i + 1 < len(slots):
                e.end = min(e.end, slots[i + 1][4] - 1)
            e.last = last_nonblank(lines, e.first, e.end)
            found.append(e)
        fi.annotate(found)
        return found

    def style(self, fi):
        """(key column, 0) of a file's first entry; (0, 0) when empty."""
        for e in fi.entries():
            return e.col, 0
        return 0, 0

    def input_items(self, root, lines):
        if not isinstance(root, yaml.MappingNode) or not root.value or root.flow_style:
            raise RuntimeError(
                f"the input must map each {self.id_word} to its {self.noun}: "
                "a block mapping with at least one entry"
            )
        self.input_error(root)
        items = []
        for k, v in root.value:
            why = self.non_entry(k, v)
            name = k.value if isinstance(k, yaml.ScalarNode) else "?"
            if why:
                raise RuntimeError(
                    f"`{name}` is {why}; each {self.id_word} needs the {self.noun}'s "
                    "settings as a mapping below it"
                )
            if v.flow_style:
                raise RuntimeError(
                    f"write `{name}` as a block mapping, not in {{...}} form"
                )
            col = lines.col_of(k.start_mark)
            items.append(Item(v, k, lines.line_of(k.start_mark), col, col, k.value))
        return items

    def render_entry(self, body, style, eol):
        pad = " " * style[0]
        return [eol if line == "" else pad + line + eol for line in body]

    def fix_ident(self, item):
        """A key that would not load as a string is written quoted."""
        body = item.body
        if item.key.tag != STR_TAG:
            length = item.key.end_mark.index - item.key.start_mark.index
            body = [json.dumps(item.ident) + body[0][length:]] + body[1:]
        return body


# --- Discovery ---


class Discovery:
    def __init__(self):
        self.cfg = os.path.abspath(CONFIG_DIR)
        self.sources = []
        self.entries = []
        self.warnings = []
        self.packages = False
        self.hidden = {}  # name -> where, of keys that are no entry but hold a name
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
            if domain == KIND.domain and (key == KIND.domain or label.strip()):
                self.domain_key(cfg, key, v)
            elif key == "homeassistant" and isinstance(v, yaml.MappingNode):
                if any(
                    isinstance(pk, yaml.ScalarNode) and pk.value == "packages"
                    for pk, _ in v.value
                ):
                    self.packages = True
                    self.warn(
                        f"homeassistant: packages is set; packages can carry "
                        f"{KIND.plural} too, and v1 does not read them"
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
            f"v1 writes to `!include` files and `{KIND.merge_tag}` directories"
        )

    def domain_key(self, cfg, key, node):
        if isinstance(node, yaml.ScalarNode):
            tag = node.tag
            if tag in KIND.bad_tags:
                src = self.new_source(key, tag, node.value, "invalid", False)
                src["error"] = (
                    f"{KIND.bad_yields}, which is not valid {KIND.noun} config"
                )
                self.warn(
                    f"`{key}: {tag} {node.value}` yields {KIND.bad_yields}, which "
                    f"is not valid {KIND.noun} config"
                )
            elif tag == "!include":
                self.include_file(key, tag, self.path_of(node.value))
            elif tag in (KIND.merge_tag, KIND.single_tag):
                self.include_dir(key, tag, self.path_of(node.value))
            return
        src = self.new_source(key, None, cfg.path, "inline", False)
        self.targets[cfg.path] = self.read_only(cfg.path, src)
        if isinstance(node, (yaml.SequenceNode, yaml.MappingNode)):
            self.add(src, cfg, cfg.entries(node))
        else:
            self.warn(f"`{key}` has a value this tool does not read")

    def add(self, src, fi, entries):
        for w in fi.skipped:
            self.warn(w)
        fi.skipped = []
        for name, line in fi.hidden:
            self.hidden.setdefault(name, []).append(f"{fi.path}:{line + 1}")
        fi.hidden = []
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

        def unusable(error, warning):
            src["error"] = error
            src["writable"] = False
            self.targets[path] = f"{path} is a read-only source; {error}"
            self.warn(warning)

        try:
            fi = self.load(path)
        except FileNotFoundError:
            unusable(
                "missing", f"`{key}: {tag}` points at {path}, which does not exist"
            )
            return
        except (OSError, RuntimeError) as e:
            unusable(f"cannot be read: {e}", f"{path} cannot be read: {e}")
            return
        if fi.error:
            unusable(fi.error, f"{path} does not parse: {fi.error}")
            return
        problem = KIND.file_problem(fi)
        if problem:
            unusable(problem, f"{path}: {problem}")
            return
        src["writable"] = fi.splicable
        self.targets[path] = None if fi.splicable else self.read_only(path, src)
        self.add(src, fi, fi.entries())

    def include_dir(self, key, tag, path):
        writable = tag == KIND.merge_tag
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
                f"{p} exists but Home Assistant does not read {KIND.plural} from it "
                f"(see `{KIND.tool} files`)"
                if writable
                else f"{p} is under an `{tag}` directory, which is read-only in v1"
            )
            if fi.error:
                row["error"] = fi.error
                self.warn(f"{p} does not parse: {fi.error}")
                continue
            if writable:
                if fi.root is None:
                    self.targets[p] = None
                    continue
                if not isinstance(fi.root, KIND.root_node):
                    why = f"top level is not {KIND.root_word}"
                    row["ignored"] = why
                    self.warn(
                        f"{p}: {why}, so Home Assistant ignores it under {tag} "
                        "without an error"
                    )
                    continue
                entries = fi.entries()
                self.targets[p] = None if fi.splicable else self.read_only(p, src)
            else:
                if fi.root is None:
                    continue
                if not isinstance(fi.root, yaml.MappingNode):
                    row["ignored"] = f"not one {KIND.noun} mapping"
                    self.warn(
                        f"{p}: under {tag} each file must be one {KIND.noun} mapping"
                    )
                    continue
                entries = KIND.single_entries(fi, p)
            row["entries"] = len(entries)
            self.add(src, fi, entries)

    def check_ids(self):
        seen = {}
        for e in self.entries:
            if e.id is not None:
                seen.setdefault(e.id, []).append(e)
        for ident, es in seen.items():
            if len(es) > 1:
                where = ", ".join(f"{e.path}:{e.first + 1}" for e in es)
                self.warn(f"{KIND.id_word} {ident} occurs {len(es)} times ({where})")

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
        return f"secrets.yaml is never read as {KIND.plural}"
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
    """This domain's rows of the entity registry."""
    rows = ha_result({"type": "config/entity_registry/list"}) or []
    return [r for r in rows if r.get("platform") == KIND.domain]


def row_for(ident):
    """The entity registry row of the entry with this id, or None."""
    for r in registry():
        if str(r.get("unique_id")) == ident:
            return r
    return None


def ident_of(entity_id):
    """The id of the entry behind this entity_id in the registry, or None."""
    for r in registry():
        if r.get("entity_id") == entity_id:
            return str(r.get("unique_id"))
    return None


def entity_for(ident):
    row = row_for(ident)
    return row["entity_id"] if row else None


def state_of(entity_id):
    """The entity's live state, or None when there is no live entity.

    An entity whose config is gone but whose registry row remains shows up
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
    ha_result(KIND.reload_command(ident))


def reload_all(idents):
    """Reload so that every id is applied: one call per id where Home Assistant
    reloads by id, else one call for the lot."""
    for ident in idents if KIND.per_id_reload else idents[:1]:
        reload_id(ident)


def wait_for(ident, want_present):
    """Poll until the entry's entity is up (or gone): (entity_id, note).

    A registry-disabled entity has no state, so it counts as present as soon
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


def secrets_in(node):
    """Names given to `!secret` anywhere in the node, aliased parts included."""
    return {n.value for n in scalars(node) if n.tag == "!secret"}


def check_mode(data):
    if "mode" in data and data["mode"] not in MODES:
        raise RuntimeError(
            f"mode must be one of {', '.join(MODES)}, not {data['mode']!r}"
        )


def validate_entry(entry, cfg):
    """Check one entry locally and with Home Assistant; raise RuntimeError."""
    value = entry.fi.loader.construct_object(entry.node, deep=True)
    data = json.loads(
        json.dumps(value, default=lambda v: list(v) if isinstance(v, set) else str(v))
    )
    missing = sorted(secrets_in(entry.node) - secret_names(entry.fi.path, cfg))
    if missing:
        raise RuntimeError(
            "secret(s) not in secrets.yaml: "
            + ", ".join(missing)
            + " (names are listed by `ha-secrets keys`)"
        )
    payload = KIND.check(entry, data)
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


def whole_checks(disc, entry_path, new_fi, expect_ids, ignore=()):
    """Cross-source id check on the file as it would be; ids must match `expect_ids`.

    `ignore` names ids that are about to leave another file (a move)."""
    new_entries = new_fi.entries()
    got = [e.id for e in new_entries]
    if got != expect_ids:
        raise RuntimeError(
            "the edit would change other entries of the file "
            f"(ids {got} instead of {expect_ids}); nothing was written"
        )
    others = {
        e.id
        for e in disc.entries
        if e.path != entry_path and e.id and e.id not in ignore
    }
    seen = set()
    for ident in got:
        if ident is None:
            continue
        if ident in seen or ident in others:
            raise RuntimeError(
                f"{KIND.id_word} {ident} would occur twice; nothing was written"
            )
        seen.add(ident)
    return new_entries


def commit(changes, idents, want_present, fresh=()):
    """Write each (path, old_raw, new_text) in order, reload `idents`, confirm
    each entity; put every file back from memory on failure.

    `old_raw` None means the file is new. `fresh` are ids that had no registry
    row before this write: on failure the row Home Assistant made for each is
    dropped again. Returns {id: (entity_id, note)}."""
    done = []
    try:
        for path, old_raw, text in changes:
            atomic_write(path, text.encode("utf-8"))
            done.append((path, old_raw))
        reload_all(idents)
        return {ident: wait_for(ident, want_present) for ident in idents}
    except BaseException as e:
        if not done:
            raise
        why = str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}"
        message = restore(done, idents, why)
        for ident in fresh:
            message += drop_new_row(ident)
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        raise RuntimeError(message) from None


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


def restore(done, idents, error):
    """Put the files written so far back, newest first, and reload again."""
    parts = []
    for path, old_raw in reversed(done):
        if old_raw is None:
            try:
                os.remove(path)
            except OSError:
                pass
            parts.append(f"removed the new file {path}")
        else:
            atomic_write(path, old_raw)
            parts.append(f"restored {path}")
    if len(done) == 1:
        path, old_raw = done[0]
        what = (
            f"restored the original state: {parts[0]}"
            if old_raw is None
            else f"restored the original {path}"
        )
    else:
        what = "restored the original state: " + "; ".join(parts)
    note = ""
    try:
        reload_all(idents)
    except (RuntimeError, OSError) as e:
        note = f" (reloading it again failed: {e})"
    return f"{error}; {what}{note}"


# --- Entry text for create and move ---


class Item:
    """One entry of an input text: where it sits and what it will be called."""

    def __init__(self, node, key, first, col, lead, ident):
        self.node = node
        self.key = key  # the key node of a mapping entry
        self.first = first  # line of its first character
        self.col = col  # column of that character
        self.lead = lead  # its lines are the ones indented deeper than this
        self.ident = ident  # the id the input gives it, or None
        self.end = 0
        self.body = []
        self.value = None  # its value in the input (for a create)


def with_id(body, ident):
    """The body with its id written quoted (added as the first key when missing)."""
    text = "\n".join(body) + "\n"
    root, _ = scan_text(text)
    v = value_of(root, "id")
    quoted = json.dumps(ident, ensure_ascii=False)
    if v is None:
        return [f"id: {quoted}"] + body
    s, e = v.start_mark.index, v.end_mark.index  # s == e for an empty `id:`
    return (text[:s].rstrip(" ") + " " + quoted + text[e:]).split("\n")[:-1]


def structural(line):
    """What a line outside every entry becomes: [""] a blank, [comment], or []."""
    s = line.strip()
    if not s:
        return [""]
    if s.startswith("#"):
        return [s]
    if s == "-" or s.startswith(("---", "...")):
        return []
    if s.startswith("-") and s[1:].strip().startswith("#"):
        return [s[1:].strip()]
    raise RuntimeError(f"the input has a line outside every {KIND.noun}: {s!r}")


def build_pieces(text, taken):
    """Cut an input text into pieces: ("line", text) for each comment or blank
    line outside an entry, ("entry", Item) for each entry. Blank lines and
    comments keep their order; leading and trailing blank lines are dropped.

    With `taken`, the set of ids in use (for a create), each entry gets its final
    id, generated when the input has none, and ids must be unique; with None
    (a move) entries are kept as they are."""
    if text.startswith("﻿"):
        text = text[1:]
    try:
        root, loader = scan_text(text)
    except yaml.YAMLError as e:
        raise RuntimeError(
            f"the input does not parse: {' '.join(str(e).split())}"
        ) from None
    if loader.missing:
        names = ", ".join(f"&{n}" for n in dict.fromkeys(loader.missing))
        raise RuntimeError(f"the input uses {names} without defining it")
    lines = split_lines(text)
    items = KIND.input_items(root, lines)
    seen = set()
    for it in items:
        if taken is not None:
            if it.ident is None:
                it.ident = KIND.new_ident(taken | seen)
            KIND.check_ident(it.ident)
            word = KIND.id_word
            if it.ident in taken:
                raise RuntimeError(
                    f"{word} {it.ident} already exists; {word}s must be unique "
                    "across all files"
                )
            if it.ident in seen:
                raise RuntimeError(f"{word} {it.ident} occurs twice in the input")
        seen.add(it.ident)
        end = block_end(lines, content_end(it.node, it.first, lines), it.lead)
        it.end = trim_end(lines, it.first, end, it.node, text)
        for n in range(it.first, it.end + 1):
            raw = lines[n].rstrip("\r\n")
            cut = it.col if n == it.first else min(it.col, indent_of(raw))
            it.body.append(raw[cut:])
        if taken is not None:
            it.value = entry_value(it.node, loader)
            it.body = KIND.fix_ident(it)
    pieces, n, k = [], 0, 0
    while n < len(lines):
        if k < len(items) and n == items[k].first:
            pieces.append(("entry", items[k]))
            n, k = items[k].end + 1, k + 1
        else:
            pieces += [("line", s) for s in structural(lines[n])]
            n += 1
    while pieces and pieces[0] == ("line", ""):
        pieces.pop(0)
    while pieces and pieces[-1] == ("line", ""):
        pieces.pop()
    return pieces


def render(pieces, style, eol):
    pad = " " * style[0]
    out = []
    for kind, value in pieces:
        if kind == "entry":
            out += KIND.render_entry(value.body, style, eol)
        else:
            out.append(pad + value + eol if value else eol)
    return out


def last_scalar(node):
    """The scalar under `node` that ends last."""
    last = None
    for n in scalars(node):
        if last is None or n.end_mark.index > last.end_mark.index:
            last = n
    return last


def ends_in_keep(node, text):
    """Whether the last scalar under `node` is a block scalar with a `+` (keep)
    indicator. Its trailing blank lines are content, so a separating blank line
    would change the value, and cutting them off would too.
    """
    last = last_scalar(node)
    if last is None or last.style not in ("|", ">"):
        return False
    start = last.start_mark.index
    stop = text.find("\n", start)
    header = text[start : stop if stop >= 0 else len(text)].split("#")[0]
    return "+" in header


def trim_end(lines, first, end, node, text):
    """The last line to take along for an entry that runs to line `end`.

    Trailing blank lines are not the entry's, but they are when the entry ends
    in a block scalar: all of them after a `|+`, and any line of spaces after
    another, since a line with more spaces than the indentation is content."""
    if ends_in_keep(node, text):
        return end
    last = last_scalar(node)
    if last is not None and last.style in ("|", ">"):
        j = min(end, len(lines) - 1)
        while j > first and not lines[j].rstrip("\r\n"):
            j -= 1
        return j
    return last_nonblank(lines, first, end)


def spaced(fi):
    """Whether the file puts a blank line between entries; one written by the
    UI does not, and a file with fewer than two entries gets the default."""
    found = fi.entries()
    return len(found) < 2 or any(b.first > a.last + 1 for a, b in zip(found, found[1:]))


def append_text(fi, new_lines, eol):
    """The file's text with `new_lines` after its last entry, one blank line between."""
    if (
        isinstance(fi.root, (yaml.SequenceNode, yaml.MappingNode))
        and fi.root.flow_style
    ):
        s, e = fi.root.start_mark.index, fi.root.end_mark.index
        after = fi.text[e:]
        return (
            fi.bom
            + fi.text[:s]
            + "".join(new_lines)
            + ("" if not after.strip() else after)
        )
    lines = list(fi.lines)
    # a closing `...` ends the document, so entries go before it
    j = len(lines) - 1
    while j >= 0 and (is_blank(lines[j]) or lines[j].lstrip().startswith("#")):
        j -= 1
    tail = []
    if j >= 0 and re.match(r"\.\.\.(\s|$)", lines[j]):
        lines, tail = lines[:j], lines[j:]
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    if (
        lines
        and not is_blank(lines[-1])
        and not ends_in_keep(fi.root, fi.text)
        and spaced(fi)
    ):
        lines.append(eol)
    return fi.bom + "".join(lines + new_lines + tail)


# --- Locating things ---


def find_entry(disc, ident):
    found = disc.by_id(ident)
    hidden = disc.hidden.get(ident, [])
    if not found:
        broken = [w for w in disc.warnings if "does not parse" in w]
        if hidden:
            broken.append(
                f"a key {ident} at {', '.join(hidden)} is not a {KIND.noun} "
                "mapping this tool reads"
            )
        extra = ("; " + "; ".join(broken)) if broken else ""
        raise RuntimeError(
            f"no {KIND.noun} with {KIND.id_word} {ident} in any source "
            f"(see `{KIND.tool} files`){extra}"
        )
    if len(found) > 1 or hidden:
        where = ", ".join([f"{e.path}:{e.first + 1}" for e in found] + hidden)
        raise RuntimeError(
            f"{KIND.id_word} {ident} is ambiguous ({where}); make the ids unique first"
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
        if src["tag"] == KIND.single_tag:
            raise RuntimeError(
                f"{path} is under an `{KIND.single_tag}` directory, which is read-only in v1"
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
                f"{path} exists but Home Assistant does not read {KIND.plural} from it "
                f"(see `{KIND.tool} files`)"
            )
        return path
    dirs = [
        os.path.relpath(src["file"], disc.cfg) + "/"
        for src in disc.sources
        if src["kind"] == "directory" and src["tag"] == KIND.merge_tag
    ]
    if dirs:
        hint = (
            "Put it in a `*.yaml` file under "
            + " or ".join(f"`{d}`" for d in dirs)
            + ", which Home Assistant already reads."
        )
    else:
        hint = (
            f"To register a directory, add `{KIND.noun} split: {KIND.merge_tag} "
            f"{KIND.example_dir}` to configuration.yaml and create the directory "
            "(ask the user first, since that edits configuration.yaml)."
        )
    raise RuntimeError(f"{path} is outside every {KIND.noun} include. {hint}")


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
    """(rows of loaded entries that no discovered entry holds, note).

    A row counts when its platform is this domain, its unique_id is in no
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
            if str(r.get("unique_id")) in known:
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
    ident = KIND.resolve(args.ident)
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
                if args.ident.startswith(KIND.domain + ".")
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
    header = f"# {KIND.tool}: {e.path}:{e.first + 1}-{e.last + 1}{note}"
    print(header)
    print(text, end="" if text.endswith("\n") else "\n")


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def canon(v, path=()):
    """A comparable form of a constructed value (`nan` equals itself here)."""
    if isinstance(v, (dict, list, tuple, set)):
        if id(v) in path:
            return ("cycle",)
        path += (id(v),)
        if isinstance(v, dict):
            return ("dict", [(canon(k, path), canon(x, path)) for k, x in v.items()])
        if isinstance(v, set):
            return ("set", sorted(repr(canon(x, path)) for x in v))
        return ("list", [canon(x, path) for x in v])
    return (type(v).__name__, repr(v))


def entry_value(node, loader):
    """The entry's value, tags as placeholders and the id key left out."""
    try:
        value = loader.construct_object(node, deep=True)
    except (yaml.YAMLError, TypeError, ValueError) as err:
        return ("unreadable", str(err))
    if KIND.id_key and isinstance(value, dict):
        value = {k: x for k, x in value.items() if k != KIND.id_key}
    return canon(value)


def values_of(fi):
    """{(id, n): value} of a file's entries: n-th entry of that id, and the
    entries without an id counted by position."""
    out, seen = {}, {}
    for e in fi.entries():
        n = seen[e.id] = seen.get(e.id, -1) + 1
        out[(e.id, n)] = entry_value(e.node, fi.loader)
    return out


def newline_hint(text, what="file"):
    """What to say when a text without a final newline may be why a value changes."""
    if text and not text.endswith("\n"):
        return f"; the {what} needs a final newline first (add one with the Edit tool)"
    return ""


def check_values(before, after, skip=()):
    """RuntimeError when an entry of `before` (but those in `skip`) has another
    value in `after`: a rewrite that changes a value must not be written."""
    new = values_of(after)
    for key, old in values_of(before).items():
        if key[0] not in skip and new.get(key) != old:
            who = (
                f"{KIND.noun} {key[0]}"
                if key[0] is not None
                else f"{KIND.noun} number {key[1] + 1} of those without an id"
            )
            hint = newline_hint(before.text)
            raise RuntimeError(
                f"{before.path}: the value of {who} would change, so nothing "
                f"was written{hint}"
            )


def plan_add(disc, path, pieces):
    """What adding `pieces` to the file at `path` makes: (its raw bytes now, or
    None when it is new; the new text; the new text parsed; the file as it is)."""
    fi = disc.files.get(path)
    old_raw = fi.raw if fi else None
    if fi is None:
        fi = FileInfo(path, b"")
    eol = eol_of(fi.text)
    new_text = append_text(fi, render(pieces, KIND.style(fi), eol), eol)
    return old_raw, new_text, parse_whole(path, new_text), fi


def plan_cut(e):
    """What cutting entry `e` out of its file makes: (the new text, the new text
    parsed, the ids that remain)."""
    lines = e.fi.lines
    first = e.first
    before = [x for x in e.fi.entries() if x.first < e.first]
    if (
        before
        and all(is_blank(line) for line in lines[e.end + 1 :])
        and first - 2 == before[-1].last
        and is_blank(lines[first - 1])
        and not ends_in_keep(before[-1].node, e.fi.text)
    ):
        # the last entry takes the one blank line that create puts between
        # the previous entry and an appended one
        first -= 1
    new_text = e.fi.bom + "".join(lines[:first] + lines[e.end + 1 :])
    remaining = [x.id for x in e.fi.entries() if x.first != e.first]
    return new_text, parse_whole(e.path, new_text), remaining


def cmd_create(args):
    disc = discover()
    path = resolve_target(disc, args.to)
    taken = {e.id for e in disc.entries if e.id}
    text = read_text(args.file)
    pieces = build_pieces(text, taken)
    idents = [value.ident for kind, value in pieces if kind == "entry"]
    for ident in idents:
        if ident in disc.hidden:
            word = KIND.id_word
            raise RuntimeError(
                f"{word} {ident} already exists as a key this tool does not read "
                f"({', '.join(disc.hidden[ident])}); {word}s must be unique across "
                "all files"
            )
    old_raw, new_text, new_fi, fi = plan_add(disc, path, pieces)
    new_entries = whole_checks(
        disc, path, new_fi, [e.id for e in fi.entries()] + idents
    )
    check_values(fi, new_fi)
    values = values_of(new_fi)
    for kind, it in pieces:
        if kind == "entry" and values[(it.ident, 0)] != it.value:
            raise RuntimeError(
                f"the new {KIND.noun} {it.ident} would not keep its value as "
                f"written, so nothing was written{newline_hint(text, 'input')}"
            )
    mine = [e for e in new_entries if e.id in idents]
    for e in mine:
        try:
            validate_entry(e, disc.cfg)
        except RuntimeError as err:
            raise RuntimeError(
                f"{e.id}: {err}" if len(mine) > 1 else str(err)
            ) from None
    try:
        rows = {str(r.get("unique_id")) for r in registry()}
        fresh = [i for i in idents if i not in rows]
    except (RuntimeError, OSError, SystemExit):
        fresh = []  # unknown counts as "had one", so a rollback never removes it
    results = commit([(path, old_raw, new_text)], idents, True, fresh)
    created = []
    for e in mine:
        entity_id, note = results[e.id]
        created.append(
            {
                "id": e.id,
                "entity_id": entity_id,
                "first_line": e.first + 1,
                "last_line": e.last + 1,
                **({"note": note} if note else {}),
            }
        )
    if len(created) == 1:
        one = created[0]
        out = {"id": one.pop("id"), "entity_id": one.pop("entity_id"), "file": path}
        print_output({**out, **one, "hint": HINT}, args.format)
    else:
        print_output({"file": path, "created": created, "hint": HINT}, args.format)


def cmd_update(args):
    disc = discover()
    ident = KIND.resolve(args.ident)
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
    try:
        reload_all([e.id] + [x.id for x in deps])
    except RuntimeError as err:
        raise RuntimeError(f"{err}; the file is left as you edited it") from None
    for target in [e] + deps:
        try:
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
                    "orphaned_hint": f"these {KIND.plural} are loaded but no longer "
                    f"in any file; an {KIND.id_word} changed in place leaves the "
                    "old one behind",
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
    ident = KIND.resolve(args.ident)
    e = find_entry(disc, ident)
    if disc.targets[e.path]:
        raise RuntimeError(disc.targets[e.path])
    entity_id = entity_for(ident)
    new_text, new_fi, known = plan_cut(e)
    whole_checks(disc, e.path, new_fi, known)
    check_values(e.fi, new_fi, skip=(ident,))
    commit([(e.path, e.fi.raw, new_text)], [ident], False)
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


def cmd_move(args):
    disc = discover()
    ident = KIND.resolve(args.ident)
    e = find_entry(disc, ident)
    if disc.targets[e.path]:
        raise RuntimeError(disc.targets[e.path])
    path = resolve_target(disc, args.to)
    if path == e.path:
        raise RuntimeError(f"{ident} is already in {path}")
    used = {n: o for n, o in e.uses if o is not e}
    if used:
        parts = ", ".join(
            f'&{n} (defined in "{o.label()}")'
            if o
            else f"&{n} (defined outside any entry)"
            for n, o in used.items()
        )
        raise RuntimeError(
            f"{ident} uses anchors from other entries: {parts}; moving it would "
            "break them, so nothing was moved"
        )
    users = [x.label() for x in dependents(disc, e)]
    if users:
        raise RuntimeError(
            f"{', '.join(users)} use anchors defined in {ident}; moving it would "
            "break them, so nothing was moved"
        )
    # a `|+` scalar takes its trailing blank lines along
    last = trim_end(e.fi.lines, e.first, e.end, e.node, e.fi.text)
    pieces = build_pieces("".join(e.fi.lines[e.first : last + 1]), None)
    old_raw, new_target, new_target_fi, target_fi = plan_add(disc, path, pieces)
    known = [x.id for x in target_fi.entries()]
    new_source, new_source_fi, source_known = plan_cut(e)
    moved = next(
        x
        for x in whole_checks(disc, path, new_target_fi, known + [ident], {ident})
        if x.id == ident
    )
    whole_checks(disc, e.path, new_source_fi, source_known)
    check_values(target_fi, new_target_fi, skip=(ident,))
    check_values(e.fi, new_source_fi, skip=(ident,))
    if values_of(new_target_fi)[(ident, 0)] != values_of(e.fi)[(ident, 0)]:
        raise RuntimeError(
            f"{ident} would not keep its value when moved, so nothing was "
            f"written{newline_hint(e.fi.text)}"
        )
    validate_entry(moved, disc.cfg)
    # the target goes first, so a crash between the writes leaves a duplicate, never a loss
    results = commit(
        [(path, old_raw, new_target), (e.path, e.fi.raw, new_source)], [ident], True
    )
    entity_id, note = results[ident]
    notes = [note] if note else []
    if not new_source_fi.entries():
        notes.append(
            f"{e.path} has no entries left; it stays in place, and Home Assistant "
            "reads it as empty"
        )
    print_output(
        {
            "id": ident,
            "entity_id": entity_id,
            "file": path,
            "first_line": moved.first + 1,
            "last_line": moved.last + 1,
            "moved_from": e.path,
            **({"note": "; ".join(notes)} if notes else {}),
            "hint": HINT,
        },
        args.format,
    )


def run(kind):
    """The command line of a tool: `kind` says which domain it works on."""
    global KIND
    KIND = kind
    parser = argparse.ArgumentParser(
        prog=kind.tool,
        description=f"Read, create, move, apply and delete {kind.plural} in their YAML files.",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    p = sub.add_parser(
        "files", parents=[FORMAT_PARENT], help=f"List every {kind.noun} source"
    )
    p.set_defaults(func=cmd_files)

    p = sub.add_parser("get", parents=[FORMAT_PARENT], help="Print one entry's lines")
    p.add_argument("ident", metavar=f"{kind.id_word}|entity_id")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser(
        "create", parents=[FORMAT_PARENT], help=f"Add one or more {kind.plural}"
    )
    p.add_argument("file", help=f"YAML file holding the {kind.plural} to add")
    p.add_argument("--to", required=True, help="File or new *.yaml path to add them to")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser(
        "update", parents=[FORMAT_PARENT], help="Apply an entry edited in place"
    )
    p.add_argument("ident", metavar=f"{kind.id_word}|entity_id")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser(
        "delete", parents=[FORMAT_PARENT], help="Remove an entry and its registry entry"
    )
    p.add_argument("ident", metavar=f"{kind.id_word}|entity_id")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser(
        "move",
        parents=[FORMAT_PARENT],
        help="Move an entry to another file, keeping its id",
    )
    p.add_argument("ident", metavar=f"{kind.id_word}|entity_id")
    p.add_argument("--to", required=True, help="File or new *.yaml path to move it to")
    p.set_defaults(func=cmd_move)

    run_cli(parser, extra_errors=(KeyError, TypeError, AttributeError))
