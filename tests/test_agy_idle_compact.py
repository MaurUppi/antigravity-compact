import fcntl
import gc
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
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
BIN_AGY_COMPACT = REPO / "bin" / "agy-idle-compact"

SCHEMA_SQL = """
CREATE TABLE conversation_summaries (
    conversation_id TEXT PRIMARY KEY,
    title TEXT, step_count INTEGER, last_modified_time TEXT,
    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER
)
"""


def load_module(name: str, path: pathlib.Path = BIN_AGY_COMPACT):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def write_transcript(path: pathlib.Path, tokens: int, step: int = 1, mtime: float | None = None, extra_lines: list[dict] | None = None) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(extra_lines or [])
    rows.append({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"})
    rows.append({"step_index": step, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": tokens})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def make_app_db(
    gemini_dir: pathlib.Path,
    app_dir: str,
    cid: str,
    steps: int,
    now: float,
    idle_sec: int = 1200,
    tokens: int = 180000,
) -> pathlib.Path:
    app_root = gemini_dir / app_dir
    (app_root / "annotations").mkdir(parents=True, exist_ok=True)
    db_path = app_root / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute(SCHEMA_SQL)
    iso_mod = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - idle_sec))
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, '', 0, 0, 0)",
        (cid, f"Title {cid}", steps, iso_mod, '["file:///tmp"]', "CASCADE_RUN_STATUS_IDLE"),
    )
    con.commit()
    con.close()
    tp = app_root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    write_transcript(tp, tokens, step=1, mtime=now - idle_sec)
    return db_path


