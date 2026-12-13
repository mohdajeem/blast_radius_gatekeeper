#!/usr/bin/env python3
"""
Standalone real-repo runner for CI PR Blast-Radius Gatekeeper.

Logs both to stdout and to a timestamped log file under `logs/`, and saves
JSON + Markdown reports for inspection.

Examples:
    python tests/blast_radius/run_real_repo_check.py --repo C:\\temp\\flask-test --base HEAD~1 --head HEAD
    python tests/blast_radius/run_real_repo_check.py --repo C:\\temp\\flask-test --base HEAD --head WORKING --run-tests
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from blast_radius.analyzer import BlastRadiusAnalyzer  # noqa: E402
from blast_radius.cache_manager import incremental_update_for_diff, warm_cache  # noqa: E402
from blast_radius.diff_runner import run_differential_tests  # noqa: E402
from blast_radius.models import load_policy  # noqa: E402
from blast_radius.reporters import render_json, render_pr_markdown  # noqa: E402


def _setup_logger(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("blast_radius.real_repo")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def _auto_test_command(repo: Path) -> str | None:
    """Detect target repo's own .venv pytest if present so external dependencies resolve."""
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python", "venv/Scripts/python.exe", "venv/bin/python"):
        cand = repo / rel
        if cand.is_file():
            return f'"{cand}" -m pytest -q -p no:cacheprovider -rfE {{files}}'
    return None


def main(argv: list[str] | None = None) -> int:
    default_repo = _ROOT / "bench" / ".repos" / "pallets__flask"
    parser = argparse.ArgumentParser(description="Run Blast-Radius Gatekeeper on a real repository with full logging.")
    parser.add_argument("--repo", default=str(default_repo), help="Path to target git repository")
    parser.add_argument("--base", default="HEAD~1", help="Base git ref/SHA (default: HEAD~1)")
    parser.add_argument("--head", default="HEAD", help="Head git ref/SHA or WORKING (default: HEAD)")
    parser.add_argument("--policy", default="", help="Optional path to blast_radius_policy.yaml")
    parser.add_argument("--run-tests", action="store_true", help="Run differential base-vs-head targeted tests")
    parser.add_argument("--test-command", default="", help="Override test command template with {files}")
    parser.add_argument("--timeout", type=int, default=180, help="Per-run test timeout in seconds")
    parser.add_argument("--force-rebuild", action="store_true", help="Force cold rebuild of .semantic_cache")
    parser.add_argument("--log-dir", default=str(_ROOT / "logs"), help="Directory for log and report artifacts")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"ERROR: Repository directory not found: {repo}", file=sys.stderr)
        return 2

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = Path(args.log_dir).resolve()
    log_file = log_dir / f"real_repo_{repo.name}_{ts}.log"
    json_out = log_dir / f"real_repo_{repo.name}_{ts}.json"
    md_out = log_dir / f"real_repo_{repo.name}_{ts}.md"

    log = _setup_logger(log_file)
    log.info("Starting Blast-Radius Gatekeeper real-repo check")
    log.info("Repo: %s | Base: %s | Head: %s", repo, args.base, args.head)
    log.info("Log file: %s", log_file)

    policy_path = Path(args.policy) if args.policy else (repo / "blast_radius_policy.yaml")
    if not policy_path.is_file():
        policy_path = _ROOT / "blast_radius_policy.yaml"
    policy = load_policy(policy_path)
    log.info("Loaded policy from: %s (max_caller_depth=%d)", policy_path, policy.max_caller_depth)

    t0 = time.perf_counter()
    warm_meta = warm_cache(str(repo), base_ref=args.base, force_rebuild=args.force_rebuild)
    log.info("Cache warm complete in %.2fs (key=%s)", warm_meta["elapsed_seconds"], warm_meta["cache_key"])

    inc_meta = incremental_update_for_diff(str(repo), base_ref=args.base, head_ref=args.head)
    log.info(
        "Incremental graph sync in %.2fs (functions_indexed=%d, mode=%s)",
        inc_meta["elapsed_seconds"],
        inc_meta["functions_indexed"],
        inc_meta["mode"],
    )

    analyzer = BlastRadiusAnalyzer(policy=policy)
    report = analyzer.analyze(str(repo), base_ref=args.base, head_ref=args.head)
    log.info(
        "Static blast-radius analysis done in %.2fs | changed_files=%d | changed_symbols=%d | callers=%d | clones=%d | impacted_tests=%d",
        report.metrics.get("analysis_seconds", 0.0),
        len(report.changed_files),
        len(report.changed_symbols),
        len(report.upstream_callers),
        len(report.untouched_clones),
        len(report.impacted_tests),
    )

    if args.run_tests:
        test_cmd = args.test_command or _auto_test_command(repo)
        log.info("Running differential base-vs-head tests (command=%s)...", test_cmd or "auto")
        report = run_differential_tests(
            report,
            analyzer=analyzer,
            test_command=test_cmd,
            timeout=args.timeout,
        )
        for status_label, key in (("Head", "head_run_status"), ("Base", "base_run_status")):
            st = report.metrics.get(key)
            if st in ("unavailable", "timeout"):
                log.error("%s test run %s", status_label, st)

        log.info(
            "Differential tests complete in %.2fs | targeted=%s/%s (%.1f%% reduction) | new_regressions=%s | pre_existing=%s",
            report.metrics.get("diff_runner_total_seconds", 0.0),
            report.metrics.get("targeted_test_files", 0),
            report.metrics.get("total_suite_test_files", 0),
            report.metrics.get("test_reduction_pct", 0.0),
            report.metrics.get("new_regressions", 0),
            report.metrics.get("pre_existing_failures", 0),
        )
        for res in report.diff_test_results:
            if res.outcome == "NEW_REGRESSION":
                log.error("NEW_REGRESSION: %s", res.test_id)
            elif res.outcome == "PRE_EXISTING_FAILURE":
                log.warning("PRE_EXISTING_FAILURE: %s", res.test_id)
            elif res.outcome == "FIXED_FAILURE":
                log.info("FIXED_FAILURE: %s", res.test_id)

    for clone in report.untouched_clones:
        log.warning(
            "UNTOUCHED_CLONE: %s::%s (line %d, confidence=%.2f, matches %s)",
            clone.file,
            clone.symbol,
            clone.line,
            clone.confidence_score,
            clone.of_symbol,
        )
    for tf in report.taint_flows:
        log.warning("TAINT_FLOW [%s]: %s -> %s", tf.severity, tf.source, tf.sink)

    json_out.write_text(render_json(report), encoding="utf-8")
    md_out.write_text(render_pr_markdown(report, pr_id="local"), encoding="utf-8")

    verdict_log = log.error if report.verdict == "BLOCK" else (log.warning if report.verdict == "WARN" else log.info)
    verdict_log("VERDICT: %s | RISK SCORE: %.2f/100 | FINGERPRINT: %s", report.verdict, report.risk_score, report.fingerprint[:12])
    for reason in report.verdict_reasons:
        verdict_log("  Reason: %s", reason)
    log.info("Saved JSON report: %s", json_out)
    log.info("Saved Markdown summary: %s", md_out)
    log.info("Total wall time: %.2fs", time.perf_counter() - t0)
    return 1 if report.verdict == "BLOCK" else 0


if __name__ == "__main__":
    raise SystemExit(main())
