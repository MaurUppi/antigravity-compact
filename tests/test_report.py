import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
BIN_REPORT = REPO / "bin" / "agy-compact-report"


def run_report(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", str(BIN_REPORT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def write_jsonl(path: pathlib.Path, rows: list[dict]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def iso_ts(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class TestCompactReport(unittest.TestCase):
    def test_missing_and_corrupt_sources_degrade_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            missing_state = root / "missing_state.json"
            missing_log = root / "missing.log"

            res = run_report(
                "--json",
                "--gemini-dir", str(root / "gemini"),
                "--state-file", str(missing_state),
                "--log-file", str(missing_log),
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertFalse(data["sources"]["stateFile"]["present"])
            self.assertFalse(data["sources"]["logFile"]["present"])
            self.assertEqual(data["health"]["state"]["total"], 0)
            self.assertEqual(data["savings"]["measuredCount"], 0)
            self.assertTrue(data["recommendations"])

            # Corrupt JSON state + non-UTF-8 log
            bad_state = root / "bad_state.json"
            bad_state.write_bytes(b"\xff\xfe{not json")
            bad_log = root / "bad.log"
            bad_log.write_bytes(b"[2026-12-07T00:00:00Z] warning: \xff\xfe bad bytes\n")

            res2 = run_report(
                "--json",
                "--days", "0",
                "--gemini-dir", str(root / "gemini"),
                "--state-file", str(bad_state),
                "--log-file", str(bad_log),
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stderr)
            data2 = json.loads(res2.stdout)
            self.assertFalse(data2["sources"]["stateFile"]["valid"])
            self.assertTrue(data2["sources"]["logFile"]["present"])
            self.assertEqual(data2["health"]["log"]["warnings"], 1)

    def test_health_metrics_from_state_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            now = int(time.time())
            old_ts = now - 10 * 86400
            state = {
                "version": 1,
                "compacted": {
                    "antigravity:c1": {"stepCount": 10, "attemptedAt": now - 1000, "finishedAt": now - 980, "status": "ok", "retryCount": 0},
                    "antigravity:c2": {"stepCount": 12, "attemptedAt": now - 500, "finishedAt": now - 440, "status": "error", "retryCount": 2},
                    "antigravity:c3": {"stepCount": 8, "attemptedAt": now - 400, "finishedAt": now - 390, "status": "warn_no_checkpoint", "retryCount": 1},
                    "antigravity:c4": {"stepCount": 5, "attemptedAt": now - 100, "status": "started", "retryCount": 0},
                    "antigravity:old": {"stepCount": 3, "attemptedAt": old_ts, "finishedAt": old_ts + 5, "status": "ok", "retryCount": 0},
                },
            }
            state_path = root / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            recent_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600))
            old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(old_ts))
            log_lines = [
                f"[{old_iso}] compacting antigravity:old ('Old'): 200,000 tok, idle 20.0m",
                f"[{recent_iso}] compacting antigravity:c1 ('T1'): 200,000 tok, idle 20.0m",
                f"[{recent_iso}] compacted antigravity:c1 ('T1'): checkpoint created",
                f"[{recent_iso}] compaction issue on antigravity:c2 ('T2'): ok=False detail=err",
                f"[{recent_iso}] warning: failed to query db: locked",
                f"[{recent_iso}] skip c5 ('T5', 180,000 tok): idle 5.0m < 15.0m",
                f"[{recent_iso}] skip c6 ('T6', 180,000 tok): already compacted",
                f"[{recent_iso}] skip c7 ('T7', 180,000 tok): checkpoint limit reached (3 >= 3)",
                f"[{recent_iso}] skip c8 ('T8'): transcript recently modified",
                f"[{recent_iso}] skip c9 ('T9', 180,000 tok): advanced past expected step (9 > 8)",
                f"[{recent_iso}] skip c10 ('T10', 180,000 tok): archived",
                f"[{recent_iso}] skip c11 ('T11', 180,000 tok): status=RUNNING not_fully_idle=1",
                f"[{recent_iso}] skip antigravity:c1 ('T1'): already ok at step 10",
            ]
            log_path = root / "compact.log"
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

            res = run_report(
                "--json", "--days", "7",
                "--gemini-dir", str(root / "gemini"),
                "--state-file", str(state_path),
                "--log-file", str(log_path),
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            h = json.loads(res.stdout)["health"]
            st = h["state"]
            self.assertEqual(st["total"], 4)
            self.assertEqual(st["statusCounts"]["ok"], 1)
            self.assertEqual(st["statusCounts"]["error"], 1)
            self.assertEqual(st["statusCounts"]["warn_no_checkpoint"], 1)
            self.assertEqual(st["statusCounts"]["started"], 1)
            self.assertEqual(st["totalRetries"], 3)
            self.assertEqual(st["retriedCount"], 2)
            # Durations: 20, 60, 10 -> avg 30.0, max 60.0
            self.assertAlmostEqual(st["avgDurationSec"], 30.0, places=1)
            self.assertAlmostEqual(st["maxDurationSec"], 60.0, places=1)

            lg = h["log"]
            self.assertEqual(lg["compacting"], 1)
            self.assertEqual(lg["compacted"], 1)
            self.assertEqual(lg["compaction_issue"], 1)
            self.assertEqual(lg["warnings"], 1)
            self.assertEqual(lg["skips"]["idle"], 1)
            self.assertEqual(lg["skips"]["already compacted"], 1)
            self.assertEqual(lg["skips"]["checkpoint limit reached"], 1)
            self.assertEqual(lg["skips"]["transcript recently modified"], 1)
            self.assertEqual(lg["skips"]["advanced past expected step"], 1)
            self.assertEqual(lg["skips"]["archived"], 1)
            self.assertEqual(lg["skips"]["status"], 1)
            self.assertEqual(lg["skips"]["already ok"], 1)

    def test_savings_and_low_saving_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())

            # c1: prefers transcript_full.jsonl over transcript.jsonl; 200k -> 40k (80% reduction)
            logs_c1 = gemini / "antigravity" / "brain" / "c1" / ".system_generated" / "logs"
            write_jsonl(logs_c1 / "transcript.jsonl", [
                {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 99000},
                {"step_index": 6, "type": "CHECKPOINT", "created_at": iso_ts(now - 2000), "content": "<summary>old</summary>", "output_tokens": 100},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 90000},
            ])
            write_jsonl(logs_c1 / "transcript_full.jsonl", [
                {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 150000},
                {"step_index": 6, "type": "CHECKPOINT", "created_at": iso_ts(now - 2000), "content": "<summary>full</summary>", "output_tokens": 500},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 30000},
            ])

            # c2: fallback to transcript.jsonl; 200k -> 140k (30% reduction -> low saving > 0.50)
            logs_c2 = gemini / "antigravity-cli" / "brain" / "c2" / ".system_generated" / "logs"
            write_jsonl(logs_c2 / "transcript.jsonl", [
                {"step_index": 10, "type": "PLANNER_RESPONSE", "input_tokens": 20000, "cache_read_tokens": 180000},
                {"step_index": 11, "type": "CHECKPOINT", "created_at": iso_ts(now - 1000), "content": "<summary>low</summary>", "output_tokens": 400},
                {"step_index": 12, "type": "PLANNER_RESPONSE", "input_tokens": 40000, "cache_read_tokens": 100000},
            ])

            state = {
                "version": 1,
                "compacted": {
                    "antigravity:c1": {"stepCount": 5, "attemptedAt": now - 2100, "finishedAt": now - 2000, "status": "ok"},
                    "antigravity-cli:c2": {"stepCount": 10, "attemptedAt": now - 1100, "finishedAt": now - 1000, "status": "ok"},
                },
            }
            state_path = root / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            res = run_report(
                "--json",
                "--gemini-dir", str(gemini),
                "--app-data-dir", "antigravity,../evil,antigravity-cli",
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
                "--low-saving-ratio", "0.50",
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            sv = json.loads(res.stdout)["savings"]
            self.assertEqual(sv["measuredCount"], 2)
            self.assertAlmostEqual(sv["avgReductionPct"], 55.0, places=1)
            self.assertAlmostEqual(sv["minReductionPct"], 30.0, places=1)
            self.assertAlmostEqual(sv["maxReductionPct"], 80.0, places=1)
            self.assertEqual(sv["lowSavingCount"], 1)
            self.assertEqual(sv["lowSavingSamples"][0]["cid"], "c2")
            self.assertEqual(sv["lowSavingSamples"][0]["tokensBefore"], 200000)
            self.assertEqual(sv["lowSavingSamples"][0]["tokensAfter"], 140000)

    def test_timing_classification_and_recommendations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())

            def make_conv(cid: str, ckpt_ts: float, after_rows: list[dict]):
                tp = gemini / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                rows = [
                    {"step_index": 1, "type": "USER_INPUT", "created_at": iso_ts(ckpt_ts - 100), "content": "<USER_REQUEST>\nhello\n</USER_REQUEST>"},
                    {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(ckpt_ts), "content": "<summary>ok</summary>", "output_tokens": 50},
                    *after_rows,
                ]
                write_jsonl(tp, rows)

            # p1: premature (real user input 120s after checkpoint, ignoring /compact at 60s)
            make_conv("p1", now - 3600, [
                {"step_index": 3, "type": "USER_INPUT", "created_at": iso_ts(now - 3540), "content": "<USER_REQUEST>\n/compact retry\n</USER_REQUEST>"},
                {"step_index": 4, "type": "USER_INPUT", "created_at": iso_ts(now - 3480), "content": "<USER_REQUEST>\ncontinue work\n</USER_REQUEST>"},
            ])
            # d1, d2: dormant (no user input after checkpoint, > 24h ago)
            make_conv("d1", now - 30 * 3600, [])
            make_conv("d2", now - 26 * 3600, [])
            # h1: healthy (real user input 1000s after checkpoint)
            make_conv("h1", now - 5000, [
                {"step_index": 3, "type": "USER_INPUT", "created_at": iso_ts(now - 4000), "content": "next question"},
            ])

            state = {
                "version": 1,
                "compacted": {
                    "antigravity:p1": {"stepCount": 1, "attemptedAt": now - 3610, "finishedAt": now - 3600, "status": "ok"},
                    "antigravity:d1": {"stepCount": 1, "attemptedAt": now - 30 * 3600 - 10, "finishedAt": now - 30 * 3600, "status": "ok"},
                    "antigravity:d2": {"stepCount": 1, "attemptedAt": now - 26 * 3600 - 10, "finishedAt": now - 26 * 3600, "status": "ok"},
                    "antigravity:h1": {"stepCount": 1, "attemptedAt": now - 5010, "finishedAt": now - 5000, "status": "ok"},
                    "antigravity:e1": {"stepCount": 1, "attemptedAt": now - 4010, "finishedAt": now - 4000, "status": "error"},
                },
            }
            state_path = root / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            res = run_report(
                "--json",
                "--gemini-dir", str(gemini),
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
                "--premature-sec", "300",
                "--dormant-hours", "24",
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            tm = data["timing"]
            self.assertEqual(tm["total"], 4)
            self.assertEqual(tm["premature"], 1)
            self.assertEqual(tm["dormant"], 2)
            self.assertEqual(tm["healthy"], 1)
            self.assertEqual(tm["pending"], 0)
            self.assertAlmostEqual(tm["dormantPct"], 50.0, places=1)
            recs = "\n".join(data["recommendations"])
            self.assertIn("--min-tokens", recs)
            self.assertIn("agy acp", recs)
            self.assertNotIn("--min-idle", recs)  # 1/4 = 25% < 30%

            # When premature is >= 30%, recommend --min-idle
            res2 = run_report(
                "--json",
                "--gemini-dir", str(gemini),
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
                "--premature-sec", "1200",
            )
            recs2 = "\n".join(json.loads(res2.stdout)["recommendations"])
            self.assertIn("--min-idle", recs2)

    def test_quality_language_drift_and_forbidden_phrases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())

            # q1: Chinese user -> English summary (zh->en) + forbidden phrase
            tp1 = gemini / "antigravity" / "brain" / "q1" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp1, [
                {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\n请帮我分析这个项目的架构并修复登录错误\n</USER_REQUEST>"},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 500), "output_tokens": 320,
                 "content": "prefix <summary>The user sent a pasted message asking to fix login.</summary> suffix"},
            ])
            # q2: English user -> Chinese summary (en->zh) + Chinese forbidden phrase
            tp2 = gemini / "antigravity" / "brain" / "q2" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp2, [
                {"step_index": 1, "type": "USER_INPUT", "content": "Please refactor the HTTP client and add unit tests."},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 400), "output_tokens": 280,
                 "content": "根据用户粘贴的历史记录，需要重构 HTTP 客户端并补充单元测试。"},
            ])
            # q3: Healthy Chinese user -> Chinese summary
            tp3 = gemini / "antigravity" / "brain" / "q3" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp3, [
                {"step_index": 1, "type": "USER_INPUT", "content": "请检查配置文件并运行测试。"},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 300), "output_tokens": 200,
                 "content": "<summary>当前任务为检查配置文件并运行全部单元测试。</summary>"},
            ])

            state = {
                "version": 1,
                "compacted": {
                    "antigravity:q1": {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"},
                    "antigravity:q2": {"stepCount": 1, "attemptedAt": now - 410, "finishedAt": now - 400, "status": "ok"},
                    "antigravity:q3": {"stepCount": 1, "attemptedAt": now - 310, "finishedAt": now - 300, "status": "ok"},
                },
            }
            state_path = root / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            res = run_report(
                "--json",
                "--gemini-dir", str(gemini),
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            q = data["quality"]
            self.assertEqual(q["checkedCount"], 3)
            self.assertEqual(q["languageDriftCount"], 2)
            self.assertEqual(q["forbiddenPhraseCount"], 2)
            by_cid = {item["cid"]: item for item in q["issues"]}
            self.assertEqual(by_cid["q1"]["languageDrift"], "zh->en")
            self.assertTrue(by_cid["q1"]["forbiddenPhrases"])
            self.assertEqual(by_cid["q2"]["languageDrift"], "en->zh")
            self.assertTrue(by_cid["q2"]["forbiddenPhrases"])
            self.assertNotIn("q3", by_cid)
            self.assertIn("agy-compact-instructions.txt", "\n".join(data["recommendations"]))

    def test_cid_inspection_and_human_readable_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())

            # Conversation NOT in state.json, located in antigravity-cli
            tp = gemini / "antigravity-cli" / "brain" / "solo-123" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp, [
                {"step_index": 1, "type": "USER_INPUT", "created_at": iso_ts(now - 900), "content": "<USER_REQUEST>\n帮我整理发布步骤\n</USER_REQUEST>"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 250000},
                {"step_index": 3, "type": "CHECKPOINT", "created_at": iso_ts(now - 600), "output_tokens": 210,
                 "content": "<summary>已整理发布步骤与回滚检查清单。</summary>"},
                {"step_index": 4, "type": "USER_INPUT", "created_at": iso_ts(now - 100), "content": "<USER_REQUEST>\n好的，继续\n</USER_REQUEST>"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 50000},
            ])

            # --cid --json
            res_json = run_report(
                "--cid", "solo-123", "--json",
                "--gemini-dir", str(gemini),
                "--state-file", str(root / "missing.json"),
                "--log-file", str(root / "missing.log"),
            )
            self.assertEqual(res_json.returncode, 0, msg=res_json.stderr)
            obj = json.loads(res_json.stdout)
            self.assertTrue(obj["found"])
            self.assertEqual(obj["cid"], "solo-123")
            self.assertEqual(obj["appDataDir"], "antigravity-cli")
            self.assertEqual(obj["stepIndex"], 3)
            self.assertEqual(obj["savings"]["tokensBefore"], 300000)
            self.assertEqual(obj["savings"]["tokensAfter"], 60000)
            self.assertAlmostEqual(obj["savings"]["reductionPct"], 80.0, places=1)
            self.assertEqual(obj["timing"]["label"], "healthy")
            self.assertEqual(obj["quality"]["summary"], "已整理发布步骤与回滚检查清单。")

            # --cid human-readable text
            res_txt = run_report(
                "--cid", "solo-123",
                "--gemini-dir", str(gemini),
                "--state-file", str(root / "missing.json"),
                "--log-file", str(root / "missing.log"),
            )
            self.assertEqual(res_txt.returncode, 0, msg=res_txt.stderr)
            self.assertIn("solo-123", res_txt.stdout)
            self.assertIn("antigravity-cli", res_txt.stdout)
            self.assertIn("已整理发布步骤与回滚检查清单。", res_txt.stdout)
            self.assertIn("300,000 -> 60,000", res_txt.stdout)

            # Missing --cid degrades gracefully
            res_miss = run_report(
                "--cid", "does-not-exist", "--json",
                "--gemini-dir", str(gemini),
            )
            self.assertEqual(res_miss.returncode, 0, msg=res_miss.stderr)
            self.assertFalse(json.loads(res_miss.stdout)["found"])

            # Summary human-readable text output
            res_sum = run_report(
                "--gemini-dir", str(gemini),
                "--state-file", str(root / "missing.json"),
                "--log-file", str(root / "missing.log"),
            )
            self.assertEqual(res_sum.returncode, 0, msg=res_sum.stderr)
            self.assertIn("运行健康度", res_sum.stdout)
            self.assertIn("压缩收益", res_sum.stdout)
            self.assertIn("调参诊断", res_sum.stdout)
            self.assertIn("质量体检", res_sum.stdout)
            self.assertIn("建议", res_sum.stdout)

    def test_max_samples_limit_and_corrupt_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())
            compacted = {}
            for i in range(3):
                cid = f"low-{i}"
                tp = gemini / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                write_jsonl(tp, [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 100000, "cache_read_tokens": 100000},
                    {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 500), "content": "<summary>ok</summary>"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 80000, "cache_read_tokens": 80000},
                ])
                compacted[f"antigravity:{cid}"] = {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"}
            # Corrupt non-UTF-8 + broken JSON lines transcript
            bad_tp = gemini / "antigravity" / "brain" / "bad-1" / ".system_generated" / "logs" / "transcript.jsonl"
            bad_tp.parent.mkdir(parents=True, exist_ok=True)
            bad_tp.write_bytes(b"\xff\xfe{bad json\n" + json.dumps({"step_index": 1, "type": "CHECKPOINT", "content": "ok"}).encode("utf-8") + b"\n")
            compacted["antigravity:bad-1"] = {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"}

            state_path = root / "state.json"
            state_path.write_text(json.dumps({"version": 1, "compacted": compacted}), encoding="utf-8")
            res = run_report(
                "--json", "--max-samples", "2",
                "--gemini-dir", str(gemini),
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            sv = json.loads(res.stdout)["savings"]
            self.assertEqual(sv["lowSavingCount"], 3)
            self.assertEqual(len(sv["lowSavingSamples"]), 2)

    def test_text_report_formats_na_and_sample_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())

            # Empty sources: no raw "None" in human-readable text
            res_empty = run_report("--gemini-dir", str(gemini), "--state-file", str(root / "missing.json"), "--log-file", str(root / "missing.log"))
            self.assertEqual(res_empty.returncode, 0, msg=res_empty.stderr)
            self.assertNotIn("None", res_empty.stdout)
            self.assertIn("N/A", res_empty.stdout)

            # Populated samples: low saving + premature + dormant + quality issue
            tp1 = gemini / "antigravity" / "brain" / "s1" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp1, [
                {"step_index": 1, "type": "USER_INPUT", "created_at": iso_ts(now - 900), "content": "请帮我排查线上故障并输出总结"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 150000},
                {"step_index": 3, "type": "CHECKPOINT", "created_at": iso_ts(now - 600), "output_tokens": 200,
                 "content": "<summary>The user sent a pasted message about an outage.</summary>"},
                {"step_index": 4, "type": "USER_INPUT", "created_at": iso_ts(now - 480), "content": "继续"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 40000, "cache_read_tokens": 100000},
            ])
            tp2 = gemini / "antigravity" / "brain" / "d1" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp2, [
                {"step_index": 1, "type": "CHECKPOINT", "created_at": iso_ts(now - 30 * 3600), "content": "<summary>ok</summary>"},
            ])
            state_path = root / "state.json"
            state_path.write_text(json.dumps({"version": 1, "compacted": {
                "antigravity:s1": {"stepCount": 2, "attemptedAt": now - 610, "finishedAt": now - 600, "status": "ok"},
                "antigravity:d1": {"stepCount": 1, "attemptedAt": now - 30 * 3600 - 10, "finishedAt": now - 30 * 3600, "status": "ok"},
            }}), encoding="utf-8")

            res = run_report("--gemini-dir", str(gemini), "--state-file", str(state_path), "--log-file", str(root / "missing.log"))
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            out = res.stdout
            self.assertIn("[低收益]", out)
            self.assertIn("s1", out)
            self.assertIn("200,000 -> 140,000", out)
            self.assertIn("120.0s", out)
            self.assertIn("d1", out)
            self.assertIn("zh->en", out)
            self.assertIn("pasted message", out)

    def test_app_data_dir_filters_modern_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())
            for app_dir, cid in (("antigravity", "c1"), ("antigravity-cli", "c2")):
                tp = gemini / app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                write_jsonl(tp, [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 100000, "cache_read_tokens": 100000},
                    {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 500), "content": "<summary>ok</summary>"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 20000, "cache_read_tokens": 20000},
                ])
            state_path = root / "state.json"
            state_path.write_text(json.dumps({"version": 1, "compacted": {
                "antigravity:c1": {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"},
                "antigravity-cli:c2": {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"},
            }}), encoding="utf-8")

            res = run_report("--json", "--app-data-dir", "antigravity", "--gemini-dir", str(gemini), "--state-file", str(state_path), "--log-file", str(root / "no.log"))
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["health"]["state"]["total"], 1)
            self.assertEqual(data["savings"]["measuredCount"], 1)
            self.assertEqual(data["timing"]["total"], 1)
            self.assertEqual(data["quality"]["checkedCount"], 1)

    def test_failed_entry_and_stale_step_hint_skip_old_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())
            for cid in ("err-old", "stale-ok"):
                tp = gemini / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                write_jsonl(tp, [
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "input_tokens": 100000, "cache_read_tokens": 100000},
                    {"step_index": 5, "type": "CHECKPOINT", "created_at": iso_ts(now - 500), "content": "<summary>old</summary>"},
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "input_tokens": 20000, "cache_read_tokens": 20000},
                ])
            state_path = root / "state.json"
            state_path.write_text(json.dumps({"version": 1, "compacted": {
                "antigravity:err-old": {"stepCount": 4, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "error"},
                "antigravity:stale-ok": {"stepCount": 20, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"},
            }}), encoding="utf-8")

            res = run_report(
                "--json",
                "--gemini-dir", str(gemini),
                "--state-file", str(state_path),
                "--log-file", str(root / "no.log"),
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["health"]["state"]["statusCounts"]["error"], 1)
            self.assertEqual(data["health"]["state"]["statusCounts"]["ok"], 1)
            self.assertEqual(data["savings"]["measuredCount"], 0)
            self.assertEqual(data["timing"]["total"], 0)
            self.assertEqual(data["quality"]["checkedCount"], 0)

    def test_quality_ignores_post_checkpoint_input_and_empty_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())
            tp1 = gemini / "antigravity" / "brain" / "q-post" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp1, [
                {"step_index": 1, "type": "USER_INPUT", "content": "Fix parser bug."},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 500), "content": "<summary>Fixed parser bug.</summary>"},
                {"step_index": 3, "type": "USER_INPUT", "content": "接下来请用中文帮我详细补充大量文档说明和测试用例。"},
            ])
            tp2 = gemini / "antigravity" / "brain" / "q-empty" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp2, [
                {"step_index": 1, "type": "USER_INPUT", "content": "请帮我检查部署脚本和环境变量"},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 400), "content": "<summary>   </summary>"},
            ])
            state_path = root / "state.json"
            state_path.write_text(json.dumps({"version": 1, "compacted": {
                "antigravity:q-post": {"stepCount": 1, "attemptedAt": now - 510, "finishedAt": now - 500, "status": "ok"},
                "antigravity:q-empty": {"stepCount": 1, "attemptedAt": now - 410, "finishedAt": now - 400, "status": "ok"},
            }}), encoding="utf-8")

            res = run_report("--json", "--gemini-dir", str(gemini), "--state-file", str(state_path), "--log-file", str(root / "no.log"))
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            q = json.loads(res.stdout)["quality"]
            self.assertEqual(q["checkedCount"], 2)
            self.assertEqual(q["languageDriftCount"], 0)

    def test_malformed_types_and_null_byte_keys_degrade_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = int(time.time())
            tp = gemini / "antigravity" / "brain" / "m1" / ".system_generated" / "logs" / "transcript_full.jsonl"
            tp.parent.mkdir(parents=True, exist_ok=True)
            tp.write_text(
                '{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 1e309, "cache_read_tokens": true}\n'
                '{"step_index": 2, "type": "CHECKPOINT", "created_at": 1700000000, "output_tokens": 1e309, "content": "<summary>ok</summary>"}\n'
                '{"step_index": 3, "type": "USER_INPUT", "created_at": 1700000100, "content": "hi"}\n',
                encoding="utf-8",
            )
            state_path = root / "state.json"
            state_path.write_text(
                '{"version": 1, "compacted": {'
                f'"antigravity:m1": {{"stepCount": 1, "attemptedAt": {now - 10}, "finishedAt": 1e309, "status": "ok", "retryCount": true}},'
                '"antigravity:nan1": {"stepCount": 1, "attemptedAt": "nan", "finishedAt": "nan", "status": "ok", "retryCount": 1e309},'
                f'"bad\\u0000cid": {{"stepCount": 1, "attemptedAt": {now - 10}, "status": "ok"}},'
                f'"antigravity:bad\\u0000cid": {{"stepCount": 1, "attemptedAt": {now - 10}, "status": "ok"}}'
                '}}',
                encoding="utf-8",
            )
            res = run_report("--json", "--days", "0", "--gemini-dir", str(gemini), "--state-file", str(state_path), "--log-file", str(root / "no.log"))
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["health"]["state"]["totalRetries"], 0)
            self.assertIsNone(data["health"]["state"]["avgDurationSec"])
            self.assertEqual(data["quality"]["checkedCount"], 1)
            self.assertEqual(data["quality"]["avgOutputTokens"], 0.0)

    def test_extract_summary_ignores_literal_tag_in_user_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gemini = root / "gemini"
            now = time.time()
            ckpt_content = (
                "# User Requests\n"
                "1. /compact 压缩对话时按以下规则写 <summary>：\n"
                "4. 传递：不写“粘贴的/转发的”。\n\n"
                "<summary>\n## 1. 任务概览\n已完成全部测试。\n</summary>\n"
            )
            tp = gemini / "antigravity" / "brain" / "c-lit" / ".system_generated" / "logs" / "transcript_full.jsonl"
            write_jsonl(tp, [
                {"step_index": 0, "type": "USER_INPUT", "created_at": iso_ts(now - 600), "content": "请检查测试结果"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 200000},
                {"step_index": 2, "type": "CHECKPOINT", "created_at": iso_ts(now - 300), "output_tokens": 400, "content": ckpt_content},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 20000, "cache_read_tokens": 0},
            ])
            res = run_report("--cid", "c-lit", "--json", "--gemini-dir", str(gemini))
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["quality"]["summary"], "## 1. 任务概览\n已完成全部测试。")
            self.assertEqual(data["quality"]["forbiddenPhrases"], [])
            self.assertIsNone(data["quality"]["languageDrift"])


if __name__ == "__main__":
    unittest.main()
