# antigravity-compact

Multi-tier idle and high-context automatic compaction for standalone Antigravity (`agy` CLI, Antigravity 2.0, and Antigravity IDE), on macOS (`launchd`) and Linux (`systemd`).

Zero external dependencies (Python 3 stdlib + bash), zero shell environment variable setup, fail-open `Stop` hook, and no edits to `~/.gemini/config/GEMINI.md` or other plugins' hooks.

## What it does

`antigravity-compact` reads Antigravity's native local stores (`~/.gemini/<app_data_dir>/conversation_summaries.db`, `brain/<id>/.system_generated/logs/transcript.jsonl`, and `annotations/<id>.pbtxt`) and triggers native `SYSTEM CHECKPOINT` compaction via `agy acp --stdio` (`initialize` -> `session/load` -> `session/prompt "/compact ..."`).

### Three-tier compaction policy

| Tier | Default threshold | Trigger | Behavior |
| --- | --- | --- | --- |
| Idle compaction | `150,000` tokens (`--min-tokens`) | `launchd` / `systemd` every 2 min | Compacts top-level idle conversations after `900s–3600s` (15–60 min) of inactivity, staying ahead of Gemini's 200k long-context cost cliff. |
| High-context cache-aware delay | `400,000` tokens (`--immediate-tokens`) | `Stop` hook + scheduler | Waits `240s` (`--immediate-delay`) before compacting so warm Prompt Cache can expire naturally instead of forcing a cold re-prefill during active back-and-forth. If the conversation advances during the wait (`--expected-step`), compaction skips cleanly. |
| Hard ceiling | `650,000` tokens (`--hard-tokens`) | `Stop` hook + scheduler | Compacts after `3s` regardless of cache warmth to prevent quality degradation near the context limit. |

### Built-in safeguards

- **Multi-directory support**: scans `antigravity,antigravity-cli` by default (covering both Antigravity 2.0 desktop and `agy` CLI in one pass), with per-directory SQLite error isolation and `<app_data_dir>:<conversation_id>` state keys.
- **Custom compaction instructions**: installs a concise 7-rule `<summary>` instruction template to `~/.gemini/config/agy-compact-instructions.txt` (preserved across reinstalls and uninstalls). Follows the session's primary language (Chinese or English) while preserving code, commands, paths, commit SHAs, errors, Git/PR state, scratch paths, active background tasks, and explicit user authorizations verbatim.
- **Consecutive checkpoint circuit breaker**: stops automatic compaction once a conversation reaches `3` checkpoints (`--max-checkpoints`, `0` disables) across both scheduled runs and the `Stop` hook.
- **Retry backoff & crash recovery**: retries `error` or `warn_no_checkpoint` up to `2` times (`--max-retries`) after a `600s` cooldown (`--retry-cooldown`); stale `started` entries automatically recover after timeout.
- **Concurrency & scope guards**: skips non-idle conversations, subagents (`nesting_depth > 0`), arena battle branches (`battle_id != ''`), archived conversations, and transcripts modified within the last 15 seconds.

