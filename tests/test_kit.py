import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
BIN_HOOK = REPO / "bin" / "agy-hook"
BIN_AGY_COMPACT = REPO / "bin" / "agy-idle-compact"
BIN_COMPACT = REPO / "bin" / "t3-antigravity-idle-compact"
BIN_SYNC = REPO / "bin" / "t3-antigravity-sync-instances"


def load_module(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestAgyHook(unittest.TestCase):
    def _pre(self, cmd: str, cwd: str = "/tmp/work", is_daemon: bool = False, extra_env: dict | None = None):
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        payload = {
            "cwd": cwd,
            "toolCall": {
                "id": "call_1",
                "name": "run_command",
                "args": {"CommandLine": cmd, "IsDaemon": is_daemon},
            },
        }
        r = subprocess.run(
            [sys.executable, str(BIN_HOOK), "pre-tool"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        return json.loads(r.stdout)

    def test_guardrails(self):
        self.assertEqual(self._pre("rm -rf /")["decision"], "deny")
        self.assertEqual(self._pre("rm -rf ~")["decision"], "deny")
        self.assertEqual(self._pre("rm -rf /opt/foo")["decision"], "force_ask")
        self.assertEqual(self._pre("rm -rf dist", cwd="/tmp/myrepo"), {"decision": "allow"})
        self.assertEqual(self._pre("cat .env")["decision"], "deny")
        self.assertEqual(self._pre("cat .env.production")["decision"], "deny")
        self.assertEqual(self._pre("cat .env.example"), {"decision": "allow"})
        self.assertEqual(self._pre("git push --force origin feat")["decision"], "force_ask")
        self.assertEqual(self._pre("git push origin main")["decision"], "force_ask")
        self.assertEqual(self._pre("git push origin feat/clean"), {"decision": "allow"})
        self.assertEqual(self._pre("git reset --hard HEAD~1")["decision"], "force_ask")
        self.assertEqual(self._pre("docker system prune -a")["decision"], "force_ask")
        self.assertEqual(self._pre('psql -c "DROP TABLE users;"')["decision"], "force_ask")

    def test_shrink_rewrite_and_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_engine = pathlib.Path(tmp) / "caveman-engine"
            fake_engine.write_text("#!/bin/sh\nexit 0\n")
            fake_engine.chmod(0o755)
            env = {"AGY_HOOK_SHRINK_BIN": str(fake_engine)}

            out = self._pre("git log -n 20 --stat", extra_env=env)
            self.assertEqual(out["decision"], "allow")
            self.assertIn("run-shrink -- git log -n 20 --stat", out["overwrite"]["CommandLine"])

            self.assertEqual(self._pre("git commit -m test", extra_env=env), {"decision": "allow"})
            self.assertEqual(self._pre("git log | head -5", extra_env=env), {"decision": "allow"})
            self.assertEqual(self._pre("docker logs -f api", extra_env=env), {"decision": "allow"})
            self.assertEqual(self._pre("npm run dev", is_daemon=True, extra_env=env), {"decision": "allow"})
            self.assertEqual(
                self._pre("git log -n 5", extra_env={**env, "AGY_HOOK_DISABLE_SHRINK": "1"}),
                {"decision": "allow"},
            )

    def test_run_shrink_preserves_exit_code_and_small_passthrough(self):
        r_ok = subprocess.run(
            [sys.executable, str(BIN_HOOK), "run-shrink", "--", sys.executable, "-c", "print('hello')"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(r_ok.stdout.strip(), "hello")

        r_err = subprocess.run(
            [sys.executable, str(BIN_HOOK), "run-shrink", "--", sys.executable, "-c", "import sys; sys.exit(42)"],
            capture_output=True,
        )
        self.assertEqual(r_err.returncode, 42)

    def test_session_start_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Non-git directory returns empty JSON
            r_non = subprocess.run(
                [sys.executable, str(BIN_HOOK), "session-start"],
                input=json.dumps({"workspacePaths": [tmp]}),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(r_non.stdout), {})

            # Git repo with optional notes directory
            repo = pathlib.Path(tmp) / "demo-app"
            repo.mkdir()
            (repo / "go.mod").write_text("module demo\n")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "go.mod"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial commit"], check=True)

            notes = pathlib.Path(tmp) / "notes"
            (notes / "projects").mkdir(parents=True)
            (notes / "projects" / "demo-app.md").write_text("# Demo App\nStatus: active\n")

            env = os.environ.copy()
            env["AGY_HOOK_NOTES_DIR"] = str(notes)
            r_git = subprocess.run(
                [sys.executable, str(BIN_HOOK), "session-start"],
                input=json.dumps({"workspacePaths": [str(repo)]}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )
            data = json.loads(r_git.stdout)
            msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Repo Bootstrap (demo-app)", msg)
            self.assertIn("stack: go", msg)
            self.assertIn("initial commit", msg)
            self.assertIn("demo-app.md", msg)


class TestIdleCompact(unittest.TestCase):
    def test_fetch_candidates_dual_threshold_and_filters(self):
        mod = load_module("idle_compact", BIN_COMPACT)
        con = sqlite3.connect(":memory:")
        con.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT, title TEXT, active_provider_thread_id TEXT,
                archived_at TEXT, deleted_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_provider_threads (
                provider_thread_id TEXT, driver TEXT, status TEXT,
                owner_node_id TEXT, last_run_ordinal INTEGER,
                updated_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_subagents (
                thread_id TEXT, status TEXT, completion_delivery_state TEXT
            );
            """
        )

        now = time.time()
        iso_20m_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1200))
        iso_2m_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120))
        iso_future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600))

        rows = [
            # Eligible: 180k tokens, idle 20m
            ("t-idle-ok", "Idle OK", "pt1", None, None, {}, "idle", 180000, iso_20m_ago),
            # Eligible immediately: 420k tokens, idle only 2m
            ("t-imm-ok", "Immediate OK", "pt2", None, None, {}, "idle", 420000, iso_2m_ago),
            # Skipped: 180k tokens, idle only 2m (< 15m)
            ("t-too-fresh", "Too Fresh", "pt3", None, None, {}, "idle", 180000, iso_2m_ago),
            # Skipped: settled via settledAt
            ("t-settled", "Settled", "pt4", None, None, {"settledAt": iso_20m_ago}, "idle", 300000, iso_20m_ago),
            # Skipped: snoozedUntil in future
            ("t-snoozed", "Snoozed", "pt5", None, None, {"snoozedUntil": iso_future}, "idle", 300000, iso_20m_ago),
            # Skipped: below 150k
            ("t-small", "Small", "pt6", None, None, {}, "idle", 90000, iso_20m_ago),
        ]
        for tid, title, ptid, arch, dele, tpj, status, tok, updated in rows:
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?)",
                (tid, title, ptid, arch, dele, json.dumps(tpj)),
            )
            con.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, 'antigravity', ?, NULL, 1, ?, ?)",
                (ptid, status, updated, json.dumps({"contextUsage": {"usedTokens": tok}, "updatedAt": updated})),
            )

        cands = mod.fetch_candidates(
            con,
            min_tokens=150000,
            immediate_tokens=400000,
            min_idle_sec=900,
            max_idle_sec=0,
            now_ts=now,
            only_thread=None,
            verbose=False,
        )
        con.close()
        ids = {c["threadId"] for c in cands}
        self.assertEqual(ids, {"t-idle-ok", "t-imm-ok"})


class TestStandaloneIdleCompact(unittest.TestCase):
    def test_native_store_candidate_filtering(self):
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / "antigravity-cli"
            (app_root / "annotations").mkdir(parents=True)
            con = sqlite3.connect(":memory:")
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT, step_count INTEGER, last_modified_time TEXT,
                    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
                    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER
                )
                """
            )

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
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        self.assertEqual(mod.DEFAULT_APP_DATA_DIR, "antigravity-cli")
        self.assertEqual(
            mod.parse_app_data_dirs(" antigravity , antigravity-cli , antigravity , "),
            ["antigravity", "antigravity-cli"],
        )
        self.assertEqual(mod.parse_app_data_dirs(""), [])

    def test_main_multi_app_data_dirs_and_state_key_compat(self):
        from unittest import mock

        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            now = time.time()
            iso_20m = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 1200))

            def make_app_db(app_dir: str, cid: str, steps: int):
                app_root = gemini_dir / app_dir
                (app_root / "annotations").mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(app_root / "conversation_summaries.db")
                con.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT, step_count INTEGER, last_modified_time TEXT,
                        workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
                        nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER
                    )
                    """
                )
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, '', 0, 0, 0)",
                    (cid, f"Title {cid}", steps, iso_20m, '["file:///tmp"]', "CASCADE_RUN_STATUS_IDLE"),
                )
                con.commit()
                con.close()
                log_dir = app_root / "brain" / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                tp = log_dir / "transcript.jsonl"
                tp.write_text(
                    "\n".join([
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}),
                        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 170000}),
                    ]) + "\n"
                )
                os.utime(tp, (now - 1200, now - 1200))

            make_app_db("antigravity", "c-one", 10)
            make_app_db("antigravity-cli", "c-legacy", 12)
            state_dir.mkdir(parents=True)
            # Legacy key without app_dir prefix must still be recognized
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
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        example_file = REPO / "examples" / "agy-compact-instructions.txt"
        self.assertTrue(example_file.is_file())
        example_text = example_file.read_text(encoding="utf-8")
        self.assertTrue(example_text.startswith("压缩对话时，按下面的规则写摘要。\n"))
        self.assertIn("7. 语言：摘要用中文。代码、命令、路径、报错信息保留原文。", example_text)
        self.assertTrue(example_text.endswith("\n"))

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            cfg_dir = gemini_dir / "config"
            cfg_dir.mkdir(parents=True)
            default_file = cfg_dir / "agy-compact-instructions.txt"
            custom_file = base / "custom.txt"
            custom_file.write_text("  from file\nline2  \n", encoding="utf-8")

            # No default file, no CLI args -> None
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, None, None))

            # Default file exists -> auto-read
            default_file.write_text("from default\n", encoding="utf-8")
            self.assertEqual(mod.resolve_compact_instructions(gemini_dir, None, None), "from default")

            # --instructions overrides default file
            self.assertEqual(mod.resolve_compact_instructions(gemini_dir, "from cli", None), "from cli")

            # --instructions-file overrides --instructions and default file
            self.assertEqual(
                mod.resolve_compact_instructions(gemini_dir, "from cli", str(custom_file)),
                "from file\nline2",
            )

            # Explicit empty string or missing file degrades gracefully to None
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "", None))
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "from cli", ""))
            self.assertIsNone(mod.resolve_compact_instructions(gemini_dir, "from cli", str(base / "nope.txt")))

    def test_build_compact_prompt_multiline_detection_and_acp_send(self):
        from unittest import mock

        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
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

            # Verify run_acp_compact sends custom prompt_text over JSON-RPC stdio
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
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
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
                    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER
                )
                """
            )
            now = time.time()

            def add(cid, idle_s, tokens, last_step=3):
                mod_ts = now - idle_s
                mod_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(mod_ts))
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, 10, ?, '[\"file:///tmp\"]', 'CASCADE_RUN_STATUS_IDLE', '', 0, 0, 0)",
                    (cid, cid, mod_iso),
                )
                log_dir = app_root / "brain" / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                tp = log_dir / "transcript.jsonl"
                tp.write_text(
                    "\n".join([
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}),
                        json.dumps({"step_index": last_step, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": tokens}),
                    ]) + "\n"
                )
                os.utime(tp, (mod_ts, mod_ts))

            add("c-hard", 20, 700000, last_step=3)
            add("c-imm-wait", 120, 450000, last_step=3)
            add("c-imm-ready", 250, 450000, last_step=3)
            add("c-advanced", 250, 450000, last_step=5)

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
                hard_tokens=650000,
                immediate_delay_sec=240,
            )
            self.assertEqual({c["conversationId"] for c in cands}, {"c-hard", "c-imm-ready", "c-advanced"})

            # expected_step skips conversation that advanced past step 3
            cands_adv = mod.fetch_candidates(
                con,
                app_root=app_root,
                min_tokens=150000,
                immediate_tokens=400000,
                min_idle_sec=900,
                max_idle_sec=3600,
                now_ts=now,
                only_conv="c-advanced",
                verbose=False,
                expected_step=3,
            )
            self.assertEqual(cands_adv, [])

            # expected_step allows conversation still at step 3
            cands_same = mod.fetch_candidates(
                con,
                app_root=app_root,
                min_tokens=150000,
                immediate_tokens=400000,
                min_idle_sec=900,
                max_idle_sec=3600,
                now_ts=now,
                only_conv="c-imm-ready",
                verbose=False,
                expected_step=3,
            )
            self.assertEqual([c["conversationId"] for c in cands_same], ["c-imm-ready"])
            con.close()

    def test_stop_hook_hard_vs_immediate_delay_and_schedule_args(self):
        import io
        from unittest import mock

        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tp = base / "antigravity" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl"
            tp.parent.mkdir(parents=True)

            def write_tokens(tok, step=7):
                tp.write_text(
                    "\n".join([
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}),
                        json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": tok}),
                    ]) + "\n"
                )

            payload = json.dumps({
                "conversationId": "c1",
                "lastUserInput": "please continue",
                "transcriptPath": str(tp),
            })

            # Hard threshold -> 3s delay with min_tokens=hard_tokens
            write_tokens(700000, step=7)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(
                    400000, base, "antigravity",
                    hard_tokens=650000, immediate_delay_sec=240, instructions_file="/x/inst.txt",
                )
            sched.assert_called_once()
            _, kwargs = sched.call_args
            args = sched.call_args.args
            self.assertEqual(kwargs.get("min_tokens", args[1] if len(args) > 1 else None), 650000)
            self.assertEqual(kwargs.get("delay_sec"), 3)
            self.assertEqual(kwargs.get("expected_step"), 7)
            self.assertEqual(kwargs.get("instructions_file"), "/x/inst.txt")

            # Immediate threshold (below hard) -> 240s delay with min_tokens=immediate_tokens
            write_tokens(450000, step=9)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(
                    400000, base, "antigravity",
                    hard_tokens=650000, immediate_delay_sec=240, instructions_file="/x/inst.txt",
                )
            sched.assert_called_once()
            _, kwargs = sched.call_args
            args = sched.call_args.args
            self.assertEqual(kwargs.get("min_tokens", args[1] if len(args) > 1 else None), 400000)
            self.assertEqual(kwargs.get("delay_sec"), 240)
            self.assertEqual(kwargs.get("expected_step"), 9)

            # Multiline /compact in lastUserInput -> does not schedule
            compact_payload = json.dumps({
                "conversationId": "c1",
                "lastUserInput": "/compact\n1. 任务",
                "transcriptPath": str(tp),
            })
            with mock.patch.object(sys, "stdin", io.StringIO(compact_payload)), \
                 mock.patch.object(mod, "schedule_delayed_compact") as sched:
                mod.handle_stop_hook(400000, base, "antigravity", hard_tokens=650000, immediate_delay_sec=240)
            sched.assert_not_called()

            # Verify schedule_delayed_compact passes --expected-step, --instructions-file, and delay
            with mock.patch.object(mod.shutil, "which", return_value=None), \
                 mock.patch.object(mod.subprocess, "Popen") as popen:
                mod.schedule_delayed_compact(
                    "c1", 400000, base, "antigravity",
                    delay_sec=240, expected_step=9, instructions_file="/x/inst.txt",
                )
            cmd = popen.call_args.args[0]
            self.assertIn("time.sleep(240)", cmd[2])
            self.assertIn("--expected-step", cmd)
            self.assertIn("9", cmd)
            self.assertIn("--instructions-file", cmd)
            self.assertIn("/x/inst.txt", cmd)

    def test_battle_id_active_write_guard_and_checkpoint_circuit_breaker(self):
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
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
                    # Mix with/without spaces to ensure both formats are counted
                    if i % 2 == 0:
                        lines.append(json.dumps({"step_index": i, "type": "CHECKPOINT", "content": "# cp"}))
                    else:
                        lines.append(json.dumps({"step_index": i, "type": "CHECKPOINT", "content": "# cp"}, separators=(",", ":")))
                if pad_before_tail:
                    # Push checkpoints beyond the last 256 KB window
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
                con,
                app_root=app_root,
                min_tokens=150000,
                immediate_tokens=400000,
                min_idle_sec=900,
                max_idle_sec=3600,
                now_ts=now,
                only_conv=None,
                verbose=False,
                max_checkpoints=3,
                active_write_guard_sec=15,
            )
            self.assertEqual({c["conversationId"] for c in cands}, {"c-ok"})

            # only_conv bypasses active_write_guard_sec and max_checkpoints
            cands_only_recent = mod.fetch_candidates(
                con,
                app_root=app_root,
                min_tokens=150000,
                immediate_tokens=400000,
                min_idle_sec=900,
                max_idle_sec=3600,
                now_ts=now,
                only_conv="c-recent",
                verbose=False,
                max_checkpoints=3,
                active_write_guard_sec=15,
            )
            self.assertEqual([c["conversationId"] for c in cands_only_recent], ["c-recent"])
            con.close()

    def test_should_skip_from_state_retries_and_cooldown(self):
        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        now = 10000.0
        self.assertEqual(mod.should_skip_from_state(None, 10, now, 2, 600), (False, ""))
        self.assertEqual(
            mod.should_skip_from_state({"stepCount": 9, "status": "ok"}, 10, now, 2, 600),
            (False, ""),
        )
        self.assertEqual(
            mod.should_skip_from_state({"stepCount": 10, "status": "ok"}, 10, now, 2, 600),
            (True, "already ok at step 10"),
        )
        self.assertEqual(
            mod.should_skip_from_state({"stepCount": 10, "status": "started"}, 10, now, 2, 600),
            (True, "already started at step 10"),
        )
        # Error within cooldown -> skip
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "error", "retryCount": 0, "finishedAt": now - 100},
                10, now, 2, 600,
            ),
            (True, "retry cooldown"),
        )
        # Error past cooldown and below max_retries -> allow retry
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "error", "retryCount": 0, "finishedAt": now - 700},
                10, now, 2, 600,
            ),
            (False, ""),
        )
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "warn_no_checkpoint", "retryCount": 1, "finishedAt": now - 700},
                10, now, 2, 600,
            ),
            (False, ""),
        )
        # Retry limit reached -> skip
        self.assertEqual(
            mod.should_skip_from_state(
                {"stepCount": 10, "status": "error", "retryCount": 2, "finishedAt": now - 700},
                10, now, 2, 600,
            ),
            (True, "retry limit reached"),
        )

    def test_main_retry_count_increment_and_reset(self):
        from unittest import mock

        mod = load_module("agy_idle_compact", BIN_AGY_COMPACT)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gemini_dir = base / "gemini"
            state_dir = base / "state"
            state_file = state_dir / "state.json"
            lock_file = state_dir / "lock"
            app_root = gemini_dir / "antigravity"
            (app_root / "annotations").mkdir(parents=True)
            now = time.time()
            iso_20m = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(now - 1200))

            db_path = app_root / "conversation_summaries.db"
            con = sqlite3.connect(db_path)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT, step_count INTEGER, last_modified_time TEXT,
                    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
                    nesting_depth INTEGER, not_fully_idle INTEGER, killed INTEGER
                )
                """
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES ('c1', 'Retry Me', 10, ?, '[\"file:///tmp\"]', 'CASCADE_RUN_STATUS_IDLE', '', 0, 0, 0)",
                (iso_20m,),
            )
            con.commit()
            con.close()

            log_dir = app_root / "brain" / "c1" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            tp = log_dir / "transcript.jsonl"
            tp.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 200000}),
                ]) + "\n"
            )
            os.utime(tp, (now - 1200, now - 1200))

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

            # Immediately re-running within cooldown skips
            with mock.patch.object(mod, "STATE_DIR", state_dir), \
                 mock.patch.object(mod, "STATE_FILE", state_file), \
                 mock.patch.object(mod, "LOCK_FILE", lock_file), \
                 mock.patch.object(mod, "run_acp_compact", return_value=(False, "boom")) as run_mock, \
                 mock.patch.object(sys, "argv", argv):
                mod.main()
            self.assertEqual(run_mock.call_count, 0)

            # Advancing step_count resets retryCount to 0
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


class TestSyncInstances(unittest.TestCase):
    def test_sync_links_missing_without_clobbering(self):
        mod = load_module("sync_inst", BIN_SYNC)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            gcfg = base / "gemini-config"
            gcfg.mkdir()
            (gcfg / "GEMINI.md").write_text("# rules\n")
            (gcfg / "hooks.json").write_text("{}\n")
            (gcfg / "mcp_config.json").write_text("{}\n")

            providers = base / "providers"
            inst1 = providers / "hash1" / "config"
            inst2 = providers / "hash2" / "config"
            inst1.mkdir(parents=True)
            inst2.mkdir(parents=True)
            # inst1 already has a custom GEMINI.md file (must not be overwritten)
            (inst1 / "GEMINI.md").write_text("# custom\n")

            checked, created, skipped = mod.sync_instances(gcfg, providers)
            self.assertEqual(checked, 2)
            self.assertEqual(skipped, 1)
            self.assertEqual(created, 5)
            self.assertFalse((inst1 / "GEMINI.md").is_symlink())
            self.assertTrue((inst1 / "hooks.json").is_symlink())
            self.assertTrue((inst2 / "GEMINI.md").is_symlink())
            self.assertTrue((inst2 / "hooks.json").is_symlink())


class TestInstallerAndTemplates(unittest.TestCase):
    def test_launchd_template_is_valid_plist_when_rendered(self):
        import plistlib

        tmpl = (REPO / "launchd" / "com.antigravitykit.idle-compact.plist.tmpl").read_text(encoding="utf-8")
        rendered = (
            tmpl.replace("__LABEL__", "com.antigravitykit.idle-compact")
            .replace("__EXEC_PATH__", "/tmp/bin/agy-idle-compact")
            .replace("__HOME__", "/tmp/home")
            .replace("__ENV_ENTRIES__", "    <key>AGY_COMPACT_MIN_TOKENS</key>\n    <string>150000</string>")
        )
        parsed = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(parsed["Label"], "com.antigravitykit.idle-compact")
        self.assertEqual(parsed["StartInterval"], 120)
        self.assertEqual(parsed["EnvironmentVariables"]["AGY_COMPACT_MIN_TOKENS"], "150000")

    def test_install_status_and_uninstall_in_temp_home(self):
        with tempfile.TemporaryDirectory() as fake_home:
            env = os.environ.copy()
            env["HOME"] = fake_home
            subprocess.run(["bash", str(REPO / "install.sh"), "--no-scheduler"], env=env, check=True, capture_output=True)
            st = subprocess.run(["bash", str(REPO / "install.sh"), "--status"], env=env, text=True, check=True, capture_output=True)
            self.assertIn("[ok] agy-hook", st.stdout)
            self.assertIn("[ok] agy-idle-compact", st.stdout)
            self.assertIn("[ok] agy-superpowers", st.stdout)
            self.assertIn("[ok] Work Efficiently present", st.stdout)
            subprocess.run(["bash", str(REPO / "install.sh"), "--uninstall", "--no-scheduler"], env=env, check=True, capture_output=True)
            self.assertFalse((pathlib.Path(fake_home) / ".local/bin/agy-hook").exists())

    def test_standalone_install_writes_instructions_hook_and_preserves_custom(self):
        with tempfile.TemporaryDirectory() as fake_home:
            home_path = pathlib.Path(fake_home)
            env = os.environ.copy()
            env["HOME"] = fake_home

            # --dry-run must not create instructions file
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--standalone", "--no-scheduler", "--dry-run"],
                env=env,
                check=True,
                capture_output=True,
            )
            inst_path = home_path / ".gemini" / "config" / "agy-compact-instructions.txt"
            self.assertFalse(inst_path.exists())

            # Real install creates instructions file and updated Stop hook
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--standalone", "--no-scheduler"],
                env=env,
                check=True,
                capture_output=True,
            )
            self.assertTrue(inst_path.is_file())
            self.assertEqual(
                inst_path.read_text(encoding="utf-8"),
                (REPO / "examples" / "agy-compact-instructions.txt").read_text(encoding="utf-8"),
            )

            hooks = json.loads((home_path / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            stop_cmd = hooks["agy-high-context-compact"]["Stop"][0]["command"]
            self.assertEqual(
                stop_cmd,
                f"{fake_home}/.local/bin/agy-idle-compact --stop-hook --immediate-delay 240 --hard-tokens 650000",
            )

            st = subprocess.run(
                ["bash", str(REPO / "install.sh"), "--status"],
                env=env,
                text=True,
                check=True,
                capture_output=True,
            )
            self.assertIn("agy-compact-instructions.txt", st.stdout)
            self.assertIn("[ok]", st.stdout)

            # Re-install must preserve existing custom instructions file
            inst_path.write_text("custom instructions\n", encoding="utf-8")
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--standalone", "--no-scheduler"],
                env=env,
                check=True,
                capture_output=True,
            )
            self.assertEqual(inst_path.read_text(encoding="utf-8"), "custom instructions\n")

    def test_launchd_and_systemd_standalone_defaults(self):
        import plistlib

        svc = (REPO / "systemd" / "agy-idle-compact.service").read_text(encoding="utf-8")
        self.assertIn("Environment=AGY_APP_DATA_DIR=antigravity,antigravity-cli", svc)
        self.assertIn("Environment=AGY_COMPACT_IMMEDIATE_DELAY_SEC=240", svc)
        self.assertIn("Environment=AGY_COMPACT_HARD_TOKENS=650000", svc)
        self.assertIn("Environment=AGY_COMPACT_MAX_CHECKPOINTS=3", svc)
        self.assertNotIn("ConditionPathExists=%h/.gemini/antigravity-cli/conversation_summaries.db", svc)

        if sys.platform == "darwin":
            with tempfile.TemporaryDirectory() as fake_home:
                home_path = pathlib.Path(fake_home)
                fake_bin = home_path / "fakebin"
                fake_bin.mkdir()
                fake_launchctl = fake_bin / "launchctl"
                fake_launchctl.write_text("#!/bin/sh\nexit 0\n")
                fake_launchctl.chmod(0o755)
                env = os.environ.copy()
                env["HOME"] = fake_home
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                subprocess.run(
                    ["bash", str(REPO / "install.sh"), "--standalone", "--no-hooks", "--no-rules"],
                    env=env,
                    check=True,
                    capture_output=True,
                )
                plist_path = home_path / "Library" / "LaunchAgents" / "com.antigravitykit.idle-compact.plist"
                parsed = plistlib.loads(plist_path.read_bytes())
                ev = parsed["EnvironmentVariables"]
                self.assertEqual(ev["AGY_APP_DATA_DIR"], "antigravity,antigravity-cli")
                self.assertEqual(ev["AGY_COMPACT_MIN_TOKENS"], "150000")
                self.assertEqual(ev["AGY_COMPACT_IMMEDIATE_TOKENS"], "400000")
                self.assertEqual(ev["AGY_COMPACT_IMMEDIATE_DELAY_SEC"], "240")
                self.assertEqual(ev["AGY_COMPACT_HARD_TOKENS"], "650000")
                self.assertEqual(ev["AGY_COMPACT_MIN_IDLE_SEC"], "900")
                self.assertEqual(ev["AGY_COMPACT_MAX_IDLE_SEC"], "3600")
                self.assertEqual(ev["AGY_COMPACT_MAX_CHECKPOINTS"], "3")
                self.assertEqual(
                    ev["AGY_COMPACT_INSTRUCTIONS_FILE"],
                    f"{fake_home}/.gemini/config/agy-compact-instructions.txt",
                )


if __name__ == "__main__":
    unittest.main()
