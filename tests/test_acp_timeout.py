import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
BIN_AGY_COMPACT = REPO / "bin" / "agy-idle-compact"


def load_module(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestAcpTimeoutAndDryRunLock(unittest.TestCase):
    def _write_fake_agy(self, directory: pathlib.Path, body: str) -> pathlib.Path:
        script = directory / "fake-agy"
        script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def test_run_acp_compact_times_out_when_child_hangs_silently(self):
        mod = load_module("agy_timeout_silent", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            fake_agy = self._write_fake_agy(base, "import time\ntime.sleep(30)")
            t0 = time.monotonic()
            with mock.patch.object(mod, "AGY_BIN", str(fake_agy)), mock.patch.object(mod, "COMPACT_TIMEOUT_SEC", 1):
                ok, detail = mod.run_acp_compact("c1", str(base), base, "antigravity")
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertIn("timeout", detail.lower())
            self.assertLess(elapsed, 4.0)

    def test_run_acp_compact_times_out_on_partial_line_without_newline(self):
        mod = load_module("agy_timeout_partial", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            fake_agy = self._write_fake_agy(
                base,
                'import sys, time\nsys.stdout.write(\'{"jsonrpc":"2.0"\')\nsys.stdout.flush()\ntime.sleep(30)',
            )
            t0 = time.monotonic()
            with mock.patch.object(mod, "AGY_BIN", str(fake_agy)), mock.patch.object(mod, "COMPACT_TIMEOUT_SEC", 1):
                ok, detail = mod.run_acp_compact("c1", str(base), base, "antigravity")
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertIn("timeout", detail.lower())
            self.assertLess(elapsed, 4.0)

    def test_dry_run_skips_exclusive_file_lock(self):
        mod = load_module("agy_dry_run_lock", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            app_root = gemini_dir / "antigravity"
            app_root.mkdir(parents=True)
            db = app_root / "conversation_summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT, step_count INTEGER, last_modified_time TEXT,
                    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
                    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER,
                    battle_id TEXT DEFAULT ''
                )
                """
            )
            mod_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(time.time() - 1200))
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, '', 0, 0, 0, '')",
                ("c-dry", "Dry Candidate", 10, mod_iso, f'["file://{base}"]', "CASCADE_RUN_STATUS_IDLE"),
            )
            con.commit()
            con.close()

            log_dir = app_root / "brain" / "c-dry" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            tp = log_dir / "transcript.jsonl"
            tp.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}) + "\n"
                + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 200000}) + "\n",
                encoding="utf-8",
            )
            old_mtime = time.time() - 1200
            os.utime(tp, (old_mtime, old_mtime))

            state_dir = base / "state"
            state_dir.mkdir()
            lock_file = state_dir / "lock"
            with open(lock_file, "a") as held_fd:
                fcntl.flock(held_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                buf = io.StringIO()
                argv = [
                    "agy-idle-compact", "--dry-run", "--verbose",
                    "--gemini-dir", str(gemini_dir), "--app-data-dir", "antigravity",
                ]
                with mock.patch.object(mod, "STATE_DIR", state_dir), \
                     mock.patch.object(mod, "STATE_FILE", state_dir / "state.json"), \
                     mock.patch.object(mod, "LOCK_FILE", lock_file), \
                     mock.patch.object(sys, "argv", argv), \
                     redirect_stdout(buf):
                    rc = mod.main()
                fcntl.flock(held_fd.fileno(), fcntl.LOCK_UN)

            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertNotIn("another instance is already running", out)
            self.assertIn("[dry-run] would compact antigravity:c-dry", out)

    def test_run_acp_compact_drains_large_stderr_and_ignores_server_requests(self):
        mod = load_module("agy_stderr_rpc", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            fake_agy = self._write_fake_agy(
                base,
                "\n".join([
                    "import json, sys",
                    "sys.stderr.write('E' * 70000)",
                    "sys.stderr.flush()",
                    "for line in sys.stdin:",
                    "    req = json.loads(line)",
                    "    rid = req['id']",
                    "    if rid == 3:",
                    "        sys.stdout.write('123\\n')",
                    "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'session/request_permission', 'params': {}}) + '\\n')",
                    "        sys.stdout.flush()",
                    "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'ok': rid}}) + '\\n')",
                    "    sys.stdout.flush()",
                ]),
            )
            with mock.patch.object(mod, "AGY_BIN", str(fake_agy)), mock.patch.object(mod, "COMPACT_TIMEOUT_SEC", 5):
                ok, detail = mod.run_acp_compact("c1", str(base), base, "antigravity")
            self.assertTrue(ok, msg=detail)
            self.assertIn('"ok": 3', detail)

    def test_post_compact_verification_requires_new_checkpoint(self):
        mod = load_module("agy_post_verify", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tp = base / "transcript.jsonl"
            tp.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"}) + "\n"
                + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 200000}) + "\n",
                encoding="utf-8",
            )
            info = mod.inspect_transcript(tp)
            self.assertEqual(info["checkpointCount"], 0)
            self.assertFalse(info["alreadyCompacted"])

    def test_run_acp_compact_enforces_shorter_load_stage_timeout(self):
        mod = load_module("agy_stage_timeout", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            fake_agy = self._write_fake_agy(
                base,
                "\n".join([
                    "import json, sys, time",
                    "for line in sys.stdin:",
                    "    req = json.loads(line)",
                    "    if req['id'] == 1:",
                    "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {}}) + '\\n')",
                    "        sys.stdout.flush()",
                    "    elif req['id'] == 2:",
                    "        time.sleep(30)",
                ]),
            )
            t0 = time.monotonic()
            with mock.patch.object(mod, "AGY_BIN", str(fake_agy)), \
                 mock.patch.object(mod, "COMPACT_TIMEOUT_SEC", 30), \
                 mock.patch.object(mod, "ACP_INIT_TIMEOUT_SEC", 1), \
                 mock.patch.object(mod, "ACP_LOAD_TIMEOUT_SEC", 1):
                ok, detail = mod.run_acp_compact("c1", str(base), base, "antigravity")
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertIn("timeout", detail.lower())
            self.assertIn("id=2", detail)
            self.assertLess(elapsed, 4.0)


if __name__ == "__main__":
    unittest.main()
