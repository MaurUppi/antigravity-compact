#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
LAUNCHD_DIR="${HOME}/Library/LaunchAgents"
LAUNCHD_LABEL="com.antigravitykit.idle-compact"
LAUNCHD_PLIST="${LAUNCHD_DIR}/${LAUNCHD_LABEL}.plist"
GEMINI_CONFIG="${HOME}/.gemini/config"
HOOKS_FILE="${GEMINI_CONFIG}/hooks.json"
RULES_FILE="${GEMINI_CONFIG}/GEMINI.md"
T3_USERDATA="${HOME}/.t3/userdata"
OS_NAME="$(uname -s)"

DRY_RUN=0
UNINSTALL=0
STATUS=0
NO_SCHEDULER=0
NO_HOOKS=0
NO_RULES=0
T3_MODE="auto" # auto | standalone | with-t3

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --status|--check) STATUS=1 ;;
    --no-systemd|--no-scheduler) NO_SCHEDULER=1 ;;
    --no-hooks) NO_HOOKS=1 ;;
    --no-rules) NO_RULES=1 ;;
    --standalone|--core-only) T3_MODE="standalone" ;;
    --with-t3) T3_MODE="with-t3" ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --status        Check installed scripts, hooks, rules, caveman, scheduler, and T3 sync
  --dry-run       Print planned actions without changing files
  --standalone    Install standalone Antigravity backend (agy-idle-compact, no T3)
  --with-t3       Force T3 Code backend (t3-antigravity-idle-compact + instance sync)
  --no-scheduler  Skip systemd (Linux) / launchd (macOS) timer setup (alias: --no-systemd)
  --no-hooks      Skip merging entries into ~/.gemini/config/hooks.json
  --no-rules      Skip appending the Work Efficiently block to ~/.gemini/config/GEMINI.md
  --uninstall     Remove installed scripts, scheduler units, and hook entries
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

if [ "$STATUS" -eq 1 ]; then
  echo "antigravity-kit status (${OS_NAME})"
  echo ""
  echo "Binaries (${BIN_DIR}):"
  for b in agy-hook agy-idle-compact t3-antigravity-idle-compact t3-antigravity-sync-instances; do
    if [ -x "${BIN_DIR}/${b}" ]; then
      echo "  [ok] ${b}"
    else
      echo "  [--] ${b} (not installed)"
    fi
  done

  echo ""
  echo "Hooks (${HOOKS_FILE}):"
  if [ -f "$HOOKS_FILE" ]; then
    python3 - "$HOOKS_FILE" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
try:
    data = json.loads(p.read_text(encoding="utf-8"))
except Exception as exc:
    print(f"  [ERR] invalid JSON: {exc}")
    sys.exit(1)
for k in ("agy-superpowers", "agy-high-context-compact", "t3-high-context-compact"):
    mark = "ok" if k in data else "--"
    print(f"  [{mark}] {k}")
PY
  else
    echo "  [--] hooks.json not found"
  fi

  echo ""
  echo "Rules (${RULES_FILE}):"
  if [ -f "$RULES_FILE" ] && grep -q "## Work Efficiently" "$RULES_FILE"; then
    echo "  [ok] Work Efficiently present"
  else
    echo "  [--] Work Efficiently not found"
  fi

  echo ""
  echo "Compact instructions (${GEMINI_CONFIG}/agy-compact-instructions.txt):"
  if [ -f "${GEMINI_CONFIG}/agy-compact-instructions.txt" ]; then
    echo "  [ok] agy-compact-instructions.txt present"
  else
    echo "  [--] agy-compact-instructions.txt not found"
  fi

  echo ""
  echo "Optional shell compression (caveman-engine):"
  if [ -x "${HOME}/.caveman/bin/caveman-engine" ] || command -v caveman-engine >/dev/null 2>&1; then
    echo "  [ok] caveman-engine detected"
  else
    echo "  [--] not installed (compression stays cleanly off)"
  fi

  echo ""
  echo "Scheduler:"
  if [ "$OS_NAME" = "Darwin" ]; then
    if [ -f "$LAUNCHD_PLIST" ]; then
      loaded="$(launchctl list 2>/dev/null | grep -c "$LAUNCHD_LABEL" || true)"
      echo "  [ok] launchd plist installed (loaded=${loaded})"
    else
      echo "  [--] launchd plist not installed"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    for unit in t3-antigravity-idle-compact.timer agy-idle-compact.timer; do
      state="$(systemctl --user is-active "$unit" 2>/dev/null || true)"
      if [ "$state" = "active" ]; then
        echo "  [ok] ${unit} (active)"
      elif [ -f "${SYSTEMD_DIR}/${unit}" ]; then
        echo "  [!!] ${unit} (${state:-inactive})"
      fi
    done
  else
    echo "  [--] no systemd/launchd detected"
  fi

  if [ -d "${T3_USERDATA}/providers/antigravity" ]; then
    echo ""
    echo "T3 Code Antigravity instances:"
    python3 - "${T3_USERDATA}/providers/antigravity" "$GEMINI_CONFIG" <<'PY'
