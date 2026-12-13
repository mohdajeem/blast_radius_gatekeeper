"""Differential base-vs-head targeted test & trace runner built on context_pack and dynamic_trace."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from api import context_pack
from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.models import BlastRadiusPolicy, BlastRadiusReport, DiffTestResult, TestTarget
from dynamic_trace.merge import load_trace, merge_trace
from language_config import ignore_dirs


def _count_total_test_files(repo: str) -> int:
    skip = ignore_dirs()
    total = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in skip]
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), repo).replace("\\", "/")
            if context_pack._is_test(rel) and context_pack._is_test_module(rel) and not context_pack._not_a_suite(rel):
                total += 1
    return total


def _is_non_suite_dir(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").lower().split("/")[:-1]
    return any(p in context_pack._NOT_A_SUITE_DIRS for p in parts)


def _discover_all_test_files(repo: str) -> List[str]:
    skip = ignore_dirs()
    out: List[str] = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in skip and d.lower() not in context_pack._NOT_A_SUITE_DIRS)
        for fn in sorted(files):
            rel = os.path.relpath(os.path.join(root, fn), repo).replace("\\", "/")
            if (
                context_pack._is_test(rel)
                and context_pack._is_test_module(rel)
                and not context_pack._not_a_suite(rel)
                and not _is_non_suite_dir(rel)
            ):
                out.append(rel)
    return out


def _discover_smoke_fallback(repo: str, limit: int = 3) -> List[str]:
    return _discover_all_test_files(repo)[:limit]


def _matching_files(changed_files: List[str], patterns: List[str]) -> List[str]:
    hits: List[str] = []
    for f in changed_files:
        low = f.lower()
        if any(pat.lower() in low for pat in patterns):
            hits.append(f)
    return sorted(set(hits))


def _matches_fallback_trigger(changed_files: List[str], triggers: List[str]) -> bool:
    return bool(_matching_files(changed_files, triggers))


def select_test_slice(
    report: BlastRadiusReport,
    max_files: int = 12,
    smoke_fallback: bool = True,
    policy: Optional[BlastRadiusPolicy] = None,
) -> List[str]:
    """Select targeted test files from graph, callers, coverage, and env/dependency invalidation rules."""
    pol = policy or BlastRadiusPolicy()
    selected: List[str] = []
    for t in report.impacted_tests:
        if (
            t.file
            and t.file not in selected
            and not context_pack._not_a_suite(t.file)
            and not _is_non_suite_dir(t.file)
        ):
            selected.append(t.file)

    inv_hits = _matching_files(report.changed_files, pol.invalidation_patterns)
    if inv_hits:
        report.metrics["invalidation_triggered"] = True
        report.metrics["invalidation_files"] = inv_hits
        report.metrics["invalidation_mode"] = pol.invalidation_mode
        if pol.invalidation_mode == "full_suite":
            all_tests = _discover_all_test_files(report.repo)
            for f in all_tests:
                if f not in selected:
                    selected.append(f)
                    report.impacted_tests.append(TestTarget(nodeid=f, file=f, reason="env_dependency_invalidation"))
            return selected

        smoke_candidates = list(pol.smoke_test_paths) or _discover_smoke_fallback(report.repo, limit=3)
        for f in smoke_candidates:
            if f not in selected and (Path(report.repo) / f).is_file():
                selected.append(f)
                report.impacted_tests.append(TestTarget(nodeid=f, file=f, reason="env_dependency_invalidation"))
        return selected[:max_files]

    trigger_hit = _matches_fallback_trigger(report.changed_files, pol.fallback_triggers)
    if not selected and report.untested_symbols and not trigger_hit:
        mode = pol.unmapped_change_mode
        report.metrics["unmapped_change_mode"] = mode
        if mode == "full_suite":
            all_tests = _discover_all_test_files(report.repo)
            for f in all_tests:
                if f not in selected:
                    selected.append(f)
                    report.impacted_tests.append(TestTarget(nodeid=f, file=f, reason="unmapped_code_full_suite"))
            report.metrics["unmapped_fallback_triggered"] = True
            msg = "0 mapped tests for modified symbol(s); executed full_suite fallback"
            if msg not in report.verdict_reasons:
                report.verdict_reasons.append(msg)
            return selected
        if mode == "smoke" and smoke_fallback:
            smoke_candidates = list(pol.smoke_test_paths) or _discover_smoke_fallback(report.repo, limit=3)
            for f in smoke_candidates:
                if f not in selected and (Path(report.repo) / f).is_file():
                    selected.append(f)
                    report.impacted_tests.append(TestTarget(nodeid=f, file=f, reason="unmapped_code_smoke_fallback"))
            report.metrics["unmapped_fallback_triggered"] = bool(selected)
            if selected:
                msg = "0 mapped tests for modified symbol(s); executed smoke fallback"
                if msg not in report.verdict_reasons:
                    report.verdict_reasons.append(msg)
            return selected[:max_files]
        if mode in ("warn_only", "block"):
            msg = f"0 tests executed (unmapped_change_mode={mode})"
            report.metrics["unmapped_test_skip_reason"] = msg
            if msg not in report.verdict_reasons:
                report.verdict_reasons.append(msg)
            return []

    if smoke_fallback and (not selected or trigger_hit):
        smoke_candidates = list(pol.smoke_test_paths) or _discover_smoke_fallback(report.repo, limit=3)
        reason = "config_schema_fallback" if trigger_hit else "smoke_fallback"
        for f in smoke_candidates:
            if f not in selected and (Path(report.repo) / f).is_file():
                selected.append(f)
                report.impacted_tests.append(TestTarget(nodeid=f, file=f, reason=reason))
    return selected[:max_files]


def _git_ok(repo: str, *args: str) -> Tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def ensure_base_ref_available(repo: str, base_ref: str, head_ref: str = "HEAD") -> Tuple[bool, str]:
    """Verify base_ref commit and merge-base exist; recover automatically from shallow clones."""
    if not base_ref:
        return True, ""
    eff_head = "HEAD" if head_ref in ("WORKING", "") else head_ref

    def _has_history() -> bool:
        has_base, _ = _git_ok(repo, "cat-file", "-e", f"{base_ref}^{{commit}}")
        if not has_base:
            return False
        has_mb, _ = _git_ok(repo, "merge-base", base_ref, eff_head)
        return has_mb

    if _has_history():
        return True, ""

    # Attempt targeted shallow fetch first, then --unshallow fallback so triple-dot diffs work
    _git_ok(repo, "fetch", "--no-tags", "--depth=1", "origin", base_ref)
    if _has_history():
        return True, ""

    is_shallow, shallow_out = _git_ok(repo, "rev-parse", "--is-shallow-repository")
    if is_shallow and shallow_out.lower() == "true":
        _git_ok(repo, "fetch", "--no-tags", "--unshallow", "origin")
    else:
        _git_ok(repo, "fetch", "--no-tags", "origin")

    if _has_history():
        return True, ""

    return (
        False,
        f"Base ref '{base_ref}' is unavailable in shallow clone; set 'fetch-depth: 0' in actions/checkout.",
    )


def _prune_worktrees(repo: str) -> None:
    subprocess.run(
        ["git", "-C", repo, "worktree", "prune"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )


def _run_in_worktree(
    repo: str,
    ref: str,
    test_files: List[str],
    test_command: Optional[str],
    timeout: int,
) -> Dict[str, Any]:
    tmp_dir = tempfile.mkdtemp(prefix="brg_wt_")
    added = False
    try:
        ok_ref, ref_err = ensure_base_ref_available(repo, ref, head_ref=ref)
        if not ok_ref:
            return {"status": "unavailable", "error": ref_err}
        # Clear any stale worktree entries left behind by interrupted CI runs
        _prune_worktrees(repo)
        proc = subprocess.run(
            ["git", "-C", repo, "worktree", "add", "--detach", tmp_dir, ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if proc.returncode != 0:
            return {"status": "unavailable", "error": (proc.stderr or proc.stdout).strip()}
        added = True
        existing_files = [f for f in test_files if (Path(tmp_dir) / f.split("::", 1)[0]).is_file()]
        if not existing_files:
            return {"status": "ran", "exit": 0, "passed": [], "failed": [], "seconds": 0.0}
        extra_pp = [p for p in (str(Path(tmp_dir) / "src"), tmp_dir) if Path(p).is_dir()]
        return context_pack.run_tests(tmp_dir, existing_files, test_command, timeout=timeout, extra_pythonpath=extra_pp)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "unavailable", "error": str(exc)}
    finally:
        if added:
            subprocess.run(
                ["git", "-C", repo, "worktree", "remove", "--force", tmp_dir],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
            )
        _prune_worktrees(repo)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def classify_differential_results(
    head_run: Dict[str, Any],
    base_run: Dict[str, Any],
) -> List[DiffTestResult]:
    """Classify each test into NEW_REGRESSION, FIXED_FAILURE, PRE_EXISTING_FAILURE, or PASSED."""
    head_passed = set(head_run.get("passed") or [])
    head_failed = set(head_run.get("failed") or [])
    base_passed = set(base_run.get("passed") or [])
    base_failed = set(base_run.get("failed") or [])

    all_tests = sorted(head_passed | head_failed | base_passed | base_failed)
    results: List[DiffTestResult] = []
    for tid in all_tests:
        if tid in head_failed:
            if tid in base_failed:
                results.append(DiffTestResult(test_id=tid, outcome="PRE_EXISTING_FAILURE"))
            else:
                results.append(DiffTestResult(test_id=tid, outcome="NEW_REGRESSION"))
        elif tid in head_passed:
            if tid in base_failed:
                results.append(DiffTestResult(test_id=tid, outcome="FIXED_FAILURE"))
            else:
                results.append(DiffTestResult(test_id=tid, outcome="PASSED"))
    return results


def record_and_merge_trace(
    repo: str,
    graph: Dict[str, Any],
    test_files: List[str],
    out_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Run dynamic_trace.trace_pytest on targeted tests and fold observed edges into the graph."""
    if not test_files:
        return None
    trace_out = out_path or str(Path(repo) / ".semantic_cache" / "blast_radius" / "trace.json")
    src_dir = str(Path(__file__).resolve().parents[1])
    cmd = [
        sys.executable,
        "-m",
        "dynamic_trace.trace_pytest",
        repo,
        *test_files,
        "--out",
        trace_out,
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=300,
    )
    if proc.returncode not in (0, 1) or not Path(trace_out).is_file():
        return None
    trace = load_trace(trace_out)
    return merge_trace(graph, trace, repo_root=repo)


