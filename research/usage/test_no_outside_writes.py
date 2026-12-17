#!/usr/bin/env python3
"""Fails if a test in this folder writes outside the temp folders it made itself.

    python3 test_no_outside_writes.py

Runs every other test_*.py here in a process of its own, against a made-up Mac: a HOME with a Grok Bot chat
replica and a Cursor CLI, and a box folder that is mounted and writable, which is when a stray write does
damage. An audit hook refuses and reports every write outside the test's own temp folders. A program that a
test starts is out of the hook's sight, so nothing in the made-up Mac may have changed afterwards either.
"""
import base64
import fcntl
import inspect
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
# the builder sits beside the tests where it is published, one folder up in a review copy
sys.path[:0] = [str(FOLDER), str(FOLDER.parent)]
sys.dont_write_bytecode = True
import collect_grok_box_activity as box  # noqa: E402

WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def made_up_mac(root):
    """Something to lose in every place outside a test's temp folders that a build reads or writes."""
    home, data, manage = root / "home", root / "box", box.MANAGE_ID
    name = base64.b32encode(f"transcript.replicas.{manage}".encode()).decode().rstrip("=").lower()
    chat = {"value": {"entries": [{"kind": "message", "role": "user", "content": "real", "timestampMs": 1.7e12}]}}
    cli = home / ".local/bin/cursor-agent"
    files = {
        home / f"Library/Application Support/Grok Bot/sand-client-persistence/{name}.blob": json.dumps(chat),
        data / f"agent-transcripts/{manage}/{manage}.jsonl": '{"role": "user", "message": "the real transcript"}\n',
        data / "receipts/routine-receipts.log": "2026-12-16T09:30 PT | daily-mac-cli-update | ok | real\n",
        data / "jev/logs/20261216T183719723Z-real.json": "{}",
        cli: '#!/bin/sh\necho started >> "$HOME/.cursor-agent-ran"\necho 2026.12.15-99da7c2\n',
    }
    for aid, bot in box.ROSTER_IDS.items():
        files[data / "agents" / aid / "profile.json"] = json.dumps({"name": bot, "title": bot})
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    cli.chmod(0o755)


def contents(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else b"" for p in root.rglob("*")}


def full_path(path, folder=-1):
    """The real path; shutil.rmtree deletes by bare name inside an open folder, so that folder is resolved."""
    path = os.fsdecode(path)
    if isinstance(folder, int) and folder >= 0 and not os.path.isabs(path):
        if hasattr(fcntl, "F_GETPATH"):  # macOS
            base = fcntl.fcntl(folder, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0].decode()
        else:
            base = os.readlink(f"/proc/self/fd/{folder}")
        path = os.path.join(base, path)
    return os.path.realpath(path)


def run_one(target, mac, report):
    """In a process of its own: run one test file; refuse and note each write outside its temp folders."""
    data = Path(mac) / "box"
    box.BOX_AGENTS, box.BOX_TRANS = data / "agents", data / "agent-transcripts"
    box.RECEIPTS_LOG, box.JEV_LOG_DIR = data / "receipts/routine-receipts.log", data / "jev/logs"
    tempfile.gettempdir()  # tries a write of its own the first time
    own, stray, watching = [], [], [True]

    def check(event, path, folder=-1):
        if isinstance(path, int):  # an open file, already checked when it was opened
            return
        path = full_path(path, folder)
        if path != os.devnull and not any(path == p or path.startswith(p + os.sep) for p in own):
            stray.append(f"{event} {path}")
            raise PermissionError(f"a test may not write outside its temp folders: {path}")

    def hook(event, args):
        if not watching:
            return
        if event in ("tempfile.mkdtemp", "tempfile.mkstemp"):
            own.append(full_path(args[0]))
        elif event == "open":
            path, mode, flags = args
            if (isinstance(mode, str) and set(mode) & set("wax+")) or (flags or 0) & WRITE_FLAGS:
                check(event, path)
        elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.chown", "os.utime"):
            check(event, args[0], args[-1])
        elif event == "os.truncate":
            check(event, args[0])
        elif event in ("os.rename", "os.link", "os.symlink"):
            if event == "os.rename":  # the source disappears too
                check(event, args[0], args[2])
            check(event, args[1], args[-1])
        elif event == "sqlite3.connect":
            name = os.fsdecode(args[0])
            if name != ":memory:" and not (name.startswith("file:") and "mode=ro" in name):
                check(event, name)

    sys.addaudithook(hook)
    sys.argv, code = [target], 0
    try:
        defined = runpy.run_path(target, run_name="__main__")
        for name, test in defined.items():  # a pytest-style file only defines its tests
            if name.startswith("test_") and inspect.isfunction(test):
                test(*(Path(tempfile.mkdtemp()) for _ in inspect.signature(test).parameters))
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else int(e.code is not None)
    except BaseException as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        code = 1
    watching.clear()
    Path(report).write_text(json.dumps({"stray": stray, "code": code}))


class OutsideWriteTests(unittest.TestCase):
    maxDiff = None

    def strays(self, target):
        """Everything one test file wrote, or tried to write, outside its own temp folders."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            mac, report = root / "mac", root / "report.json"
            (root / "tmp").mkdir()
            made_up_mac(mac)
            before = contents(mac)
            env = dict(os.environ, HOME=str(mac / "home"), TMPDIR=str(root / "tmp"), PYTHONDONTWRITEBYTECODE="1")
            p = subprocess.run([sys.executable, __file__, "--run-one", str(target), str(mac), str(report)],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=600)
            self.assertTrue(report.is_file(), p.stderr[-2000:])
            got, after = json.loads(report.read_text()), contents(mac)
            if got["code"]:
                print(f"note: {Path(target).name} fails by itself; its writes are checked up to there", file=sys.stderr)
            changed = sorted(k for k in {*before, *after} if before.get(k) != after.get(k))
            return [s.replace(str(root), "") for s in got["stray"]] + [f"changed {k}" for k in changed]

    def test_no_test_file_writes_outside_its_temp_folders(self):
        files = [p for p in sorted(FOLDER.glob("test_*.py")) if p.name != Path(__file__).name]
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=path.name):
                self.assertEqual(self.strays(path), [])

    def test_a_stray_write_is_refused_and_reported(self):
        mirror = f"/mac/box/agent-transcripts/{box.MANAGE_ID}"
        leaks = {
            # what the first version of test_roster_and_cursor.py did: a temp builder folder, the real mirror
            "cab.HERE = Path(tempfile.mkdtemp()); cab.sync_manage_bot_transcript_from_client()":
                [f"os.mkdir {mirror}", f"open {mirror}/{box.MANAGE_ID}.jsonl"],
            "box.RECEIPTS_LOG.unlink()": ["os.remove /mac/box/receipts/routine-receipts.log"],
            "subprocess.run([str(Path.home() / '.local/bin/cursor-agent')])": ["changed home/.cursor-agent-ran"],
        }
        start = ("import subprocess, tempfile\nfrom pathlib import Path\nimport collect_and_build as cab\n"
                 "import collect_grok_box_activity as box\n")
        with tempfile.TemporaryDirectory() as d:
            for line, expected in leaks.items():
                sample = Path(d) / "sample.py"
                sample.write_text(f"{start}try:\n    {line}\nexcept OSError:\n    pass\n")
                self.assertEqual(self.strays(sample), expected, line)
            sample.write_text(f"{start}(Path(tempfile.mkdtemp()) / 'own.txt').write_text('x')\n")
            self.assertEqual(self.strays(sample), [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run-one"]:
        run_one(*sys.argv[2:])
    else:
        unittest.main()