import os, pathlib, sys
root = pathlib.Path(sys.argv[1])
gcfg = pathlib.Path(sys.argv[2])
insts = [d for d in sorted(root.iterdir()) if d.is_dir() and (d / "config").is_dir()]
print(f"  found {len(insts)} instance(s)")
for inst in insts:
    missing = []
    for name in ("GEMINI.md", "hooks.json", "mcp_config.json", "skills"):
        if (gcfg / name).exists() and not os.path.lexists(inst / "config" / name):
            missing.append(name)
    if missing:
        print(f"  [!!] {inst.name[:12]} missing: {', '.join(missing)}")
    else:
        print(f"  [ok] {inst.name[:12]} synced")
PY
  fi
  exit 0
fi

if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$NO_SCHEDULER" -eq 0 ]; then
    if [ "$OS_NAME" = "Darwin" ]; then
      if [ -f "$LAUNCHD_PLIST" ]; then
        run launchctl bootout "gui/$(id -u)" "$LAUNCHD_PLIST" 2>/dev/null || true
        run rm -f "$LAUNCHD_PLIST"
      fi
    elif command -v systemctl >/dev/null 2>&1; then
      run systemctl --user disable --now t3-antigravity-idle-compact.timer 2>/dev/null || true
      run systemctl --user disable --now agy-idle-compact.timer 2>/dev/null || true
    fi
  fi
  for f in \
    "${SYSTEMD_DIR}/t3-antigravity-idle-compact.service" \
    "${SYSTEMD_DIR}/t3-antigravity-idle-compact.timer" \
    "${SYSTEMD_DIR}/agy-idle-compact.service" \
    "${SYSTEMD_DIR}/agy-idle-compact.timer" \
    "${BIN_DIR}/agy-hook" \
    "${BIN_DIR}/agy-idle-compact" \
    "${BIN_DIR}/t3-antigravity-idle-compact" \
    "${BIN_DIR}/t3-antigravity-sync-instances"; do
    if [ -e "$f" ] || [ -L "$f" ]; then
      run rm -f "$f"
    fi
  done
  if [ -f "$HOOKS_FILE" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] remove antigravity-kit entries from ${HOOKS_FILE}"
    else
      python3 - "$HOOKS_FILE" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
data = json.loads(p.read_text(encoding="utf-8"))
changed = False
for k in ("agy-superpowers", "agy-high-context-compact", "t3-high-context-compact"):
    if k in data:
        del data[k]
        changed = True
if changed:
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"updated {p}")
PY
    fi
  fi
  if [ "$NO_SCHEDULER" -eq 0 ] && [ "$OS_NAME" != "Darwin" ] && command -v systemctl >/dev/null 2>&1; then
    run systemctl --user daemon-reload 2>/dev/null || true
  fi
  echo "Uninstall complete."
  exit 0
fi

WITH_T3=0
if [ "$T3_MODE" = "with-t3" ]; then
  WITH_T3=1
elif [ "$T3_MODE" = "auto" ]; then
  if [ -f "${T3_USERDATA}/statev2.sqlite" ] || [ -d "${T3_USERDATA}/providers/antigravity" ]; then
    WITH_T3=1
  fi
fi

if [ "$WITH_T3" -eq 1 ]; then
  echo "Mode: Antigravity + T3 Code backend"