## Install

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -t .
./install.sh
./install.sh --status
```

Verify candidate selection without modifying any conversation, or review post-hoc compaction metrics:

```bash
~/.local/bin/agy-idle-compact --dry-run --verbose
~/.local/bin/agy-compact-report --days 7
```

## Post-hoc analysis (`agy-compact-report`)

`agy-compact-report` is a read-only analyzer installed alongside `agy-idle-compact`. It cross-references `state.json`, the scheduler log, and native `transcript_full.jsonl` / `transcript.jsonl` files to report:

- **Run health**: status counts (`ok` / `error` / `warn_no_checkpoint` / `started`), retries, duration, and log skip reasons.
- **Compaction savings**: `tokensBefore -> tokensAfter`, reduction percentage, and low-saving alerts (`after / before > 50%`).
- **Timing diagnostics**: premature compactions (user returns within `300s`), dormant compactions (no user follow-up after `24h`), and concrete tuning recommendations.
- **Instruction quality audit**: detects language drift (`zh->en` or `en->zh`), forbidden phrasing from rule 4, and `<summary>` size.

```bash
~/.local/bin/agy-compact-report --days 7
~/.local/bin/agy-compact-report --days 14 --json
~/.local/bin/agy-compact-report --cid <conversation_id>
```

| Report CLI flag | Default | Purpose |
| --- | --- | --- |
| `--days` | `7` | Lookback window in days (`0` includes all history) |
| `--cid` | *(unset)* | Inspect the latest `CHECKPOINT` and `<summary>` of a single conversation |
| `--json` | `false` | Emit structured JSON instead of human-readable text |
| `--app-data-dir` | `antigravity,antigravity-cli` | Comma-separated store dir(s) under `~/.gemini/` to include |
| `--gemini-dir` | `~/.gemini` | Root Gemini directory |
| `--state-file` | `~/.local/state/agy-idle-compact/state.json` | Path to compaction state ledger |
| `--log-file` | `~/Library/Logs/com.antigravitycompact.idle-compact.log` | Path to scheduler log file |
| `--premature-sec` | `300` | Classify a compaction as premature if the user replies within this many seconds |
| `--dormant-hours` | `24` | Classify a compaction as dormant if no user reply arrives after this many hours |
| `--low-saving-ratio` | `0.50` | Flag a compaction as low-saving when `tokensAfter / tokensBefore` exceeds this ratio |
| `--max-samples` | `10` | Maximum number of sample rows printed per alert category |

### Installer options

- `./install.sh --status` (alias: `--check`): inspect installed binaries (`agy-idle-compact`, `agy-compact-report`), `hooks.json` entry, instructions file, and `launchd` / `systemd` scheduler state.
- `./install.sh --dry-run`: preview all planned actions without modifying files.
- `./install.sh --no-scheduler` (alias: `--no-systemd`): skip `launchd` / `systemd` setup.
- `./install.sh --no-hooks`: skip merging `agy-high-context-compact` into `~/.gemini/config/hooks.json`.
- `./install.sh --uninstall`: remove installed binaries (`agy-idle-compact`, `agy-compact-report`), scheduler units (including legacy `com.antigravitykit.idle-compact` plist), and `agy-high-context-compact` from `hooks.json`. User-customized `~/.gemini/config/agy-compact-instructions.txt` is preserved.

## Configuration (CLI flags, no shell env required)

All defaults are passed directly via CLI flags in `launchd` (`~/Library/LaunchAgents/com.antigravitycompact.idle-compact.plist`), `systemd` (`~/.config/systemd/user/agy-idle-compact.service`), and `~/.gemini/config/hooks.json`. You do not need to export variables in your shell profile.

| CLI flag | Default | Purpose |
| --- | --- | --- |
| `--app-data-dir` | `antigravity,antigravity-cli` | Comma-separated store dir(s) under `~/.gemini/` (`antigravity`, `antigravity-cli`, `antigravity-ide`) |
| `--gemini-dir` | `~/.gemini` | Root Gemini directory |
| `--min-tokens` | `150000` | Token threshold for idle compaction |
| `--min-idle` | `900` | Minimum idle seconds before idle compaction |
| `--max-idle` | `3600` | Ignore conversations idle longer than this (`0` disables) |
| `--immediate-tokens` | `400000` | High-context compaction threshold (`0` disables) |
| `--immediate-delay` | `240` | Delay / idle wait in seconds before high-context compaction |
| `--hard-tokens` | `650000` | Hard ceiling for 3-second immediate compaction (`0` disables) |
| `--max-checkpoints` | `3` | Stop automatic compaction after this many checkpoints (`0` disables) |
| `--max-retries` | `2` | Max retries per step count after `error` or `warn_no_checkpoint` |
| `--retry-cooldown` | `600` | Cooldown seconds before retrying a failed compaction |
| `--instructions-file` | `~/.gemini/config/agy-compact-instructions.txt` | File containing custom `/compact` instructions (auto-loaded if present) |
| `--instructions` | *(unset)* | Inline custom `/compact` instructions (`--instructions-file` takes precedence) |
| `--conversation` | *(unset)* | Target a specific conversation ID manually (bypasses idle window and checkpoint cap) |
| `--stop-hook` | `false` | Run as Antigravity `Stop` hook (reads hook payload from stdin) |
| `--expected-step` | *(unset)* | Skip delayed compaction if the conversation advanced past this step index |
| `--dry-run` | `false` | Inspect candidates without running `/compact` |
| `--verbose` / `-v` | `false` | Log skipped conversations and details |

Optional environment variable fallbacks (`AGY_GEMINI_DIR`, `AGY_APP_DATA_DIR`, `AGY_COMPACT_*`, `AGY_BIN`, `AGY_COMPACT_TIMEOUT_SEC`, `XDG_STATE_HOME`) remain supported for automation, with CLI flags taking precedence.

## Repository layout

```text
bin/agy-idle-compact                                     # Core compaction engine + Stop hook
bin/agy-compact-report                                   # Read-only post-hoc analyzer & tuning report
examples/agy-compact-instructions.txt                    # Default 7-rule <summary> instructions
examples/hooks.json                                      # Minimal Stop hook example
launchd/com.antigravitycompact.idle-compact.plist.tmpl   # macOS LaunchAgent template
systemd/agy-idle-compact.service                         # Linux systemd user service
systemd/agy-idle-compact.timer                           # Linux systemd user timer (2 min)
install.sh                                               # Installer, status check, and uninstaller
tests/test_agy_idle_compact.py                           # Compaction engine unit tests
tests/test_install.py                                    # Installer and template unit tests
tests/test_report.py                                     # Post-hoc report unit tests
```

## License

MIT
