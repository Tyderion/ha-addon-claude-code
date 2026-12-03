#!/usr/bin/env python3
"""Table test for hooks/guard-entry-files.py.

Each case is a tool call made in a small config tree whose configuration.yaml
names the usual sources plus a labelled include. Most run in process; the
contract (exit codes, stderr, fail-open) runs the hook as Claude Code does.

Run: python3 ssh/tests/test_guard_entry_files.py
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HOOK = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    *("..", "rootfs", "etc", "claude", "hooks", "guard-entry-files.py"),
)

CONFIGURATION = """\
automation: !include automations.yaml
automation split: !include_dir_merge_list automations/
automation lab: !include lab/extra.yaml
script: !include scripts.yaml
script split: !include_dir_merge_named bits/
script each: !include_dir_named singles/
script gone: !include missing.yaml
scene: !include scenes.yaml
"""

BLOCKED = [
    "cat >> automations.yaml <<'EOF'\n- id: x\nEOF",
    "cat > automations/wol_relay.yaml <<'EOF'\n- id: x\nEOF",
    "cat <<'EOF' > automations/new.yaml\n- id: x\nEOF",
    "echo hi > scripts.yaml",
    "echo hi >| scripts.yaml",
    "echo hi &> scripts.yaml",
    "echo hi >& scripts.yaml",
    "printf x >>scripts.yaml",
    "echo x > 'automations.yaml'",
    'echo x > "ROOT/automations.yaml"',
    "cd ROOT && echo x > ./automations/a.yaml",
    "cd ROOT/automations; echo x > a.yaml",
    "cd automations && echo x > a.yaml",
    "echo x | tee -a scripts.yaml",
    "echo x | sudo tee scripts.yaml > /dev/null",
    "sed -i 's/a/b/' automations.yaml",
    "sed -E -i.bak 's/a/b/' /tmp/x automations/tv.yaml",
    "sed --in-place 's/a/b/' automations/*.yaml",
    "sed -i 's/a/b/' ROOT/*.yaml",
    "perl -pi -e 's/a/b/' scripts.yaml",
    "yq -i '.x = 1' scripts.yaml",
    "gawk -i inplace '{print}' scripts.yaml",
    "cp /tmp/new.yaml automations/new.yaml",
    "cp /tmp/new.yaml automations/",
    "cp -t automations /tmp/new.yaml",
    "mv /tmp/scripts.yaml scripts.yaml",
    "install -m 644 /tmp/a.yaml automations/a.yaml",
    "dd if=/tmp/x of=scripts.yaml",
    "truncate -s 0 scripts.yaml",
    "F=automations.yaml; echo x >> $F",
    'F=ROOT/automations; echo x >> "${F}/a.yaml"',
    "for f in automations/a.yaml scripts.yaml; do sed -i s/a/b/ $f; done",
    "if true; then echo x > scripts.yaml; fi",
    "{ echo a; echo b; } > scripts.yaml",
    "bash -c 'echo x > scripts.yaml'",
    "bash <<'EOF'\necho x > scripts.yaml\nEOF",
    "timeout 5 sed -i s/a/b/ scripts.yaml",
    "nice -n 5 sed -i s/a/b/ scripts.yaml",
    "export F=scripts.yaml; echo x > $F",
    "echo x | cat > >(tee scripts.yaml)",
    "diff /tmp/a <(echo x > scripts.yaml)",
    "echo $(echo x > scripts.yaml)",
    "ls\necho x > scripts.yaml",
    "echo x > lab/extra.yaml",
    "echo x > bits/new.yaml",
    "echo x > $(date +%s).log; echo x > automations/$(date +%s).yaml",
    "python3 - <<'EOF'\np='automations.yaml'\ns=open(p).read()\nopen(p,'w').write(s)\nEOF",
    "python3 -I - <<'EOF'\nimport json\np='x.yaml'; p='scripts.yaml'\nopen(p, mode='a').write('x')\nEOF",
    "python3 -c \"open('scripts.yaml','w').write('x')\"",
    "python3 <<'EOF'\nfrom pathlib import Path\nPath('ROOT') .joinpath('x')\n(Path('ROOT') / 'automations' / 'a.yaml').write_text('x')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\np = Path('scripts.yaml')\np.write_text(p.read_text())\nEOF",
    "python3 - <<'EOF'\nfor f in ['a.txt', 'scripts.yaml']:\n    with open(f, 'r+') as h:\n        h.write('x')\nEOF",
    "python3 - <<'EOF'\nimport glob\nfor f in glob.glob('automations/*.yaml'):\n    open(f, 'w').write('x')\nEOF",
    "python3 - <<'EOF'\nimport os\nos.replace('/tmp/x', 'scripts.yaml')\nEOF",
    "python3 - <<'EOF'\nimport shutil\nshutil.copy('/tmp/x', 'scripts.yaml')\nEOF",
    "python3 - <<'EOF'\ndef put(p):\n    open(p, 'w').write('x')\nput('scripts.yaml')\nEOF",
    "python3 - scripts.yaml <<'EOF'\nimport sys\nopen(sys.argv[1], 'w').write('x')\nEOF",
    "python3 - <<'EOF'\nimport os\nos.chdir('ROOT')\nopen('scripts.yaml', 'w')\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['sed', '-i', 's/a/b/', 'scripts.yaml'])\nEOF",
    "python3 - <<'EOF'\nimport os\nos.system('echo x > scripts.yaml')\nEOF",
    "cat > /tmp/fix.py <<'EOF'\nopen('scripts.yaml', 'w').write('x')\nEOF\npython3 /tmp/fix.py",
    "python3 TMP/fix.py",
    # names that come from find, a pipeline or a read loop
    "find automations -name '*.yaml' -exec sed -i 's/a/b/' {} +",
    "find . -name '*.yaml' -exec sed -i s/a/b/ {} \\;",
    "find automations -name '*.yaml' | xargs sed -i s/a/b/",
    "grep -rl foo automations | xargs sed -i 's/a/b/'",
    "grep -rl foo . | xargs sed -i 's/a/b/'",
    "ls automations/*.yaml | xargs -I{} sed -i s/a/b/ {}",
    'grep -l x automations/*.yaml | while read f; do sed -i s/a/b/ "$f"; done',
    "grep -l x automations/*.yaml | sort | xargs perl -pi -e s/a/b/",
    # copies into a directory
    "cp /tmp/automations.yaml ROOT/",
    "cp -f /tmp/automations.yaml .",
    "mv /tmp/scripts.yaml ROOT",
    "cp -t ROOT /tmp/scripts.yaml",
    "cp -r /tmp/new/. automations/",
    "rsync -a /tmp/new/ automations/",
    "cp automations/a.yaml automations/a.copy.yaml",
    "cp /tmp/a.yaml bits",
    # directories
    "(cd /tmp && ls); echo x > scripts.yaml",
    "cd /tmp | true; echo x > scripts.yaml",
    "(cd automations && echo x > a.yaml)",
    "cd $(mktemp -d); echo x > y; cp /tmp/z ROOT/automations.yaml",
    "echo x > singles/old.yaml",
    "python3 - <<'EOF'\nimport time\nopen(f'automations/{time.time()}.yaml', 'w')\nEOF",
    "python3 - <<'EOF'\nimport os\nn='automations.yaml'\nopen(os.path.join('ROOT', os.path.basename(n)), 'w')\nEOF",
    "python3 - <<'EOF'\nimport glob\nfor p in glob.glob('*.yaml'):\n    open(p,'w')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\nfor p in Path('ROOT').glob('*.yaml'):\n    p.write_text('x')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\nfor p in sorted(Path('automations').glob('*.yaml')):\n    p.write_text('x')\nEOF",
    "python3 - <<'EOF'\nimport gzip\ngzip.open('automations.yaml','wt').write('x')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\np=Path('ROOT').joinpath('automations.yaml').resolve()\np.write_text('x')\nEOF",
    "echo x > automations/x$(date +%s)",
    "grep -rl --include='*.yaml' old . | xargs sed -i s/a/b/",
    "cp -r /tmp/stage/automations ROOT/",
    "mv /tmp/automations ROOT",
    "rsync -a /tmp/automations .",
    "python3 - <<'EOF'\nfrom pathlib import Path\nPath('/tmp/x').replace('automations.yaml')\nEOF",
    "python3 - <<'EOF'\nimport shutil\nshutil.copy('/tmp/automations.yaml','ROOT/')\nEOF",
    "echo x >> $PWD/automations.yaml",
    "echo x | tee automations.yaml{,.bak}",
    "patch automations.yaml /tmp/p",
]

ALLOWED = [
    "cat automations.yaml",
    "cat automations.yaml > /tmp/copy.yaml",
    "cp automations.yaml /tmp/automations.yaml",
    "cp scripts.yaml scripts.yaml.bak",
    "sed -n 1,20p automations.yaml",
    "sed 's/-i/x/' automations.yaml",
    "grep -rn foo automations/ scripts.yaml 2>/dev/null",
    "grep -n '> x' automations.yaml | head -20 2>&1",
    "awk 'NR>=680 && NR<=780' scripts.yaml",
    "awk '/a/{f=1} f{print; n++} n>70{exit}' automations.yaml",
    "diff automations.yaml /tmp/automations.yaml",
    "ha-automation get x > /tmp/x.yaml",
    "ha-automation create /tmp/x.yaml --to automations/x.yaml",
    "ha-script move foo --to scripts/foo.yaml && echo ok > /tmp/log",
    "python3 /usr/local/bin/ha-automation.py create /tmp/x --to automations/x.yaml",
    "git checkout -- automations.yaml",
    "git diff automations.yaml > /tmp/d.patch",
    "rm automations/empty.yaml",
    "cat >> input_boolean.yaml <<'EOF'\n# see automations/x.yaml > scripts.yaml\nEOF",
    "cat > /tmp/new.yaml <<'EOF'\n- id: x\n  alias: echo > scripts.yaml\nEOF",
    "cat >> notes.md <<'EOF'\nsed -i s/a/b/ automations.yaml\nEOF",
    "echo 'x > scripts.yaml'",
    'echo "x > scripts.yaml"',
    "echo x # > scripts.yaml",
    "echo x > scenes.yaml",
    "echo x > www/automations.yaml.html",
    "echo x > /share/automations.yaml",
    "echo x > /tmp/automations/a.yaml",
    "echo x > automations/README.md",
    "cp a.sh scripts/",
    "sed -i 's|^automation x.*|&\\nautomation y: !include automations_y.yaml|' configuration.yaml",
    "python3 - <<'EOF'\nprint(open('automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\ns=open('automations.yaml').read()\nopen('/tmp/out.yaml','w').write(s)\nEOF",
    "python3 - <<'EOF'\np='CLAUDE.md'\ns=open(p).read()\nopen(p,'w').write(s.replace('automations.yaml', 'x'))\nEOF",
    "python3 - <<'EOF'\np='CLAUDE.md'\nopen(p,'w').write('''see\nscripts.yaml\n''')\nEOF",
    "python3 - <<'EOF'\nthis is (not python 'automations.yaml'\nEOF",
    "python3 -m json.tool scripts.yaml",
    "python3 TMP/missing.py",
    "S=/tmp/x; python3 - <<EOF\nopen('$S/out','w').write(open('scripts.yaml').read())\nEOF",
    "echo $((1 > 0)) scripts.yaml",
    'T=$(mktemp); ha-script get foo > "$T"',
    'cat x | tee "$(mktemp)"',
    'cat scripts.yaml > "$(date +%F).yaml"',
    'D=$(mktemp -d); cp automations.yaml "$D/"',
    "cp automations/a.yaml automations/a.yaml.bak",
    "mv automations/a.yaml automations/a.yaml.off",
    "for f in automations/*.yaml; do cp $f $f.bak; done",
    "find automations -name '*.yaml' -exec cp {} /tmp/ \\;",
    "find . -name '*.md' -exec sed -i s/a/b/ {} +",
    "find . -name 'input_*.yaml' | xargs sed -i s/a/b/",
    "grep -l automations.yaml *.md | xargs sed -i s/a/b/",
    "ls automations/*.yaml | xargs sed -n 1p",
    "ls automations/*.yaml; echo a.md | xargs sed -i s/a/b/",
    "cd /tmp; (cd ROOT; ls); echo x > scripts.yaml",
    "cd /tmp && cp ROOT/automations.yaml . && sed -i s/a/b/ automations.yaml",
    "perl -Mstrict -ne 'print' automations.yaml",
    "perl -Ilib -ne 1 scripts.yaml",
    # nothing the tools could create
    "echo x > singles/new.yaml",
    "echo x > missing.yaml",
    "echo x > scripts/not_included.yaml",
    "python3 - <<'EOF'\nimport os\nout='/tmp/b/'+os.path.basename('x')\nopen(out,'w').write(open('automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\nimport tempfile\nfd,p=tempfile.mkstemp()\nopen(p,'w').write(open('automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\nimport time\nopen(f'/tmp/r-{time.time()}.txt','w').write(open('automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\nimport sys\nopen('ROOT/' + sys.argv[1], 'w')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\nfor p in Path('ROOT/packages').glob('*.yaml'):\n    p.write_text('x')\nEOF",
    "python3 - <<'EOF'\nimport glob,os\nfor p in glob.glob(os.path.join('dashboards','*.yaml')):\n    open(p,'w')\nEOF",
    "python3 - <<'EOF'\nimport tarfile\nt=tarfile.open('/backup/x.tar'); print(t.extractfile('data/automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\nimport zipfile\nwith zipfile.ZipFile('/b.zip') as z: print(z.open('automations.yaml').read())\nEOF",
    "python3 - <<'EOF'\ns=open('automations.yaml').read()\nn=1\nopen('/tmp/%s.yaml' % n,'w').write(s)\nEOF",
    "python3 - <<'EOF'\ns=open('automations.yaml').read()\nopen('/tmp/{}.yaml'.format(1),'w').write(s)\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\np=Path('automations.yaml')\nPath('/tmp/out').joinpath('x').write_text(p.read_text())\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\np=Path('automations.yaml')\np.with_suffix('.bak').write_text(p.read_text())\nEOF",
    "cp automations/a.yaml automations/a.yaml.bak-$(date +%s)",
    'for f in automations/*.yaml; do cp "$f" "$f.$(date +%s)"; done',
    "grep -rl old . --include='*.md' | xargs sed -i s/a/b/",
    "find . -path './www/*' -type f | xargs sed -i s/a/b/",
    "pushd /tmp/w >/dev/null && cat > scripts.yaml <<'EOF'\nx\nEOF",
    "patch --dry-run automations.yaml < /tmp/p",
    "patch -o /tmp/o automations.yaml /tmp/p",
    "rsync -an /tmp/stage/ ROOT/",
    "rsync -avn --delete /tmp/stage/ ROOT/automations/",
    'echo x > "$PWD/notes.md"',
    "cp automations.yaml{,.bak}",
    "mv automations automations.old",
    "datetime='x'; echo $datetime > /tmp/automations.yaml",
    "python3 - <<'EOF'\nprint('automations.yaml'.replace('a', 'b'))\nopen('/tmp/x', 'w')\nEOF",
    "",
    "'unbalanced > scripts.yaml",
]


def load_hook():
    spec = importlib.util.spec_from_file_location("guard_entry_files", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(os.path.join(tmp.name, "config"))
        self.tmp = os.path.realpath(tmp.name)
        self.put("config/configuration.yaml", CONFIGURATION)
        self.put("config/automations.yaml", "[]\n")
        self.put("config/scripts.yaml", "{}\n")
        self.put("config/lab/extra.yaml", "[]\n")
        self.put("config/singles/old.yaml", "sequence: []\n")
        self.put("fix.py", "open('automations.yaml', 'a').write('x')\n")
        self.hook = load_hook()

    def put(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def blocked(self, payload):
        """The Blocked the hook raises for a payload, or None."""
        try:
            self.hook.check_payload(payload, self.hook.Guarded(self.root))
        except self.hook.Blocked as b:
            return b
        return None

    def bash(self, command, cwd=None):
        command = command.replace("ROOT", self.root).replace("TMP", self.tmp)
        return self.blocked(
            {
                "tool_name": "Bash",
                "cwd": self.root if cwd is None else cwd,
                "tool_input": {"command": command},
            }
        )

    def file_tool(self, tool, path):
        return self.blocked(
            {
                "tool_name": tool,
                "cwd": self.root,
                "tool_input": {"file_path": os.path.join(self.root, path)},
            }
        )


class Table(Base):
    def test_blocked_commands(self):
        for command in BLOCKED:
            with self.subTest(command):
                self.assertIsNotNone(self.bash(command))

    def test_allowed_commands(self):
        for command in ALLOWED:
            with self.subTest(command):
                self.assertIsNone(self.bash(command))

    def test_the_domain_follows_the_include_not_the_name(self):
        self.assertEqual(self.bash("echo x > lab/extra.yaml").domain, "automation")
        self.assertEqual(self.bash("echo x > bits/new.yaml").domain, "script")
        self.assertEqual(self.bash("echo x > scripts.yaml").domain, "script")

    def test_relative_path_outside_the_config(self):
        self.assertIsNone(self.bash("echo x > scripts.yaml", cwd="/tmp"))

    def test_no_configuration_still_guards_the_usual_names(self):
        os.remove(os.path.join(self.root, "configuration.yaml"))
        self.assertIsNotNone(self.bash("echo x > automations.yaml"))
        self.assertIsNotNone(self.bash("echo x > scripts/a.yaml"))
        self.assertIsNone(self.bash("echo x > lab/extra.yaml"))

    def test_config_is_the_same_directory(self):
        guarded = self.hook.Guarded("/homeassistant")
        for path in ("/config/automations/a.yaml", "/homeassistant/scripts/a.yaml"):
            self.assertIsNotNone(guarded.domain_of(path, "/"))

    def test_a_symlink_to_a_guarded_file(self):
        os.symlink(os.path.join(self.root, "automations.yaml"), f"{self.tmp}/link")
        self.assertIsNotNone(self.bash("echo x > TMP/link"))

    def test_configuration_is_read_only_when_a_path_needs_it(self):
        self.hook.included = lambda cfg: self.fail("configuration.yaml was read")
        self.assertIsNone(self.bash("echo x > /tmp/a; cat automations.yaml"))


class FileTools(Base):
    def test_write_is_blocked_on_old_and_new_files(self):
        for path in ("automations.yaml", "automations/new.yaml", "scripts.yaml"):
            self.assertIsNotNone(self.file_tool("Write", path), path)

    def test_edit_of_an_existing_file_passes(self):
        self.assertIsNone(self.file_tool("Edit", "automations.yaml"))
        self.assertIsNone(self.file_tool("MultiEdit", "automations.yaml"))

    def test_edit_that_would_create_a_file_is_blocked(self):
        self.assertIsNotNone(self.file_tool("Edit", "automations/new.yaml"))

    def test_other_files_pass(self):
        for path in ("scenes.yaml", "input_boolean.yaml", "automations/README.md"):
            self.assertIsNone(self.file_tool("Write", path), path)


class Contract(Base):
    def run_hook(self, stdin):
        return subprocess.run(
            [sys.executable, HOOK],
            input=stdin,
            capture_output=True,
            text=True,
            env={**os.environ, "HA_CONFIG_DIR": self.root},
        )

    def payload(self, command):
        return json.dumps(
            {
                "tool_name": "Bash",
                "cwd": self.root,
                "tool_input": {"command": command},
            }
        )

    def test_block_exits_2_and_names_the_tool(self):
        for path, tool, skill in (
            ("automations/x.yaml", "ha-automation", "EditAutomation"),
            ("bits/x.yaml", "ha-script", "EditScript"),
        ):
            r = self.run_hook(self.payload(f"echo x > {path}"))
            self.assertEqual(r.returncode, 2)
            self.assertIn(f"{tool} create <file> --to {path}", r.stderr)
            self.assertIn(skill, r.stderr)

    def test_the_message_names_the_path_create_takes(self):
        r = self.run_hook(self.payload("cd automations && echo x > a.yaml"))
        self.assertIn("ha-automation create <file> --to automations/a.yaml", r.stderr)

    def test_block_prints_no_nul(self):
        r = self.run_hook(self.payload("echo x > automations/$(date).yaml"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("automations/*.yaml", r.stderr)
        self.assertIn("--to <path>", r.stderr)
        self.assertNotIn("\0", r.stderr)

    def test_allow_is_silent(self):
        r = self.run_hook(self.payload("cat automations.yaml"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_bad_input_fails_open(self):
        for stdin in ("", "not json", "[]", "null", '{"tool_name": "Bash"}'):
            r = self.run_hook(stdin)
            self.assertEqual((r.returncode, r.stderr), (0, ""), stdin)
        r = self.run_hook(self.payload("echo > 'a\0b' \"$(" * 50))
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
