#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
LAUNCHD_DIR="${HOME}/Library/LaunchAgents"
LAUNCHD_LABEL="com.antigravitycompact.idle-compact"
LAUNCHD_PLIST="${LAUNCHD_DIR}/${LAUNCHD_LABEL}.plist"
LEGACY_LAUNCHD_PLIST="${LAUNCHD_DIR}/com.antigravitykit.idle-compact.plist"
GEMINI_CONFIG="${HOME}/.gemini/config"
HOOKS_FILE="${GEMINI_CONFIG}/hooks.json"
INSTRUCTIONS_FILE="${GEMINI_CONFIG}/agy-compact-instructions.txt"
OS_NAME="$(uname -s)"

DRY_RUN=0
UNINSTALL=0
STATUS=0
NO_SCHEDULER=0
NO_HOOKS=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --status|--check) STATUS=1 ;;
    --no-scheduler|--no-systemd) NO_SCHEDULER=1 ;;
    --no-hooks) NO_HOOKS=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --status        Check installed script, Stop hook, instructions file, and scheduler
  --dry-run       Print planned actions without changing files
  --no-scheduler  Skip launchd (macOS) / systemd (Linux) timer setup (alias: --no-systemd)
  --no-hooks      Skip merging agy-high-context-compact into ~/.gemini/config/hooks.json
  --uninstall     Remove installed script, scheduler units, and Stop hook entry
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
  echo "antigravity-compact status (${OS_NAME})"
  echo ""
  echo "Binary (${BIN_DIR}):"
  for bin_name in agy-idle-compact agy-compact-report; do
    if [ -x "${BIN_DIR}/${bin_name}" ]; then
      echo "  [ok] ${bin_name}"
    else
      echo "  [--] ${bin_name} (not installed)"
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
mark = "ok" if isinstance(data, dict) and "agy-high-context-compact" in data else "--"
print(f"  [{mark}] agy-high-context-compact")
PY
  else
    echo "  [--] hooks.json not found"
  fi

  echo ""
  echo "Compact instructions (${INSTRUCTIONS_FILE}):"
  if [ -f "$INSTRUCTIONS_FILE" ]; then
    echo "  [ok] agy-compact-instructions.txt present"
  else
    echo "  [--] agy-compact-instructions.txt not found"
  fi

  echo ""
  echo "Scheduler:"
  if [ "$OS_NAME" = "Darwin" ]; then
    if [ -f "$LAUNCHD_PLIST" ]; then
      loaded="$(launchctl list 2>/dev/null | grep -Fc "$LAUNCHD_LABEL" || true)"
      echo "  [ok] launchd plist installed (loaded=${loaded})"
    else
      echo "  [--] launchd plist not installed"
    fi
    if [ -f "$LEGACY_LAUNCHD_PLIST" ]; then
      echo "  [!!] legacy plist present: ${LEGACY_LAUNCHD_PLIST} (run ./install.sh to clean up)"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    unit="agy-idle-compact.timer"
    state="$(systemctl --user is-active "$unit" 2>/dev/null || true)"
    if [ "$state" = "active" ]; then
      echo "  [ok] ${unit} (active)"
    elif [ -f "${SYSTEMD_DIR}/${unit}" ]; then
      echo "  [!!] ${unit} (${state:-inactive})"
    else
      echo "  [--] ${unit} (not installed)"
    fi
  else
    echo "  [--] no systemd/launchd detected"
  fi
  exit 0
fi

if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$NO_SCHEDULER" -eq 0 ]; then
    if [ "$OS_NAME" = "Darwin" ]; then
      for plist in "$LAUNCHD_PLIST" "$LEGACY_LAUNCHD_PLIST"; do
        if [ -f "$plist" ]; then
          run launchctl bootout "gui/$(id -u)" "$plist" 2>/dev/null || true
        fi
      done
    elif command -v systemctl >/dev/null 2>&1; then
      run systemctl --user disable --now agy-idle-compact.timer 2>/dev/null || true
    fi
  fi
  for f in \
    "$LAUNCHD_PLIST" \
    "$LEGACY_LAUNCHD_PLIST" \
    "${SYSTEMD_DIR}/agy-idle-compact.service" \
    "${SYSTEMD_DIR}/agy-idle-compact.timer" \
    "${BIN_DIR}/agy-idle-compact" \
    "${BIN_DIR}/agy-compact-report"; do
    if [ -e "$f" ] || [ -L "$f" ]; then
      run rm -f "$f"
    fi
  done
  if [ -f "$HOOKS_FILE" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] remove agy-high-context-compact from ${HOOKS_FILE}"
    else
      python3 - "$HOOKS_FILE" <<'PY'
import json, os, pathlib, sys, tempfile
p = pathlib.Path(sys.argv[1])
try:
    raw = p.read_text(encoding="utf-8")
    data = json.loads(raw) if raw.strip() else {}
except Exception as exc:
    print(f"warning: skipping unreadable {p}: {exc}", file=sys.stderr)
    sys.exit(0)
if isinstance(data, dict) and "agy-high-context-compact" in data:
    del data["agy-high-context-compact"]
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".hooks.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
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

