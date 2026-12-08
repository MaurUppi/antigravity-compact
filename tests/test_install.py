import json
import os
import pathlib
import plistlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from xml.sax.saxutils import escape as xml_escape

REPO = pathlib.Path(__file__).resolve().parent.parent
EXPECTED_CLI_ARGS = [
    "--verbose",
    "--app-data-dir", "antigravity,antigravity-cli",
    "--min-tokens", "150000",
    "--immediate-tokens", "400000",
    "--immediate-delay", "240",
    "--hard-tokens", "650000",
    "--min-idle", "900",
    "--max-idle", "3600",
    "--max-checkpoints", "3",
]


class TestInstallAndTemplates(unittest.TestCase):
    def test_launchd_template_renders_cli_args_without_business_env(self):
        tmpl_path = REPO / "launchd" / "com.antigravitycompact.idle-compact.plist.tmpl"
        self.assertTrue(tmpl_path.is_file())
        tmpl = tmpl_path.read_text(encoding="utf-8")

        home = "/tmp/home & user"
        exec_path = f"{home}/.local/bin/agy-idle-compact"
        inst_file = f"{home}/.gemini/config/agy-compact-instructions.txt"
        label = "com.antigravitycompact.idle-compact"

        rendered = (
            tmpl.replace("__LABEL__", xml_escape(label))
            .replace("__EXEC_PATH__", xml_escape(exec_path))
            .replace("__HOME__", xml_escape(home))
            .replace("__INSTRUCTIONS_FILE__", xml_escape(inst_file))
        )
        parsed = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(parsed["Label"], label)
        self.assertEqual(parsed["StartInterval"], 120)
        self.assertEqual(
            parsed["ProgramArguments"],
            [exec_path, *EXPECTED_CLI_ARGS, "--instructions-file", inst_file],
        )
        self.assertEqual(list(parsed["EnvironmentVariables"].keys()), ["PATH"])
        self.assertEqual(parsed["StandardOutPath"], f"{home}/Library/Logs/{label}.log")
        self.assertEqual(parsed["StandardErrorPath"], f"{home}/Library/Logs/{label}.log")

    def test_systemd_service_uses_cli_args_without_env_vars(self):
        svc = (REPO / "systemd" / "agy-idle-compact.service").read_text(encoding="utf-8")
        expected_exec = (
            'ExecStart="%h/.local/bin/agy-idle-compact" '
            "--verbose --app-data-dir antigravity,antigravity-cli "
            "--min-tokens 150000 --immediate-tokens 400000 "
            "--immediate-delay 240 --hard-tokens 650000 "
            "--min-idle 900 --max-idle 3600 --max-checkpoints 3"
        )
        self.assertIn(expected_exec, svc)
        self.assertNotIn("Environment=", svc)

    def test_examples_hooks_json_contains_only_compact_stop_hook(self):
        hooks = json.loads((REPO / "examples" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(hooks.keys()), {"agy-high-context-compact"})
        stop_hooks = hooks["agy-high-context-compact"]["Stop"]
        self.assertEqual(len(stop_hooks), 1)
        self.assertEqual(
            stop_hooks[0]["command"],
            "~/.local/bin/agy-idle-compact --stop-hook --app-data-dir antigravity,antigravity-cli "
            "--immediate-tokens 400000 --immediate-delay 240 --hard-tokens 650000 --max-checkpoints 3",
        )

    def test_install_dry_run_status_and_uninstall_preserve_user_files(self):
        with tempfile.TemporaryDirectory() as fake_home:
            home_path = pathlib.Path(fake_home)
            cfg_dir = home_path / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            gemini_md = cfg_dir / "GEMINI.md"
            gemini_md.write_text("# user rules\n", encoding="utf-8")
            hooks_path = cfg_dir / "hooks.json"
            existing_hooks = {
                "other-plugin": {"Stop": [{"type": "command", "command": "echo keep", "timeout": 5}]}
            }
            hooks_path.write_text(json.dumps(existing_hooks, indent=2) + "\n", encoding="utf-8")

            env = os.environ.copy()
            env["HOME"] = fake_home

            # --dry-run must not modify files
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--dry-run", "--no-scheduler"],
                env=env, check=True, capture_output=True,
            )
            bin_path = home_path / ".local" / "bin" / "agy-idle-compact"
            report_bin_path = home_path / ".local" / "bin" / "agy-compact-report"
            inst_path = cfg_dir / "agy-compact-instructions.txt"
            self.assertFalse(bin_path.exists())
            self.assertFalse(report_bin_path.exists())
            self.assertFalse(inst_path.exists())
            self.assertEqual(json.loads(hooks_path.read_text(encoding="utf-8")), existing_hooks)

            # Real install
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--no-scheduler"],
                env=env, check=True, capture_output=True,
            )
            self.assertTrue(bin_path.is_file() and os.access(bin_path, os.X_OK))
            self.assertTrue(report_bin_path.is_file() and os.access(report_bin_path, os.X_OK))
            self.assertFalse((home_path / ".local" / "bin" / "agy-hook").exists())
            self.assertTrue(inst_path.is_file())
            self.assertEqual(
                inst_path.read_text(encoding="utf-8"),
                (REPO / "examples" / "agy-compact-instructions.txt").read_text(encoding="utf-8"),
            )
            self.assertEqual(gemini_md.read_text(encoding="utf-8"), "# user rules\n")
            self.assertTrue(list(cfg_dir.glob("hooks.json.bak-*")))

            hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertIn("other-plugin", hooks)
            self.assertNotIn("agy-superpowers", hooks)
            stop_cmd = hooks["agy-high-context-compact"]["Stop"][0]["command"]
            self.assertEqual(
                stop_cmd,
                f"{fake_home}/.local/bin/agy-idle-compact --stop-hook "
                "--app-data-dir antigravity,antigravity-cli --immediate-tokens 400000 "
                "--immediate-delay 240 --hard-tokens 650000 --max-checkpoints 3",
            )

            # --status output
            st = subprocess.run(
                ["bash", str(REPO / "install.sh"), "--status"],
                env=env, text=True, check=True, capture_output=True,
            )
            self.assertIn("antigravity-compact status (", st.stdout)
            self.assertIn("[ok] agy-idle-compact", st.stdout)
            self.assertIn("[ok] agy-compact-report", st.stdout)
            self.assertIn("[ok] agy-high-context-compact", st.stdout)
            self.assertIn("[ok] agy-compact-instructions.txt", st.stdout)
            for removed in ("agy-hook", "agy-superpowers", "Work Efficiently", "caveman-engine"):
                self.assertNotIn(removed, st.stdout)

            # Re-install preserves custom instructions
            inst_path.write_text("custom instructions\n", encoding="utf-8")
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--no-scheduler"],
                env=env, check=True, capture_output=True,
            )
            self.assertEqual(inst_path.read_text(encoding="utf-8"), "custom instructions\n")

            # --uninstall removes binary and compact hook, keeps custom instructions and other hooks
            subprocess.run(
                ["bash", str(REPO / "install.sh"), "--uninstall", "--no-scheduler"],
                env=env, check=True, capture_output=True,
            )
            self.assertFalse(bin_path.exists())
            self.assertFalse(report_bin_path.exists())
            self.assertEqual(inst_path.read_text(encoding="utf-8"), "custom instructions\n")
            self.assertEqual(gemini_md.read_text(encoding="utf-8"), "# user rules\n")
            hooks_after = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertNotIn("agy-high-context-compact", hooks_after)
            self.assertIn("other-plugin", hooks_after)

    def test_install_escapes_special_chars_and_uninstalls_legacy_launchd_plist(self):
        with tempfile.TemporaryDirectory() as tmp:
            home_path = pathlib.Path(tmp) / "home & space"
            home_path.mkdir()
            fake_bin = pathlib.Path(tmp) / "fakebin"
            fake_bin.mkdir()
            fake_launchctl = fake_bin / "launchctl"
            fake_launchctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_launchctl.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(home_path)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            flags = [] if sys.platform == "darwin" else ["--no-scheduler"]

            subprocess.run(
                ["bash", str(REPO / "install.sh"), *flags],
                env=env, check=True, capture_output=True,
            )

            hooks = json.loads((home_path / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            stop_cmd = hooks["agy-high-context-compact"]["Stop"][0]["command"]
            self.assertEqual(
                shlex.split(stop_cmd),
                [
                    str(home_path / ".local" / "bin" / "agy-idle-compact"),
                    "--stop-hook",
                    "--app-data-dir", "antigravity,antigravity-cli",
                    "--immediate-tokens", "400000",
                    "--immediate-delay", "240",
                    "--hard-tokens", "650000",
                    "--max-checkpoints", "3",
                ],
            )

            if sys.platform == "darwin":
                launch_dir = home_path / "Library" / "LaunchAgents"
                plist_path = launch_dir / "com.antigravitycompact.idle-compact.plist"
                parsed = plistlib.loads(plist_path.read_bytes())
                self.assertEqual(parsed["Label"], "com.antigravitycompact.idle-compact")
                self.assertEqual(
                    parsed["ProgramArguments"],
                    [
                        str(home_path / ".local" / "bin" / "agy-idle-compact"),
                        *EXPECTED_CLI_ARGS,
                        "--instructions-file",
                        str(home_path / ".gemini" / "config" / "agy-compact-instructions.txt"),
                    ],
                )
                self.assertEqual(list(parsed["EnvironmentVariables"].keys()), ["PATH"])

                # Legacy plist should also be cleaned up by --uninstall
                legacy_plist = launch_dir / "com.antigravitykit.idle-compact.plist"
                legacy_plist.write_text("<plist/>", encoding="utf-8")
                subprocess.run(
                    ["bash", str(REPO / "install.sh"), "--uninstall"],
                    env=env, check=True, capture_output=True,
                )
                self.assertFalse(plist_path.exists())
                self.assertFalse(legacy_plist.exists())

    def test_install_rejects_removed_legacy_flags(self):
        for flag in ("--with-t3", "--standalone", "--no-rules"):
            res = subprocess.run(
                ["bash", str(REPO / "install.sh"), flag],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 2, msg=f"expected exit 2 for {flag}")

    def test_install_handles_corrupt_hooks_and_upgrades_legacy_plist(self):
        with tempfile.TemporaryDirectory() as fake_home:
            home_path = pathlib.Path(fake_home)
            cfg_dir = home_path / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            hooks_path = cfg_dir / "hooks.json"
            hooks_path.write_text("{bad json", encoding="utf-8")
            env = os.environ.copy()
            env["HOME"] = fake_home

            res = subprocess.run(
                ["bash", str(REPO / "install.sh"), "--no-scheduler"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("invalid JSON", res.stderr)
            self.assertEqual(list(cfg_dir.glob("hooks.json.bak-*")), [])

            un = subprocess.run(
                ["bash", str(REPO / "install.sh"), "--uninstall", "--no-scheduler"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(un.returncode, 0, msg=un.stderr)
            self.assertIn("warning: skipping unreadable", un.stderr)


if __name__ == "__main__":
    unittest.main()