else
  echo "Mode: Standalone Antigravity backend (native store + agy acp)"
fi

run mkdir -p "$BIN_DIR"
run install -m 0755 "${REPO_DIR}/bin/agy-hook" "${BIN_DIR}/agy-hook"

if [ "$WITH_T3" -eq 1 ]; then
  run install -m 0755 "${REPO_DIR}/bin/t3-antigravity-idle-compact" "${BIN_DIR}/t3-antigravity-idle-compact"
  run install -m 0755 "${REPO_DIR}/bin/t3-antigravity-sync-instances" "${BIN_DIR}/t3-antigravity-sync-instances"
else
  run install -m 0755 "${REPO_DIR}/bin/agy-idle-compact" "${BIN_DIR}/agy-idle-compact"
  run mkdir -p "$GEMINI_CONFIG"
  if [ ! -f "${GEMINI_CONFIG}/agy-compact-instructions.txt" ]; then
    run cp "${REPO_DIR}/examples/agy-compact-instructions.txt" "${GEMINI_CONFIG}/agy-compact-instructions.txt"
  fi
fi

if [ "$NO_HOOKS" -eq 0 ]; then
  run mkdir -p "$GEMINI_CONFIG"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] merge hooks into ${HOOKS_FILE} (with_t3=${WITH_T3})"
  else
    python3 - "$HOOKS_FILE" "$BIN_DIR" "$WITH_T3" <<'PY'
import json, pathlib, shlex, shutil, sys, time

hooks_path = pathlib.Path(sys.argv[1])
bin_dir = pathlib.Path(sys.argv[2])
with_t3 = sys.argv[3] == "1"

if hooks_path.is_file():
    backup = hooks_path.with_name(f"hooks.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(hooks_path, backup)
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
else:
    data = {}

hook_bin = shlex.quote(str(bin_dir / "agy-hook"))
data["agy-superpowers"] = {
    "SessionStart": [
        {
            "type": "command",
            "command": f"{hook_bin} session-start",
            "timeout": 5,
        }
    ],
    "PreToolUse": [
        {
            "matcher": "run_command",
            "hooks": [
                {
                    "type": "command",
                    "command": f"{hook_bin} pre-tool",
                    "timeout": 5,
                }
            ],
        }
    ],
}

if with_t3:
    data.pop("agy-high-context-compact", None)
    t3_bin = shlex.quote(str(bin_dir / "t3-antigravity-idle-compact"))
    data["t3-high-context-compact"] = {
        "Stop": [
            {
                "type": "command",
                "command": f"{t3_bin} --stop-hook",
                "timeout": 5,
            }
        ]
    }
else:
    data.pop("t3-high-context-compact", None)
    agy_bin = shlex.quote(str(bin_dir / "agy-idle-compact"))
    data["agy-high-context-compact"] = {
        "Stop": [
            {
                "type": "command",
                "command": f"{agy_bin} --stop-hook --immediate-delay 240 --hard-tokens 650000",
                "timeout": 5,
            }
        ]
    }

hooks_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print(f"updated {hooks_path}")
PY
  fi
fi

if [ "$NO_RULES" -eq 0 ]; then
  run mkdir -p "$GEMINI_CONFIG"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] ensure Work Efficiently rule is present in ${RULES_FILE}"
  else
    python3 - "$RULES_FILE" "${REPO_DIR}/examples/GEMINI.md" <<'PY'
import pathlib, sys

rules_path = pathlib.Path(sys.argv[1])
snippet = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8").strip()

if rules_path.exists():
    existing = rules_path.read_text(encoding="utf-8")
    if "## Work Efficiently" in existing:
        print(f"kept {rules_path} (Work Efficiently already present)")
    else:
        sep = "\n\n" if existing.strip() else ""
        target = rules_path.resolve() if rules_path.is_symlink() else rules_path
        target.write_text(existing.rstrip() + sep + snippet + "\n", encoding="utf-8")
        print(f"appended Work Efficiently to {rules_path}")
else:
    rules_path.write_text(snippet + "\n", encoding="utf-8")
    print(f"created {rules_path}")
PY
  fi
fi

