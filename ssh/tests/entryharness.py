"""Shared harness for the tests of ha-automation and ha-script (stdlib only).

FakeHA stands in for ha_lib's connection layer. It reads the config tree the
way a reload would: after a reload, an entry that is in some file has an
entity, one that is gone has none. A test file subclasses it for its domain
(ids(), entity_id(), invalid_key and reload()), and subclasses Base for the
tool's name, its file tree and its default input.
"""

import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from toolharness import load_tool, run_tool


class NoSuchState(RuntimeError):
    status = 404


class FakeHA:
    """A reload-aware stand-in for ha_lib's connection layer."""

    domain = ""  # the registry platform and entity_id prefix
    live = "on"  # the state of a loaded entity
    invalid_key = ""  # where validate_config reports an error

    def __init__(self, root):
        self.root = root
        self.registry = []
        self.states = {}
        self.calls = []
        self.unavailable = set()  # ids whose entity loads unavailable
        self.sticky = set()  # ids that survive a reload without config
        self.invalid = None  # a validate_config error to report
        self.restored = set()  # entity_ids shown as restored placeholders
        self.extra = set()  # ids defined where ids() does not look
        self.sync()

    def ids(self):
        """The ids that are in the config tree now."""
        raise NotImplementedError

    def entity_id(self, ident):
        return f"{self.domain}." + re.sub(r"\W", "_", ident)

    def reload(self, command):
        """Handle a `<domain>.reload` call."""
        raise NotImplementedError

    def load(self, ident):
        if not any(r["unique_id"] == ident for r in self.registry):
            self.registry.append(
                {
                    "entity_id": self.entity_id(ident),
                    "platform": self.domain,
                    "unique_id": ident,
                }
            )
        self.restored.discard(self.entity_id(ident))
        self.states[self.entity_id(ident)] = (
            "unavailable" if ident in self.unavailable else self.live
        )

    def vanish(self, ident):
        """Like HA: the entity goes, but while its registry row stays it shows
        as an unavailable placeholder with restored: true."""
        if ident in self.sticky:
            return
        eid = self.entity_id(ident)
        if any(r["unique_id"] == ident for r in self.registry):
            self.states[eid] = "unavailable"
            self.restored.add(eid)
        else:
            self.states.pop(eid, None)

    def sync(self):
        for ident in self.ids():
            self.load(ident)

    def result(self, command):
        self.calls.append(command)
        kind = command["type"]
        if kind == "config/entity_registry/list":
            return list(self.registry)
        if kind == "validate_config":
            if self.invalid:
                return {self.invalid_key: {"valid": False, "error": self.invalid}}
            return {k: {"valid": True} for k in command if k != "type"}
        if kind == "call_service":
            assert command["domain"] == self.domain and command["service"] == "reload"
            self.reload(command)
            return None
        if kind == "config/entity_registry/remove":
            self.registry = [
                r for r in self.registry if r["entity_id"] != command["entity_id"]
            ]
            if command["entity_id"] in self.restored:
                self.restored.discard(command["entity_id"])
                self.states.pop(command["entity_id"], None)
            return None
        raise AssertionError(f"unexpected command {command}")

    def http(self, method, path, body=None, timeout=60.0):
        self.calls.append({"http": method, "path": path})
        entity_id = path.rsplit("/", 1)[-1]
        if entity_id not in self.states:
            raise NoSuchState(f"{method} {path} failed: HTTP 404")
        attributes = {"restored": True} if entity_id in self.restored else {}
        return {
            "entity_id": entity_id,
            "state": self.states[entity_id],
            "attributes": attributes,
        }

    def reloads(self):
        """The service data of every reload call (None when it had none)."""
        return [
            c.get("service_data")
            for c in self.calls
            if c.get("type") == "call_service" and c["service"] == "reload"
        ]

    def removals(self):
        return [
            c for c in self.calls if c.get("type") == "config/entity_registry/remove"
        ]

    def validated(self):
        return [c for c in self.calls if c.get("type") == "validate_config"]


