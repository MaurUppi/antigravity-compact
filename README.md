# antigravity-kit

[![CI](https://github.com/vittoriocompagno/antigravity-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/vittoriocompagno/antigravity-kit/actions/workflows/ci.yml)

Lifecycle hooks, deterministic shell guardrails, multi-tier idle/high-context compaction, and optional local output compression for Antigravity (Gemini).

Works standalone with `agy` CLI, Antigravity 2.0, and Antigravity IDE (no T3 Code required), on both Linux (`systemd`) and macOS (`launchd`). Automatically switches to the T3 Code compaction backend and multi-account instance sync when T3 Code is detected.

Zero external dependencies (Python 3 stdlib + bash), zero HTTP proxies touching Google OAuth traffic, fail-open hooks. Caveman output compression is completely optional.

## Why these defaults

Measured on real daily Antigravity sessions (Gemini 4 Neon / Hydrogen):

- **Baseline overhead:** a fresh Antigravity thread already starts around 16k-26k tokens (system prompt, tool declarations, rules, skills). Compacting under ~100k burns output tokens and drops fresh working memory for almost no gain.
- **150k idle / 15 min:** catches growing threads before Gemini's 200k long-context cost jump while staying out of your way during active back-and-forth.
- **400k cache-aware delay (240s) + 650k hard ceiling (3s):** once a live thread crosses 400k, the `Stop` hook schedules a 240-second delayed `/compact` so warm Prompt Cache can expire naturally instead of forcing a cold re-prefill during active back-and-forth; if you send a new prompt in the meantime, it skips cleanly. If context reaches the 650k hard ceiling, it triggers a 3-second delayed `/compact` immediately.
- **Optional local shell shrink:** on verbose command output (`journalctl`, test runners, build logs), local `caveman-engine` compression measured `11,275 -> 1,036` tokens (`-91%`) with byte-exact recovery via `caveman_retrieve('ccr_...')` and zero OAuth proxy.

## What is included

### Core (works with any Antigravity setup, standalone or T3 Code)

1. **Multi-tier idle and high-context compaction**
   - **Standalone (`bin/agy-idle-compact`):** reads Antigravity's native store (`~/.gemini/<app_data_dir>/conversation_summaries.db`, `brain/<id>/.system_generated/logs/transcript.jsonl`, `annotations/<id>.pbtxt`, supporting comma-separated dirs such as `antigravity,antigravity-cli`) and triggers a native `SYSTEM CHECKPOINT` via `agy acp --stdio` (`initialize` -> `session/load` -> `session/prompt "/compact ..."`), with optional custom compaction instructions, retry backoff, and a consecutive checkpoint circuit breaker.
   - **T3 Code (`bin/t3-antigravity-idle-compact`):** auto-selected when `~/.t3/userdata/` exists; reads `statev2.sqlite` (respecting `settledAt`, `snoozedUntil`, and active subagents) and sends `/compact` via `t3 thread send`.
   - Scheduled every 2 minutes via `systemd` user timer on Linux or `launchd` LaunchAgent on macOS, plus the `Stop` hook (`240s` cache-aware delay at `>= 400k` and `3s` immediate compaction at `>= 650k` hard ceiling).

2. **Deterministic guardrails for `full-access` (`bin/agy-hook pre-tool`)**
   Enforced in code before `run_command` executes:
   - `deny`: `rm -rf` on critical paths (`/`, `~`, `/etc`, `/usr`, `/var`), direct printing of `.env` / SSH keys / OAuth token files (`.env.example` / `.sample` / `.template` remain allowed).
   - `force_ask`: `git push --force` / `-f`, direct `git push` to `main`/`master`, `git reset --hard`, `git clean -f`, `rm -rf` outside current workspace/`/tmp`/scratch, `docker system/volume prune`, SQL `DROP`/`TRUNCATE`.

3. **Git repo bootstrap on `SessionStart` (`bin/agy-hook session-start`)**
   Inside a git repository, injects a compact (~10-15 line) system message with branch, dirty files, last 5 commits, detected stack, and optionally a matching markdown note from `AGY_HOOK_NOTES_DIR`. Silent (`{}`) outside git repositories.

4. **Turn-batching rule (`examples/GEMINI.md`)**
   Appends a short `## Work Efficiently` rule to `~/.gemini/config/GEMINI.md` (idempotent, never overwrites existing rules). Because every turn re-sends the whole conversation, batching parallel searches/reads/edits and chaining shell commands reduces round-trips and quota burn.

5. **Optional local shell output compression (`bin/agy-hook pre-tool` + `run-shrink`)**
   **100% optional** (becomes a clean no-op when `caveman-engine` is absent). When `caveman-engine` is installed, uses Antigravity's `PreToolUse` `overwrite` on `run_command` to wrap bulky, finite, non-interactive commands (`git log/diff/status`, `go test`, `pytest`, `npm/pnpm/bun`, `rg`, `find`, `docker logs`, `journalctl`, etc.) through `caveman-engine compress --type terminal`:
   - No HTTP proxy (safe with Google OAuth).
   - Preserves exact exit codes; passes outputs `< 2.5 KB` or `< 12%` savings through untouched.
   - Emits a recovery handle (`caveman_retrieve('ccr_...')`) when compressed.

### T3 Code extra (auto-enabled when T3 Code is detected)

6. **Multi-account T3 instance sync (`bin/t3-antigravity-sync-instances`)**
   When you add another Google account in T3 Code, T3 creates an isolated directory under `~/.t3/userdata/providers/antigravity/<hash>/config/` and symlinks `mcp_config.json` and `skills`, omitting `GEMINI.md` and `hooks.json`. Run `t3-antigravity-sync-instances` to link all shared `~/.gemini/config/` files into every instance without overwriting custom files.

## Let your agent install it

Copy-paste this prompt into Antigravity, Claude Code, Codex, or T3 Code (full version in [PROMPT.md](PROMPT.md)):

```text
Clone https://github.com/vittoriocompagno/antigravity-kit and set it up cleanly on this machine.
Check which Antigravity client I use (standalone agy CLI / Antigravity IDE / 2.0, or T3 Code under ~/.t3/userdata/),
~/.gemini/config/hooks.json, ~/.gemini/config/GEMINI.md, whether optional caveman-engine is installed,
and whether this host runs systemd (Linux) or launchd (macOS).
Run the tests first (`python3 -m unittest discover -s tests -t .`), run `./install.sh`,
ask me if I want custom token thresholds or AGY_HOOK_NOTES_DIR, and verify everything with `./install.sh --status`
plus a `--dry-run --verbose` check on the installed compaction script.
```

## Manual install

```bash
git clone https://github.com/vittoriocompagno/antigravity-kit.git
cd antigravity-kit
python3 -m unittest discover -s tests -t .
./install.sh
./install.sh --status
```

Options:
- `./install.sh --status` inspect binaries, hooks, rules, caveman detection, scheduler, and T3 sync
- `./install.sh --dry-run` preview all actions without touching files
- `./install.sh --standalone` force standalone Antigravity backend (`agy-idle-compact`)
- `./install.sh --with-t3` force T3 Code backend (`t3-antigravity-idle-compact` + instance sync)
- `./install.sh --no-scheduler` skip `systemd` / `launchd` timer setup (alias: `--no-systemd`)
- `./install.sh --no-hooks` skip modifying `~/.gemini/config/hooks.json`
- `./install.sh --no-rules` skip appending `## Work Efficiently` to `~/.gemini/config/GEMINI.md`
- `./install.sh --uninstall` cleanly remove scripts, scheduler units, and hook entries

## Configuration

All knobs are plain environment variables (override in your `systemd` service, `launchd` plist, or shell environment):

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGY_COMPACT_MIN_TOKENS` | `150000` | Standalone: token threshold for idle compaction |
| `AGY_COMPACT_MIN_IDLE_SEC` | `900` | Standalone: minimum idle seconds before idle compaction |
| `AGY_COMPACT_MAX_IDLE_SEC` | `3600` | Standalone: ignore conversations idle longer than this (`0` disables) |
| `AGY_COMPACT_IMMEDIATE_TOKENS` | `400000` | Standalone: high-context compaction threshold (`0` disables) |
| `AGY_COMPACT_IMMEDIATE_DELAY_SEC` | `3` (`240` via installer) | Standalone: delay/idle wait in seconds before high-context compaction (allows KV-cache expiry) |
| `AGY_COMPACT_HARD_TOKENS` | `0` (`650000` via installer) | Standalone: hard ceiling for immediate 3-second compaction (`0` disables) |
| `AGY_COMPACT_MAX_CHECKPOINTS` | `3` | Standalone: stop automatic compaction after this many checkpoints (`0` disables) |
| `AGY_COMPACT_MAX_RETRIES` | `2` | Standalone: max retries per step count after `error` or `warn_no_checkpoint` |
| `AGY_COMPACT_RETRY_COOLDOWN_SEC` | `600` | Standalone: cooldown seconds before retrying a failed compaction |
| `AGY_COMPACT_INSTRUCTIONS` | *(unset)* | Standalone: optional instructions appended to `/compact` |
| `AGY_COMPACT_INSTRUCTIONS_FILE` | `~/.gemini/config/agy-compact-instructions.txt` | Standalone: optional file with `/compact` instructions (takes precedence over `AGY_COMPACT_INSTRUCTIONS`) |
| `AGY_APP_DATA_DIR` | `antigravity-cli` (`antigravity,antigravity-cli` via installer) | Standalone store dir(s) under `~/.gemini/`, comma-separated (`antigravity`, `antigravity-cli`, `antigravity-ide`) |
| `IDLE_COMPACT_MIN_TOKENS` | `150000` | T3: token threshold for idle compaction |
| `IDLE_COMPACT_MIN_IDLE_SEC` | `900` | T3: minimum idle seconds before idle compaction |
| `IDLE_COMPACT_IMMEDIATE_TOKENS` | `400000` | T3: end-of-turn immediate compaction threshold (`0` disables) |
| `IDLE_COMPACT_MAX_IDLE_SEC` | `0` | T3: optional upper idle cap (`0` = rely on settled/archived) |
| `AGY_HOOK_SHRINK_BIN` | `~/.caveman/bin/caveman-engine` | Optional `caveman-engine` binary (compression skipped if absent) |
| `AGY_HOOK_SHRINK_MIN_BYTES` | `2500` | Skip compression for outputs smaller than this |
| `AGY_HOOK_SHRINK_MIN_SAVING` | `0.12` | Keep raw output if compression saves less than 12% |
| `AGY_HOOK_NOTES_DIR` | *(unset)* | Optional folder of project `.md` notes for `SessionStart` bootstrap |
| `AGY_HOOK_DISABLE_SHRINK` | `0` | Set to `1` to disable command output compression |
| `AGY_HOOK_DISABLE_GUARDRAIL` | `0` | Set to `1` to disable shell guardrails |
| `AGY_HOOK_DISABLE_BOOTSTRAP` | `0` | Set to `1` to disable `SessionStart` repo bootstrap |

## License

MIT