run mkdir -p "$BIN_DIR"
run install -m 0755 "${REPO_DIR}/bin/agy-idle-compact" "${BIN_DIR}/agy-idle-compact"
run install -m 0755 "${REPO_DIR}/bin/agy-compact-report" "${BIN_DIR}/agy-compact-report"

run mkdir -p "$GEMINI_CONFIG"
if [ ! -f "$INSTRUCTIONS_FILE" ]; then
  run cp "${REPO_DIR}/examples/agy-compact-instructions.txt" "$INSTRUCTIONS_FILE"
fi

if [ "$NO_HOOKS" -eq 0 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] merge agy-high-context-compact into ${HOOKS_FILE}"
  else
    python3 - "$HOOKS_FILE" "$BIN_DIR" <<'PY'
import json, os, pathlib, shlex, shutil, sys, tempfile, time

hooks_path = pathlib.Path(sys.argv[1])
bin_dir = pathlib.Path(sys.argv[2])

if hooks_path.is_file():
    try:
        raw = hooks_path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except Exception as exc:
        print(f"error: invalid JSON in {hooks_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict):
        print(f"error: {hooks_path} must contain a JSON object", file=sys.stderr)
        sys.exit(1)
    backup = hooks_path.with_name(f"hooks.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(hooks_path, backup)
else:
    data = {}

agy_bin = shlex.quote(str(bin_dir / "agy-idle-compact"))
data["agy-high-context-compact"] = {
    "Stop": [
        {
            "type": "command",
            "command": (
                f"{agy_bin} --stop-hook --app-data-dir antigravity,antigravity-cli "
                "--immediate-tokens 400000 --immediate-delay 240 --hard-tokens 650000 --max-checkpoints 3"
            ),
            "timeout": 5,
        }
    ]
}

fd, tmp_name = tempfile.mkstemp(dir=str(hooks_path.parent), prefix=".hooks.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_name, hooks_path)
except Exception:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    raise
print(f"updated {hooks_path}")
PY
  fi
fi

if [ "$NO_SCHEDULER" -eq 0 ]; then
  if [ "$OS_NAME" = "Darwin" ]; then
    run mkdir -p "$LAUNCHD_DIR" "${HOME}/Library/Logs"
    if [ "$DRY_RUN" -eq 1 ]; then
      if [ -f "$LEGACY_LAUNCHD_PLIST" ]; then
        echo "[dry-run] remove legacy launchd agent ${LEGACY_LAUNCHD_PLIST}"
      fi
      echo "[dry-run] render and load launchd agent ${LAUNCHD_PLIST}"
    else
      if [ -f "$LEGACY_LAUNCHD_PLIST" ]; then
        launchctl bootout "gui/$(id -u)" "$LEGACY_LAUNCHD_PLIST" 2>/dev/null || true
        rm -f "$LEGACY_LAUNCHD_PLIST"
        echo "removed legacy launchd agent ${LEGACY_LAUNCHD_PLIST}"
      fi
      launchctl bootout "gui/$(id -u)/${LAUNCHD_LABEL}" 2>/dev/null || launchctl bootout "gui/$(id -u)" "$LAUNCHD_PLIST" 2>/dev/null || true
      python3 - "${REPO_DIR}/launchd/com.antigravitycompact.idle-compact.plist.tmpl" "$LAUNCHD_PLIST" "$LAUNCHD_LABEL" "$BIN_DIR" "$HOME" "$INSTRUCTIONS_FILE" <<'PY'
import os, pathlib, sys, tempfile
from xml.sax.saxutils import escape as xml_escape

tmpl_path, out_path, label, bin_dir, home, inst_file = sys.argv[1:]
tmpl = pathlib.Path(tmpl_path).read_text(encoding="utf-8")
exec_path = f"{bin_dir}/agy-idle-compact"
rendered = (
    tmpl.replace("__LABEL__", xml_escape(label))
    .replace("__EXEC_PATH__", xml_escape(exec_path))
    .replace("__HOME__", xml_escape(home))
    .replace("__INSTRUCTIONS_FILE__", xml_escape(inst_file))
)
out = pathlib.Path(out_path)
fd, tmp_name = tempfile.mkstemp(dir=str(out.parent), prefix=".plist.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(rendered)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp_name, 0o644)
    os.replace(tmp_name, out)
except Exception:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    raise
print(f"wrote {out_path}")
PY
      launchctl bootstrap "gui/$(id -u)" "$LAUNCHD_PLIST"
      echo "loaded launchd agent ${LAUNCHD_LABEL}"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    run mkdir -p "$SYSTEMD_DIR"
    run install -m 0644 "${REPO_DIR}/systemd/agy-idle-compact.service" "${SYSTEMD_DIR}/agy-idle-compact.service"
    run install -m 0644 "${REPO_DIR}/systemd/agy-idle-compact.timer" "${SYSTEMD_DIR}/agy-idle-compact.timer"
    run systemctl --user daemon-reload
    run systemctl --user enable --now agy-idle-compact.timer
  fi
fi

echo "Install complete. Run './install.sh --status' to verify."