def _retry_failed_node(
    repo: str,
    head_ref: str,
    test_id: str,
    test_files: List[str],
    test_command: Optional[str],
    timeout: int,
    retries: int,
) -> bool:
    """Re-run a single failing test node up to `retries` times on head; return True if any attempt passes."""
    if retries <= 0:
        return False

    if "::" in test_id:
        target_file = test_id.split("::", 1)[0]
        targets = [test_id] if (Path(repo) / target_file).is_file() else test_files
    elif (Path(repo) / test_id).is_file():
        targets = [test_id]
    else:
        # JS/TS node --test TAP parser reports test title rather than file path; re-run matching file(s)
        targets = list(test_files)

    for _ in range(retries):
        if head_ref in ("WORKING", ""):
            res = context_pack.run_tests(repo, targets, test_command, timeout=timeout)
        else:
            res = _run_in_worktree(repo, head_ref, targets, test_command, timeout=timeout)
        if res.get("status") == "ran" and res.get("exit") == 0 and not res.get("failed"):
            return True
        # For pytest node runs, exit==0 or test_id absent from failed means this node passed
        if res.get("status") == "ran" and res.get("exit") == 0 and test_id not in (res.get("failed") or []):
            return True
    return False


def run_differential_tests(
    report: BlastRadiusReport,
    analyzer: Optional[BlastRadiusAnalyzer] = None,
    test_command: Optional[str] = None,
    timeout: int = 300,
    max_files: int = 12,
    smoke_fallback: bool = True,
    retry_regressions: int = 0,
    collect_dynamic_edges: bool = True,
) -> BlastRadiusReport:
    """Execute targeted test slice on head and clean base worktree, classify outcomes, and re-score."""
    t0 = time.perf_counter()
    active_analyzer = analyzer or BlastRadiusAnalyzer()
    test_files = select_test_slice(
        report,
        max_files=max_files,
        smoke_fallback=smoke_fallback,
        policy=active_analyzer.policy,
    )
    total_suite_files = _count_total_test_files(report.repo)
    report.metrics["total_suite_test_files"] = total_suite_files
    report.metrics["targeted_test_files"] = len(test_files)
    if total_suite_files > 0:
        report.metrics["test_reduction_pct"] = round(
            max(0.0, (1.0 - (len(test_files) / total_suite_files)) * 100.0), 1
        )
    else:
        report.metrics["test_reduction_pct"] = 0.0

    if not test_files:
        report.metrics["diff_runner_status"] = "no_tests_selected"
        return report.finalize()

    has_jsts = any(
        Path(f).suffix.lower() in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
        for f in test_files
    )
    v8_dir = tempfile.mkdtemp(prefix="brg_v8_") if (collect_dynamic_edges and has_jsts) else None
    prev_v8 = os.environ.get("NODE_V8_COVERAGE")
    try:
        if v8_dir:
            os.environ["NODE_V8_COVERAGE"] = v8_dir
        if report.head_ref in ("WORKING", ""):
            head_run = context_pack.run_tests(report.repo, test_files, test_command, timeout=timeout)
        else:
            head_run = _run_in_worktree(report.repo, report.head_ref, test_files, test_command, timeout=timeout)
    finally:
        if v8_dir:
            if prev_v8 is None:
                os.environ.pop("NODE_V8_COVERAGE", None)
            else:
                os.environ["NODE_V8_COVERAGE"] = prev_v8
            try:
                from blast_radius.coverage_fusion import parse_v8_coverage_dir, upsert_dynamic_edges

                label = test_files[0] if len(test_files) == 1 else "node --test"
                v8_edges = parse_v8_coverage_dir(report.repo, v8_dir, test_label=label)
                if v8_edges:
                    upsert_dynamic_edges(report.repo, v8_edges)
                    report.metrics["dynamic_edges_upserted"] = len(v8_edges)
            finally:
                shutil.rmtree(v8_dir, ignore_errors=True)

    base_run = _run_in_worktree(report.repo, report.base_ref, test_files, test_command, timeout=timeout)

    head_s = float(head_run.get("seconds") or 0.0)
    base_s = float(base_run.get("seconds") or 0.0)
    report.metrics["head_test_seconds"] = round(head_s, 3)
    report.metrics["base_test_seconds"] = round(base_s, 3)
    report.metrics["diff_runner_total_seconds"] = round(time.perf_counter() - t0, 3)
    report.metrics["head_run_status"] = head_run.get("status", "unknown")
    report.metrics["base_run_status"] = base_run.get("status", "unknown")

    if total_suite_files > len(test_files) and len(test_files) > 0 and head_s > 0:
        avg_per_file = head_s / len(test_files)
        report.metrics["estimated_time_saved_s"] = round(avg_per_file * (total_suite_files - len(test_files)), 2)

    if head_run.get("status") == "ran" and base_run.get("status") == "ran":
        report.diff_test_results = classify_differential_results(head_run, base_run)
        if retry_regressions > 0:
            for item in report.diff_test_results:
                if item.outcome == "NEW_REGRESSION":
                    if _retry_failed_node(
                        report.repo,
                        report.head_ref,
                        item.test_id,
                        test_files,
                        test_command,
                        timeout=timeout,
                        retries=retry_regressions,
                    ):
                        item.outcome = "FLAKY_WARN"
                        item.message = "Passed on retry after initial failure"
        report.metrics["new_regressions"] = sum(1 for r in report.diff_test_results if r.outcome == "NEW_REGRESSION")
        report.metrics["flaky_warnings"] = sum(1 for r in report.diff_test_results if r.outcome == "FLAKY_WARN")
        report.metrics["pre_existing_failures"] = sum(
            1 for r in report.diff_test_results if r.outcome == "PRE_EXISTING_FAILURE"
        )
        report.metrics["fixed_failures"] = sum(1 for r in report.diff_test_results if r.outcome == "FIXED_FAILURE")
        report.metrics["passed_tests"] = sum(1 for r in report.diff_test_results if r.outcome == "PASSED")
    elif head_run.get("status") == "ran":
        # Base unavailable; treat head failures conservatively
        report.diff_test_results = [
            DiffTestResult(test_id=t, outcome="NEW_REGRESSION") for t in sorted(head_run.get("failed") or [])
        ] + [DiffTestResult(test_id=t, outcome="PASSED") for t in sorted(head_run.get("passed") or [])]
        if retry_regressions > 0:
            for item in report.diff_test_results:
                if item.outcome == "NEW_REGRESSION":
                    if _retry_failed_node(
                        report.repo,
                        report.head_ref,
                        item.test_id,
                        test_files,
                        test_command,
                        timeout=timeout,
                        retries=retry_regressions,
                    ):
                        item.outcome = "FLAKY_WARN"
                        item.message = "Passed on retry after initial failure"
        report.metrics["new_regressions"] = sum(1 for r in report.diff_test_results if r.outcome == "NEW_REGRESSION")
        report.metrics["flaky_warnings"] = sum(1 for r in report.diff_test_results if r.outcome == "FLAKY_WARN")

    active_analyzer = active_analyzer or BlastRadiusAnalyzer()
    score, verdict, reasons = active_analyzer.score_and_verdict(report)
    if head_run.get("status") == "ran" and head_run.get("exit") not in (0, None) and not head_run.get("failed"):
        report.metrics["head_run_unusable"] = True
        reasons.append(
            f"Targeted test command exited with code {head_run.get('exit')} without reporting test results (collection/setup error)"
        )
        if verdict == "PASS":
            verdict = "WARN"
    report.risk_score = score
    report.verdict = verdict
    report.verdict_reasons = reasons
    return report.finalize()