if [ "$NO_SCHEDULER" -eq 0 ]; then
  if [ "$OS_NAME" = "Darwin" ]; then
    run mkdir -p "$LAUNCHD_DIR" "${HOME}/Library/Logs"
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] render and load launchd agent ${LAUNCHD_PLIST} (with_t3=${WITH_T3})"
    else
      python3 - "${REPO_DIR}/launchd/com.antigravitykit.idle-compact.plist.tmpl" "$LAUNCHD_PLIST" "$LAUNCHD_LABEL" "$BIN_DIR" "$HOME" "$WITH_T3" "$GEMINI_CONFIG" <<'PY'
import pathlib, sys
from xml.sax.saxutils import escape as xml_escape

tmpl_path, out_path, label, bin_dir, home, with_t3, gemini_config = sys.argv[1:]
tmpl = pathlib.Path(tmpl_path).read_text(encoding="utf-8")
if with_t3 == "1":
    exec_path = f"{bin_dir}/t3-antigravity-idle-compact"
    envs = [
        ("IDLE_COMPACT_MIN_TOKENS", "150000"),
        ("IDLE_COMPACT_IMMEDIATE_TOKENS", "400000"),
        ("IDLE_COMPACT_MIN_IDLE_SEC", "900"),
    ]
else:
    exec_path = f"{bin_dir}/agy-idle-compact"
    envs = [
        ("AGY_APP_DATA_DIR", "antigravity,antigravity-cli"),
        ("AGY_COMPACT_MIN_TOKENS", "150000"),
        ("AGY_COMPACT_IMMEDIATE_TOKENS", "400000"),
        ("AGY_COMPACT_IMMEDIATE_DELAY_SEC", "240"),
        ("AGY_COMPACT_HARD_TOKENS", "650000"),
        ("AGY_COMPACT_MIN_IDLE_SEC", "900"),
        ("AGY_COMPACT_MAX_IDLE_SEC", "3600"),
        ("AGY_COMPACT_MAX_CHECKPOINTS", "3"),
        ("AGY_COMPACT_INSTRUCTIONS_FILE", f"{gemini_config}/agy-compact-instructions.txt"),
    ]

env_xml = "\n".join(
    f"    <key>{xml_escape(k)}</key>\n    <string>{xml_escape(v)}</string>" for k, v in envs
)
rendered = (
    tmpl.replace("__LABEL__", xml_escape(label))
    .replace("__EXEC_PATH__", xml_escape(exec_path))
    .replace("__HOME__", xml_escape(home))
    .replace("__ENV_ENTRIES__", env_xml)
)
pathlib.Path(out_path).write_text(rendered, encoding="utf-8")
print(f"wrote {out_path}")
PY
      launchctl bootout "gui/$(id -u)" "$LAUNCHD_PLIST" 2>/dev/null || true
      launchctl bootstrap "gui/$(id -u)" "$LAUNCHD_PLIST"
      echo "loaded launchd agent ${LAUNCHD_LABEL}"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    run mkdir -p "$SYSTEMD_DIR"
    if [ "$WITH_T3" -eq 1 ]; then
      run install -m 0644 "${REPO_DIR}/systemd/t3-antigravity-idle-compact.service" "${SYSTEMD_DIR}/t3-antigravity-idle-compact.service"
      run install -m 0644 "${REPO_DIR}/systemd/t3-antigravity-idle-compact.timer" "${SYSTEMD_DIR}/t3-antigravity-idle-compact.timer"
      run systemctl --user daemon-reload
      run systemctl --user enable --now t3-antigravity-idle-compact.timer
    else
      run install -m 0644 "${REPO_DIR}/systemd/agy-idle-compact.service" "${SYSTEMD_DIR}/agy-idle-compact.service"
      run install -m 0644 "${REPO_DIR}/systemd/agy-idle-compact.timer" "${SYSTEMD_DIR}/agy-idle-compact.timer"
      run systemctl --user daemon-reload
      run systemctl --user enable --now agy-idle-compact.timer
    fi
  fi
fi

if [ "$WITH_T3" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    "${REPO_DIR}/bin/t3-antigravity-sync-instances" --dry-run
  else
    "${BIN_DIR}/t3-antigravity-sync-instances"
  fi
fi

echo "Install complete. Run './install.sh --status' to verify."