class Base(unittest.TestCase):
    tool_name = ""  # the command, also the prog the tool is run as
    fake_class = FakeHA
    files = {}  # the config tree every test starts from
    default_input = ""  # what new_input() writes when given no text

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name
        for rel, text in self.files.items():
            self.put(rel, text)
        self.fake = self.fake_class(self.root)
        self.tool = load_tool(
            self.tool_name, ha_result=self.fake.result, ha_http=self.fake.http
        )
        self.tool.ents.CONFIG_DIR = self.root
        self.tool.ents.POLL_SECONDS = 0
        self.tool.ents.POLL_INTERVAL = 0

    def tearDown(self):
        self.dir.cleanup()

    def path(self, rel):
        return os.path.join(self.root, rel)

    def put(self, rel, text):
        path = self.path(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(text.encode() if isinstance(text, str) else text)

    def read(self, rel):
        with open(self.path(rel), "rb") as f:
            return f.read().decode()

    def snapshot(self):
        out = {}
        for base, _, names in os.walk(self.root):
            for name in names:
                p = os.path.join(base, name)
                with open(p, "rb") as f:
                    out[os.path.relpath(p, self.root)] = f.read()
        return out

    def changed(self, before):
        after = self.snapshot()
        return {k for k in after if after[k] != before.get(k)} | (
            set(before) - set(after)
        )

    def run_cmd(self, *argv):
        return run_tool(self.tool, self.tool_name, *argv)

    def ok(self, *argv):
        code, out, err = self.run_cmd(*argv)
        self.assertEqual(code, 0, err)
        return out

    def fails(self, *argv):
        code, _, err = self.run_cmd(*argv)
        self.assertNotEqual(code, 0, "expected a failure")
        return err

    def text(self, *argv):
        """Stdout of a run of the tool, as printed (text format)."""
        out = io.StringIO()
        old = sys.argv
        sys.argv = [self.tool_name, *argv]
        try:
            with redirect_stdout(out):
                self.tool.main()
        finally:
            sys.argv = old
        return out.getvalue()

    def new_input(self, text=None):
        """An input file outside the config tree."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "input.yaml")
        with open(path, "w") as f:
            f.write(self.default_input if text is None else text)
        return path


class SharedTests:
    """Tests that read the same for both tools; mixed into each file's Shared."""

    def test_packages_get_one_warning(self):
        self.put(
            "configuration.yaml",
            "homeassistant:\n  packages: !include_dir_named packages\n"
            + self.files["configuration.yaml"].split("\n", 2)[2],
        )
        out = self.ok("files")
        self.assertEqual(sum("packages" in w for w in out["warnings"]), 1)

    def test_get_never_prints_a_secret_value(self):
        for argv in (("get", "lab_first"), ("files",)):
            code, out, err = self.run_cmd(*argv)
            self.assertNotIn("SUPERSECRETVALUE", json.dumps(out) + err)

    def test_get_names_anchors_used_from_other_entries(self):
        header = self.text("get", "lab_second").split("\n", 1)[0]
        self.assertIn("&notify", header)
        self.assertIn("lab_first", header)

    # The live test on Home Assistant (2026-12-04) found that taking the last
    # entry out of a file left the blank line in front of it behind.
    def round_trip_files(self):
        """(ui file, lab file, split file) of this tool's tree."""
        return [
            k
            for k in self.files
            if k.endswith(".yaml") and k not in ("configuration.yaml", "secrets.yaml")
        ]

    def test_moving_the_last_entry_out_and_back_changes_no_byte(self):
        """Both kinds of file: the UI file puts no blank line between entries,
        the lab file does. A file left with one entry no longer shows which,
        so each round trip leaves two behind."""
        files = self.round_trip_files()
        split = next(f for f in files if "/" in f)
        ui = next(f for f in files if "/" not in f and "lab" not in f)
        third = self.ok("create", self.new_input(), "--to", ui)["id"]
        self.assertNotIn("\n\n", self.read(ui))  # created in the UI file's style
        for ident in (third, "lab_third"):
            with self.subTest(ident):
                before = self.snapshot()
                home = self.ok("get", ident, "--format", "json")["file"]
                self.ok("move", ident, "--to", split)
                self.ok("move", ident, "--to", os.path.relpath(home, self.root))
                self.assertEqual(self.snapshot(), before)

    def test_the_emptied_end_of_a_file_has_no_stray_blank_line(self):
        split = next(f for f in self.round_trip_files() if "/" in f)
        self.ok("move", "ui_slug", "--to", split)
        ui = next(f for f in self.round_trip_files() if "/" not in f and "lab" not in f)
        self.assertFalse(self.read(ui).endswith("\n\n"), self.read(ui))

    def test_create_then_delete_changes_no_byte(self):
        for target in self.round_trip_files():
            with self.subTest(target):
                before = self.snapshot()
                out = self.ok("create", self.new_input(), "--to", target)
                self.ok("delete", out["id"])
                self.assertEqual(self.snapshot(), before)
