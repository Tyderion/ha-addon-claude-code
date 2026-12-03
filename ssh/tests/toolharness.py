"""Shared harness for the Python tool tests (stdlib only).

load_ha_lib() imports the real ha_lib, for testing the library itself.
load_tool() imports a tool from rootfs/usr/local/bin with a fake `ha_lib`
namespace: the test's fakes for the connection layer (ha_result, ha_http, ...)
plus the real, connection-free helpers (print_output, run_cli, ...). Every call
executes the tool afresh, so module-level caches never leak between tests.
run_tool() runs its main() the way the shell would and captures the outcome.

The tools built on the shared engine (ha_entries) get a fresh copy of it per
call too. What load_tool returns for them reads and writes the engine's own
globals, so a test sets `tool.CONFIG_DIR`, `tool.POLL_SECONDS`,
`tool.POLL_INTERVAL` or patches `tool.reload_id`, `tool.state_of`,
`tool.ha_http` and `tool.ha_result` as if they were the tool's.
"""

import importlib.util
import io
import json
import os
import sys
import types
from contextlib import redirect_stdout

BIN = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "rootfs", "usr", "local", "bin"
)

# What the tools import from ha_lib that needs no connection
SHARED = (
    "FORMAT_PARENT",
    "HA_HOST",
    "HA_PORT",
    "json_or_str",
    "parse_pairs",
    "print_output",
    "run_cli",
    "top_level_key",
)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_ha_lib():
    """Load a fresh copy of the real rootfs/usr/local/bin/ha_lib.py."""
    if "yaml" not in sys.modules:
        try:
            import yaml  # noqa: F401
        except ImportError:
            # Every call in the tests uses --format json
            sys.modules["yaml"] = types.ModuleType("yaml")
    return _load("real_ha_lib", os.path.join(BIN, "ha_lib.py"))


# Tools whose logic lives in ha_entries
ENTITY_TOOLS = ("ha-automation", "ha-script")


class EngineTool:
    """A tool module together with the ha_entries copy it runs on."""

    def __init__(self, tool, engine):
        object.__setattr__(self, "_tool", tool)
        object.__setattr__(self, "_engine", engine)

    def __getattr__(self, name):
        if hasattr(self._tool, name):
            return getattr(self._tool, name)
        return getattr(self._engine, name)

    def __setattr__(self, name, value):
        owner = self._tool if hasattr(self._tool, name) else self._engine
        setattr(owner, name, value)


def load_tool(name, **fakes):
    """Load rootfs/usr/local/bin/<name>.py with `fakes` as its ha_lib."""
    real = load_ha_lib()
    sys.modules["ha_lib"] = types.SimpleNamespace(
        **{n: getattr(real, n) for n in SHARED}, **fakes
    )
    if name not in ENTITY_TOOLS:
        return _load(name.replace("-", "_"), os.path.join(BIN, f"{name}.py"))
    engine = _load("ha_entries", os.path.join(BIN, "ha_entries.py"))
    sys.modules["ha_entries"] = engine
    return EngineTool(
        _load(name.replace("-", "_"), os.path.join(BIN, f"{name}.py")), engine
    )


def run_tool(tool, prog, *argv):
    """Run tool.main() with argv plus --format json.

    Returns (exit_code, parsed_json_or_None, stderr).
    """
    out, err = io.StringIO(), io.StringIO()
    old_argv, old_err = sys.argv, sys.stderr
    sys.argv, sys.stderr = [prog, *argv, "--format", "json"], err
    code = 0
    try:
        with redirect_stdout(out):
            tool.main()
    except SystemExit as e:
        code = e.code or 0
    finally:
        sys.argv, sys.stderr = old_argv, old_err
    text = out.getvalue()
    return code, (json.loads(text) if text.strip() else None), err.getvalue()