class TestStandaloneIdleCompact(unittest.TestCase):
    def test_native_store_candidate_filtering(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / "antigravity-cli"
            (app_root / "annotations").mkdir(parents=True)
            con = sqlite3.connect(":memory:")
            con.execute(SCHEMA_SQL)

            now = time.time()
            iso_20m = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 1200))
            iso_2m = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 120))
            iso_old = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 7200))

            def add_conv(cid, title, steps, mod_time, status, inp, cache, last_type="PLANNER_RESPONSE", archived=False, parent=""):
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                    (cid, title, steps, mod_time, '["file:///tmp"]', status, parent, 1 if parent else 0),
                )
                log_dir = app_root / "brain" / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                lines = [
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": inp, "cache_read_tokens": cache}),
                ]
                if last_type == "CHECKPOINT":
                    lines.append(json.dumps({"step_index": 2, "type": "CHECKPOINT", "content": "# Resuming"}))
                tp = log_dir / "transcript.jsonl"
                tp.write_text("\n".join(lines) + "\n")
                mod_ts = mod.parse_timestamp(mod_time)
                if mod_ts is not None:
                    os.utime(tp, (mod_ts, mod_ts))
                if archived:
                    (app_root / "annotations" / f"{cid}.pbtxt").write_text('title:"x" archived:true\n')

            add_conv("c-idle-ok", "Idle OK", 10, iso_20m, "CASCADE_RUN_STATUS_IDLE", 10000, 170000)
            add_conv("c-imm-ok", "Immediate OK", 20, iso_2m, "CASCADE_RUN_STATUS_IDLE", 5000, 410000)
            add_conv("c-already", "Compacted", 12, iso_20m, "CASCADE_RUN_STATUS_IDLE", 5000, 220000, last_type="CHECKPOINT")
            add_conv("c-arch", "Archived", 12, iso_20m, "CASCADE_RUN_STATUS_IDLE", 5000, 220000, archived=True)
            add_conv("c-old", "Too Old", 12, iso_old, "CASCADE_RUN_STATUS_IDLE", 5000, 220000)
            add_conv("c-sub", "Subagent", 12, iso_20m, "CASCADE_RUN_STATUS_IDLE", 5000, 220000, parent="c-idle-ok")

            cands = mod.fetch_candidates(
                con,
                app_root=app_root,
                min_tokens=150000,
                immediate_tokens=400000,
                min_idle_sec=900,
                max_idle_sec=3600,
                now_ts=now,
                only_conv=None,
                verbose=False,
            )
            con.close()
            self.assertEqual({c["conversationId"] for c in cands}, {"c-idle-ok", "c-imm-ok"})

    def test_parse_app_data_dirs_dedup_order_and_default(self):
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in (
                "AGY_APP_DATA_DIR", "AGY_COMPACT_IMMEDIATE_DELAY_SEC",
                "AGY_COMPACT_HARD_TOKENS", "AGY_COMPACT_MAX_CHECKPOINTS",
            )
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            mod = load_module("agy_idle_compact_defaults")
        self.assertEqual(mod.DEFAULT_APP_DATA_DIR, "antigravity,antigravity-cli")
        self.assertEqual(mod.DEFAULT_IMMEDIATE_DELAY_SEC, 240)
        self.assertEqual(mod.DEFAULT_HARD_TOKENS, 650000)
        self.assertEqual(mod.DEFAULT_MAX_CHECKPOINTS, 3)
        self.assertEqual(
            mod.parse_app_data_dirs(" antigravity , antigravity-cli , antigravity , "),
            ["antigravity", "antigravity-cli"],
        )
        self.assertEqual(mod.parse_app_data_dirs(""), [])

    def test_main_multi_app_data_dirs_and_state_key_compat(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            now = time.time()

            make_app_db(gemini_dir, "antigravity", "c-one", 10, now)
            make_app_db(gemini_dir, "antigravity-cli", "c-legacy", 12, now)
            state_dir.mkdir(parents=True)
            state_file.write_text(json.dumps({
                "version": 1,
                "compacted": {
                    "c-legacy": {"stepCount": 12, "attemptedAt": int(now - 100), "status": "ok"}
                },
            }))

            calls = []

            def fake_run(cid, cwd, gdir, app_dir, **kwargs):
                calls.append((app_dir, cid))
                return True, "{}"

            argv = [
                "agy-idle-compact",
                "--gemini-dir", str(gemini_dir),
                "--app-data-dir", "missing-dir,antigravity,antigravity-cli",
                "--verbose",
            ]
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", side_effect=fake_run), \
                 mock.patch.object(sys, "argv", argv):
                rc = mod.main()

            self.assertEqual(rc, 0)
            self.assertEqual(calls, [("antigravity", "c-one")])
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("antigravity:c-one", saved["compacted"])
            self.assertNotIn("c-one", saved["compacted"])

    def test_resolve_compact_instructions_priority_and_fallback(self):
        mod = load_module("agy_idle_compact")
        example_file = REPO / "examples" / "agy-compact-instructions.txt"
        self.assertTrue(example_file.is_file())
        example_text = example_file.read_text(encoding="utf-8")
        self.assertTrue(example_text.startswith("压缩对话时按以下规则写 <summary>：\n"))
        self.assertIn("7. 语言：跟随本会话用户的主要语言（中文会话用中文，全英文会话用英文）；代码、命令、路径、SHA 与报错保留原文。", example_text)
        self.assertTrue(example_text.endswith("\n"))

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            cfg_dir = gemini_dir / "config"
            cfg_dir.mkdir(parents=True)
            default_file = cfg_dir / "agy-compact-instructions.txt"
            custom_file = base / "custom.txt"
            custom_file.write_text("  from file\nline2  \n", encoding="utf-8")

            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, None, None))
            default_file.write_text("from default\n", encoding="utf-8")
            self.assertEqual(mod.resolve_compact_instructions(gemini_dir, None, None), "from default")
            self.assertEqual(mod.resolve_compact_instructions(gemini_dir, "from cli", None), "from cli")
            self.assertEqual(
                mod.resolve_compact_instructions(gemini_dir, "from cli", str(custom_file)),
                "from file\nline2",
            )
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "", None))
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "from cli", ""))
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "from cli", str(base / "nope.txt")))

    def test_build_compact_prompt_multiline_detection_and_acp_send(self):
        mod = load_module("agy_idle_compact")
        self.assertEqual(mod.build_compact_prompt(None), "/compact")
        self.assertEqual(mod.build_compact_prompt("   "), "/compact")
        self.assertEqual(mod.build_compact_prompt("规则1\n规则2"), "/compact 规则1\n规则2")
        self.assertEqual(mod.build_compact_prompt("  /COMPACT\n规则1  "), "/COMPACT\n规则1")

        self.assertTrue(mod.is_compact_command("/compact"))
        self.assertTrue(mod.is_compact_command("  /COMPACT\n1. 任务  "))
        self.assertFalse(mod.is_compact_command("/compactness"))
        self.assertFalse(mod.is_compact_command(""))

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tp = base / "transcript.jsonl"
            tp.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 200000}),
                    json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n1. 任务\n</USER_REQUEST>"}),
                ]) + "\n",
                encoding="utf-8",
            )
            tinfo = mod.inspect_transcript(tp)
            self.assertTrue(tinfo["alreadyCompacted"])

            captured_path = base / "captured.json"
            fake_agy = base / "fake-agy.py"
            fake_agy.write_text(
                f"""#!{sys.executable}
import json, sys
sent = []
for line in sys.stdin:
    msg = json.loads(line)
    sent.append(msg)
    if msg["id"] == 3:
        with open({str(captured_path)!r}, "w", encoding="utf-8") as f:
            json.dump(sent, f)
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"ok": True}}}}) + "\\n")
    sys.stdout.flush()
    if msg["id"] == 3:
        break
""",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            with mock.patch.object(mod, "AGY_BIN", str(fake_agy)):
                ok, _ = mod.run_acp_compact("c1", str(base), base, "antigravity", prompt_text="/compact 规则1\n规则2")
            self.assertTrue(ok)
            sent = json.loads(captured_path.read_text(encoding="utf-8"))
            self.assertEqual(sent[2]["params"]["prompt"][0]["text"], "/compact 规则1\n规则2")

    def test_three_tier_thresholds_and_expected_step_in_fetch_candidates(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / "antigravity"
            (app_root / "annotations").mkdir(parents=True)
            con = sqlite3.connect(":memory:")
            con.execute(SCHEMA_SQL)
            now = time.time()

            def add(cid, idle_s, tokens, last_step=3):
                mod_ts = now - idle_s
                mod_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(mod_ts))
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, 10, ?, '[\"file:///tmp\"]', 'CASCADE_RUN_STATUS_IDLE', '', 0, 0, 0)",
                    (cid, cid, mod_iso),
                )
                tp = app_root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
                write_transcript(tp, tokens, step=last_step, mtime=mod_ts)

            add("c-hard", 20, 700000, last_step=3)
            add("c-imm-wait", 120, 450000, last_step=3)
            add("c-imm-ready", 250, 450000, last_step=3)
            add("c-advanced", 250, 450000, last_step=5)

            cands = mod.fetch_candidates(
                con, app_root=app_root, min_tokens=150000, immediate_tokens=400000,
                min_idle_sec=900, max_idle_sec=3600, now_ts=now, only_conv=None,
                verbose=False, hard_tokens=650000, immediate_delay_sec=240,
            )
            self.assertEqual({c["conversationId"] for c in cands}, {"c-hard", "c-imm-ready", "c-advanced"})

            cands_adv = mod.fetch_candidates(
                con, app_root=app_root, min_tokens=150000, immediate_tokens=400000,
                min_idle_sec=900, max_idle_sec=3600, now_ts=now, only_conv="c-advanced",
                verbose=False, expected_step=3,
            )
            self.assertEqual(cands_adv, [])

            cands_same = mod.fetch_candidates(
                con, app_root=app_root, min_tokens=150000, immediate_tokens=400000,
                min_idle_sec=900, max_idle_sec=3600, now_ts=now, only_conv="c-imm-ready",
                verbose=False, expected_step=3,
            )
            self.assertEqual([c["conversationId"] for c in cands_same], ["c-imm-ready"])
            con.close()

    def test_stop_hook_hard_vs_immediate_delay_and_schedule_args(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tp = base / "antigravity" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl"
            payload = json.dumps({"conversationId": "c1", "lastUserInput": "please continue", "transcriptPath": str(tp)})

            write_transcript(tp, 700000, step=7)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(400000, base, "antigravity", hard_tokens=650000, immediate_delay_sec=240, instructions_file="/x/inst.txt")
            sched.assert_called_once()
            _, kwargs = sched.call_args
            args = sched.call_args.args
            self.assertEqual(kwargs.get("min_tokens", args[1] if len(args) > 1 else None), 650000)
            self.assertEqual(kwargs.get("delay_sec"), 3)
            self.assertEqual(kwargs.get("expected_step"), 7)
            self.assertEqual(kwargs.get("instructions_file"), "/x/inst.txt")

            write_transcript(tp, 450000, step=9)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(400000, base, "antigravity", hard_tokens=650000, immediate_delay_sec=240, instructions_file="/x/inst.txt")
            sched.assert_called_once()
            _, kwargs = sched.call_args
            args = sched.call_args.args
            self.assertEqual(kwargs.get("min_tokens", args[1] if len(args) > 1 else None), 400000)
            self.assertEqual(kwargs.get("delay_sec"), 240)
            self.assertEqual(kwargs.get("expected_step"), 9)

            compact_payload = json.dumps({"conversationId": "c1", "lastUserInput": "/compact\n1. 任务", "transcriptPath": str(tp)})
            with mock.patch.object(sys, "stdin", io.StringIO(compact_payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(400000, base, "antigravity", hard_tokens=650000, immediate_delay_sec=240)
            sched.assert_not_called()

            with mock.patch.object(mod.shutil, "which", return_value=None), \
                 mock.patch.object(mod.subprocess, "Popen") as popen:
                mod.schedule_delayed_compact("c1", 400000, base, "antigravity", delay_sec=240, expected_step=9, instructions_file="/x/inst.txt")
            cmd = popen.call_args.args[0]
            self.assertIn("time.sleep(240)", cmd[2])
            self.assertIn("--expected-step", cmd)
            self.assertIn("9", cmd)
            self.assertIn("--instructions-file", cmd)
            self.assertIn("/x/inst.txt", cmd)

    def test_battle_id_active_write_guard_and_checkpoint_circuit_breaker(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / "antigravity"
            (app_root / "annotations").mkdir(parents=True)
            con = sqlite3.connect(":memory:")
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT, step_count INTEGER, last_modified_time TEXT,
                    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
                    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER,
                    battle_id TEXT
                )
                """
            )
            now = time.time()
            iso_20m = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 1200))

            def add(cid, battle_id="", mtime_age=1200, checkpoints=0, pad_before_tail=False):
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, 10, ?, '[\"file:///tmp\"]', 'CASCADE_RUN_STATUS_IDLE', '', 0, 0, 0, ?)",
                    (cid, cid, iso_20m, battle_id),
                )
                log_dir = app_root / "brain" / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                lines = []
                for i in range(checkpoints):
                    if i % 2 == 0:
                        lines.append(json.dumps({"step_index": i, "type": "CHECKPOINT", "content": "# cp"}))
                    else:
                        lines.append(json.dumps({"step_index": i, "type": "CHECKPOINT", "content": "# cp"}, separators=(",", ":")))
                if pad_before_tail:
                    lines.append(json.dumps({"step_index": 50, "type": "TOOL_RESULT", "content": "x" * 270000}))
                lines.append(json.dumps({"step_index": 99, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}))
                lines.append(json.dumps({"step_index": 100, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 200000}))
                tp = log_dir / "transcript.jsonl"
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tp, (now - mtime_age, now - mtime_age))
                return tp

            add("c-ok", battle_id="", mtime_age=1200, checkpoints=2)
            add("c-battle", battle_id="battle-1", mtime_age=1200, checkpoints=0)
            add("c-recent", battle_id="", mtime_age=5, checkpoints=0)
            tp_max = add("c-max-ckpt", battle_id="", mtime_age=1200, checkpoints=3, pad_before_tail=True)

            tinfo = mod.inspect_transcript(tp_max)
            self.assertEqual(tinfo["checkpointCount"], 3)
            self.assertFalse(tinfo["alreadyCompacted"])

            cands = mod.fetch_candidates(
                con, app_root=app_root, min_tokens=150000, immediate_tokens=400000,
                min_idle_sec=900, max_idle_sec=3600, now_ts=now, only_conv=None,
                verbose=False, max_checkpoints=3, active_write_guard_sec=15,
            )
            self.assertEqual({c["conversationId"] for c in cands}, {"c-ok"})

            cands_only_recent = mod.fetch_candidates(
                con, app_root=app_root, min_tokens=150000, immediate_tokens=400000,
                min_idle_sec=900, max_idle_sec=3600, now_ts=now, only_conv="c-recent",
                verbose=False, max_checkpoints=3, active_write_guard_sec=15,
            )
            self.assertEqual([c["conversationId"] for c in cands_only_recent], ["c-recent"])
            con.close()

    def test_should_skip_from_state_retries_and_cooldown(self):
        mod = load_module("agy_idle_compact")
        now = 10000.0
        self.assertEqual(mod.should_skip_from_state(None, 10, now, 2, 600), (False, ""))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 9, "status": "ok"}, 10, now, 2, 600), (False, ""))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "ok"}, 10, now, 2, 600), (True, "already ok at step 10"))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "started", "attemptedAt": now - 10}, 10, now, 2, 600), (True, "already started at step 10"))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "error", "retryCount": 0, "finishedAt": now - 100}, 10, now, 2, 600), (True, "retry cooldown"))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "error", "retryCount": 0, "finishedAt": now - 700}, 10, now, 2, 600), (False, ""))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "warn_no_checkpoint", "retryCount": 1, "finishedAt": now - 700}, 10, now, 2, 600), (False, ""))
        self.assertEqual(mod.should_skip_from_state({"stepCount": 10, "status": "error", "retryCount": 2, "finishedAt": now - 700}, 10, now, 2, 600), (True, "retry limit reached"))

    def test_main_retry_count_increment_and_reset(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            now = time.time()

            db_path = make_app_db(gemini_dir, "antigravity", "c1", 10, now, tokens=200000)
            state_dir.mkdir(parents=True)
            state_file.write_text(json.dumps({
                "version": 1,
                "compacted": {
                    "antigravity:c1": {
                        "stepCount": 10,
                        "attemptedAt": int(now - 700),
                        "finishedAt": int(now - 700),
                        "status": "error",
                        "retryCount": 0,
                    }
                },
            }))

            argv = [
                "agy-idle-compact",
                "--gemini-dir", str(gemini_dir),
                "--app-data-dir", "antigravity",
                "--max-retries", "2",
                "--retry-cooldown", "600",
            ]
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", return_value=(False, "boom")) as run_mock, \
                 mock.patch.object(sys, "argv", argv):
                mod.main()
            self.assertEqual(run_mock.call_count, 1)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["compacted"]["antigravity:c1"]["retryCount"], 1)

            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", return_value=(False, "boom")) as run_mock, \
                 mock.patch.object(sys, "argv", argv):
                mod.main()
            self.assertEqual(run_mock.call_count, 0)

            con = sqlite3.connect(db_path)
            con.execute("UPDATE conversation_summaries SET step_count = 11 WHERE conversation_id = 'c1'")
            con.commit()
            con.close()
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", return_value=(False, "boom2")) as run_mock, \
                 mock.patch.object(sys, "argv", argv):
                mod.main()
            self.assertEqual(run_mock.call_count, 1)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["compacted"]["antigravity:c1"]["retryCount"], 0)

    def test_run_acp_compact_closes_pipes_and_reaps_killed_process(self):
        import subprocess as sp

        mod = load_module("agy_idle_compact")
        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.stdout = mock.MagicMock()
        fake_proc.stdout.readline.return_value = ""
        fake_proc.stderr = mock.MagicMock()
        fake_proc.stderr.read.return_value = "err"
        fake_proc.wait.side_effect = [sp.TimeoutExpired("agy", 5), 0]

        with mock.patch.object(mod.subprocess, "Popen", return_value=fake_proc):
            ok, _ = mod.run_acp_compact("c1", "/tmp", pathlib.Path("/tmp"), "antigravity")
        self.assertFalse(ok)
        fake_proc.stdin.close.assert_called_once()
        fake_proc.stdout.close.assert_called_once()
        fake_proc.stderr.close.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertEqual(fake_proc.wait.call_count, 2)
        self.assertEqual(fake_proc.wait.call_args_list[1], mock.call(timeout=5))

    def test_main_lock_contention_closes_lock_fd(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            now = time.time()
            make_app_db(gemini_dir, "antigravity", "c1", 10, now)
            state_dir.mkdir(parents=True)
            with open(lock_file, "a") as holder:
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                argv = ["agy-idle-compact", "--gemini-dir", str(gemini_dir), "--app-data-dir", "antigravity"]
                with mock.patch.object(mod, "STATE_DIR", state_dir), \
                     mock.patch.object(mod, "STATE_FILE", state_file), \
                     mock.patch.object(mod, "LOCK_FILE", lock_file), \
                     mock.patch.object(sys, "argv", argv):
                    rc = mod.main()
                gc.collect()
                self.assertEqual(rc, 0)
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

    def test_stop_hook_max_checkpoints_and_instructions_forwarding(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tp = base / "antigravity" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl"
            tp.parent.mkdir(parents=True)

            def write_cp(count: int):
                lines = [
                    json.dumps({"step_index": i, "type": "CHECKPOINT", "content": "# cp"})
                    for i in range(count)
                ]
                lines.append(json.dumps({"step_index": 10, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 700000}))
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")

            payload = json.dumps({"conversationId": "c1", "lastUserInput": "go", "transcriptPath": str(tp)})

            # At max_checkpoints=3 -> must not schedule
            write_cp(3)
            argv = [
                "agy-idle-compact", "--stop-hook",
                "--gemini-dir", str(base), "--app-data-dir", "antigravity",
                "--hard-tokens", "650000", "--max-checkpoints", "3",
                "--instructions", "keep sha",
            ]
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched, \
                 mock.patch.object(sys, "argv", argv):
                rc = mod.main()
            self.assertEqual(rc, 0)
            sched.assert_not_called()

            # Below max_checkpoints=3 -> schedules and forwards instructions
            write_cp(2)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched, \
                 mock.patch.object(sys, "argv", argv):
                rc = mod.main()
            self.assertEqual(rc, 0)
            sched.assert_called_once()
            self.assertEqual(sched.call_args.kwargs.get("instructions"), "keep sha")

            # Verify schedule_delayed_compact uses --instructions=<val> (supports leading '-' and '')
            for inst_val in ("keep sha", "-leading-dash", ""):
                with mock.patch.object(mod.shutil, "which", return_value=None), \
                     mock.patch.object(mod.subprocess, "Popen") as popen:
                    mod.schedule_delayed_compact(
                        "c1", 650000, base, "antigravity", delay_sec=3, instructions=inst_val,
                    )
                cmd = popen.call_args.args[0]
                self.assertIn(f"--instructions={inst_val}", cmd)

    def test_stop_hook_multi_dir_probe_and_malformed_payload(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            # Non-dict / invalid field types must safely return 0
            for bad in ("[]", '"hello"', '{"conversationId": 123}', '{"conversationId": "c1", "lastUserInput": ["x"]}'):
                with mock.patch.object(sys, "stdin", io.StringIO(bad)), \
                     mock.patch.object(mod, "schedule_delayed_compact") as sched:
                    self.assertEqual(mod.handle_stop_hook(400000, base, "antigravity"), 0)
                sched.assert_not_called()

            # Missing transcriptPath probes parsed app_data_dirs in order
            tp_cli = base / "antigravity-cli" / "brain" / "c2" / ".system_generated" / "logs" / "transcript.jsonl"
            tp_cli.parent.mkdir(parents=True)
            tp_cli.write_text(
                json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 700000}) + "\n",
                encoding="utf-8",
            )
            payload = json.dumps({"conversationId": "c2", "lastUserInput": "next"})
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                rc = mod.handle_stop_hook(400000, base, "antigravity,antigravity-cli", hard_tokens=650000)
            self.assertEqual(rc, 0)
            sched.assert_called_once()
            self.assertEqual(sched.call_args.kwargs.get("app_data_dir"), "antigravity-cli")

    def test_save_state_immutable_and_preserves_subsequent_batch_entries(self):
        mod = load_module("agy_idle_compact")
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            now = time.time()

            orig = {
                "version": 1,
                "compacted": {
                    f"old:{i}": {"stepCount": 1, "attemptedAt": 1000 + i, "status": "ok"}
                    for i in range(205)
                },
            }
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file):
                new_state = mod.save_state(orig)
            self.assertEqual(len(orig["compacted"]), 205)
            self.assertIsInstance(new_state, dict)
            self.assertEqual(len(new_state["compacted"]), 200)

            # Batch of 2 new conversations starting from 200 existing entries
            db_path = make_app_db(gemini_dir, "antigravity", "c-new-1", 10, now)
            con = sqlite3.connect(db_path)
            iso_mod = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 1200))
            con.execute(
                "INSERT INTO conversation_summaries VALUES ('c-new-2', 'Title 2', 11, ?, '[\"file:///tmp\"]', 'CASCADE_RUN_STATUS_IDLE', '', 0, 0, 0)",
                (iso_mod,),
            )
            con.commit()
            con.close()
            tp2 = gemini_dir / "antigravity" / "brain" / "c-new-2" / ".system_generated" / "logs" / "transcript.jsonl"
            tp2.parent.mkdir(parents=True, exist_ok=True)
            tp2.write_text(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 200000}) + "\n",
                encoding="utf-8",
            )
            os.utime(tp2, (now - 1200, now - 1200))

            state_file.write_text(json.dumps({
                "version": 1,
                "compacted": {
                    f"old:{i}": {"stepCount": 1, "attemptedAt": 1000 + i, "status": "ok"}
                    for i in range(200)
                },
            }))

            argv = ["agy-idle-compact", "--gemini-dir", str(gemini_dir), "--app-data-dir", "antigravity"]
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", return_value=(True, "{}")), \
                 mock.patch.object(sys, "argv", argv):
                rc = mod.main()
            self.assertEqual(rc, 0)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("antigravity:c-new-1", saved["compacted"])
            self.assertIn("antigravity:c-new-2", saved["compacted"])
            self.assertEqual(saved["compacted"]["antigravity:c-new-1"]["status"], "warn_no_checkpoint")
            self.assertEqual(saved["compacted"]["antigravity:c-new-2"]["status"], "warn_no_checkpoint")

    def test_env_int_invalid_app_dirs_and_non_utf8_instructions(self):
        with mock.patch.dict(os.environ, {"AGY_COMPACT_MIN_TOKENS": "", "AGY_COMPACT_HARD_TOKENS": "bad-int"}):
            mod = load_module("agy_idle_compact_bad_env")
        self.assertEqual(mod.DEFAULT_MIN_TOKENS, 150000)
        self.assertEqual(mod.DEFAULT_HARD_TOKENS, 650000)

        self.assertEqual(
            mod.parse_app_data_dirs("../etc, a/b, c\\d, ., .., antigravity, antigravity-cli"),
            ["antigravity", "antigravity-cli"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            (gemini_dir / "config").mkdir(parents=True)
            bad_file = base / "bad.txt"
            bad_file.write_bytes(b"\xff\xfeinvalid")
            (gemini_dir / "config" / "agy-compact-instructions.txt").write_bytes(b"\xff\xfe")

            with mock.patch.object(mod, "log") as log_mock:
                self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "fallback", str(bad_file)))
                self.assertGreaterEqual(log_mock.call_count, 1)
            with mock.patch.object(mod, "log") as log_mock:
                self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "fallback", str(base / "missing.txt")))
                self.assertGreaterEqual(log_mock.call_count, 1)
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, None, None))

    def test_sqlite_uri_quoting_schema_guard_and_db_error_isolation(self):
        mod = load_module("agy_idle_compact")
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            # Empty DB and missing-column DB return [] without raising
            empty_con = sqlite3.connect(":memory:")
            try:
                self.assertEqual(
                    mod.fetch_candidates(empty_con, base, 150000, 400000, 900, 3600, now, None, False),
                    [],
                )
                empty_con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT)")
                self.assertEqual(
                    mod.fetch_candidates(empty_con, base, 150000, 400000, 900, 3600, now, None, False),
                    [],
                )
            finally:
                empty_con.close()

            # URI with ? and # plus corrupt DB isolation
            gemini_dir = base / "dir?a#b"
            state_dir = base / "state"
            (gemini_dir / "bad-dir").mkdir(parents=True)
            (gemini_dir / "bad-dir" / "conversation_summaries.db").write_bytes(b"not a sqlite db")
            make_app_db(gemini_dir, "good-dir", "c-good", 10, now)

            calls = []
            argv = ["agy-idle-compact", "--gemini-dir", str(gemini_dir), "--app-data-dir", "bad-dir,good-dir"]
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_dir / "state.json"), \
                 mock.patch.object(mod, "LOCK_FILE", state_dir / "lock"), \
                 mock.patch.object(mod, "run_acp_compact", side_effect=lambda cid, *a, **kw: (calls.append(cid) or True, "{}")), \
                 mock.patch.object(sys, "argv", argv):
                rc = mod.main()
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["c-good"])

    def test_should_skip_from_state_malformed_and_started_timeout(self):
        mod = load_module("agy_idle_compact")
        now = 10000.0
        for bad in ("oops", 123, []):
            self.assertEqual(mod.should_skip_from_state(bad, 10, now, 2, 600), (False, ""))
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "error", "retryCount": "bad", "finishedAt": "nan-x"},
                10, now, 2, 600,
            ),
            (False, ""),
        )
        # Recent started -> skip; stale started (>= COMPACT_TIMEOUT_SEC + 60) -> self-heal
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "started", "attemptedAt": now - 60},
                10, now, 2, 600,
            ),
            (True, "already started at step 10"),
        )
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "started", "attemptedAt": now - (mod.COMPACT_TIMEOUT_SEC + 61)},
                10, now, 2, 600,
            ),
            (False, ""),
        )


if __name__ == "__main__":
    unittest.main()
