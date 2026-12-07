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

    def test_install_escapes_special_chars_in_plist_and_hooks(self):
        import plistlib
        import shlex

        with tempfile.TemporaryDirectory() as tmp:
            home_path = pathlib.Path(tmp) / "home & space"
            home_path.mkdir()
            fake_bin = pathlib.Path(tmp) / "fakebin"
            fake_bin.mkdir()
            fake_launchctl = fake_bin / "launchctl"
            fake_launchctl.write_text("#!/bin/sh\nexit 0\n")
            fake_launchctl.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(home_path)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            flags = ["--standalone", "--no-rules"]
            if sys.platform != "darwin":
                flags.append("--no-scheduler")

            subprocess.run(
                ["bash", str(REPO / "install.sh"), *flags],
                env=env,
                check=True,
                capture_output=True,
            )

            hooks = json.loads((home_path / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            stop_cmd = hooks["agy-high-context-compact"]["Stop"][0]["command"]
            self.assertEqual(
                shlex.split(stop_cmd),
                [
                    str(home_path / ".local" / "bin" / "agy-idle-compact"),
                    "--stop-hook",
                    "--immediate-delay",
                    "240",
                    "--hard-tokens",
                    "650000",
                ],
            )
            ss_cmd = hooks["agy-superpowers"]["SessionStart"][0]["command"]
            self.assertEqual(
                shlex.split(ss_cmd),
                [str(home_path / ".local" / "bin" / "agy-hook"), "session-start"],
            )

            if sys.platform == "darwin":
                plist_path = home_path / "Library" / "LaunchAgents" / "com.antigravitykit.idle-compact.plist"
                parsed = plistlib.loads(plist_path.read_bytes())
                self.assertEqual(
                    parsed["ProgramArguments"][0],
                    str(home_path / ".local" / "bin" / "agy-idle-compact"),
                )
                self.assertEqual(
                    parsed["EnvironmentVariables"]["AGY_COMPACT_INSTRUCTIONS_FILE"],
                    str(home_path / ".gemini" / "config" / "agy-compact-instructions.txt"),
                )


if __name__ == "__main__":
    unittest.main()
