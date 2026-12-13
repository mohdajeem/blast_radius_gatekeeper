"""Unified CLI for CI PR Blast-Radius Gatekeeper."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

# Ensure src/ is importable whether invoked as `python -m src.blast_radius.cli` or `python -m blast_radius.cli`
_SRC_DIR = str(Path(__file__).resolve().parents[1])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from blast_radius.analyzer import BlastRadiusAnalyzer  # noqa: E402
from blast_radius.cache_manager import warm_cache  # noqa: E402
from blast_radius.diff_runner import run_differential_tests  # noqa: E402
from blast_radius.models import load_policy  # noqa: E402
from blast_radius.reporters import (  # noqa: E402
    render_github_annotations,
    render_json,
    render_junit_xml,
    render_pr_markdown,
)


def _should_fail(verdict: str, fail_on: str) -> bool:
    levels = {x.strip().upper() for x in fail_on.split(",") if x.strip()}
    if not levels or "NONE" in levels:
        return False
    return verdict.upper() in levels


def _cmd_check(args: argparse.Namespace) -> int:
    repo = str(Path(args.repo).resolve())
    policy_path = args.policy or (Path(repo) / "blast_radius_policy.yaml")
    policy = load_policy(policy_path)
    analyzer = BlastRadiusAnalyzer(policy=policy)

    report = analyzer.analyze(
        repo=repo,
        base_ref=args.base,
        head_ref=args.head,
        trace_path=args.trace or None,
    )
    if args.run_tests:
        report = run_differential_tests(
            report,
            analyzer=analyzer,
            test_command=args.test_command or None,
            timeout=int(args.timeout),
            retry_regressions=int(args.retry_regressions),
        )

    fmt = args.format.lower()
    if fmt == "json":
        output = render_json(report)
    elif fmt == "markdown":
        output = render_pr_markdown(report, pr_id=args.pr_id)
    elif fmt == "junit":
        output = render_junit_xml(report)
    elif fmt == "github-actions":
        ann = render_github_annotations(report)
        md = render_pr_markdown(report, pr_id=args.pr_id)
        if args.out:
            if ann:
                sys.stdout.write(ann)
            output = md
        else:
            output = (ann + "\n" + md).strip() + "\n"
    else:
        output = render_json(report)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)

    return 1 if _should_fail(report.verdict, args.fail_on) else 0


def _cmd_explain(args: argparse.Namespace) -> int:
    repo = str(Path(args.repo).resolve())
    policy_path = args.policy or (Path(repo) / "blast_radius_policy.yaml")
    analyzer = BlastRadiusAnalyzer(policy=load_policy(policy_path))
    info = analyzer.explain_symbol(repo, args.symbol)
    if args.format == "json":
        sys.stdout.write(json.dumps(info, indent=2, sort_keys=True) + "\n")
    else:
        lines = [f"Symbol: {info['symbol']}"]
        lines.append(f"Upstream Callers ({len(info['upstream_callers'])}):")
        for c in info["upstream_callers"]:
            lines.append(f"  - [hop {c['hop_depth']}] {c['file']}::{c['symbol']} ({c['confidence']})")
        lines.append(f"Impacted Tests ({len(info['impacted_tests'])}):")
        for t in info["impacted_tests"]:
            lines.append(f"  - {t}")
        if info["taint_flows"]:
            lines.append(f"Taint Flows ({len(info['taint_flows'])}):")
            for tf in info["taint_flows"]:
                lines.append(f"  - [{tf['severity']}] {tf['source']} -> {tf['sink']}")
        sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _cmd_cache_warm(args: argparse.Namespace) -> int:
    meta = warm_cache(repo=args.repo, base_ref=args.base, force_rebuild=args.force)
    sys.stdout.write(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return 0


def _cmd_export_contracts(args: argparse.Namespace) -> int:
    import hashlib
    from api import context_pack
    from api import mcp_server as default_srv

    repo = str(Path(args.repo).resolve())
    context_pack.ensure_graph(default_srv, repo)
    graph, _ = context_pack._state(default_srv)
    contracts = []
    for f, fns in sorted((graph or {}).get("functions", {}).items()):
        if context_pack._is_test(f):
            continue
        for fn in fns or []:
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "")
            if not name or name.startswith("_"):
                continue
            contracts.append(
                {
                    "file": str(f).replace("\\", "/"),
                    "symbol": name,
                    "class": fn.get("class"),
                    "params": list(fn.get("params") or []),
                    "line": int(fn.get("start_line") or fn.get("line") or 0),
                }
            )
    contracts.sort(key=lambda c: (c["file"], c["line"], c["symbol"]))
    fp = hashlib.sha256(json.dumps(contracts, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    payload = {"repo": repo, "contract_count": len(contracts), "contract_fingerprint": fp, "contracts": contracts}
    out_text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(out_text, encoding="utf-8")
    else:
        sys.stdout.write(out_text)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="blast-radius",
        description="CI PR Blast-Radius Gatekeeper CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Analyze PR diff blast radius and optionally run differential tests")
    p_check.add_argument("--repo", default=".", help="Path to git repository")
    p_check.add_argument("--base", default="HEAD", help="Base git ref/SHA")
    p_check.add_argument("--head", default="WORKING", help="Head git ref/SHA or WORKING")
    p_check.add_argument("--policy", default="", help="Path to blast_radius_policy.yaml")
    p_check.add_argument("--trace", default="", help="Optional path to dynamic_trace trace.json")
    p_check.add_argument("--run-tests", action="store_true", help="Run targeted differential base-vs-head tests")
    p_check.add_argument("--test-command", default="", help="Override test command template with {files}")
    p_check.add_argument("--timeout", type=int, default=300, help="Timeout in seconds per base/head test subprocess")
    p_check.add_argument(
        "--retry-regressions",
        type=int,
        default=0,
        help="Re-run NEW_REGRESSION tests up to N times on head and downgrade passes to FLAKY_WARN",
    )
    p_check.add_argument("--fail-on", default="BLOCK", help="Comma-separated verdicts to fail on (e.g. BLOCK or WARN,BLOCK)")
    p_check.add_argument(
        "--format",
        choices=["json", "markdown", "junit", "github-actions"],
        default="markdown",
        help="Output format",
    )
    p_check.add_argument("--pr-id", default="latest", help="PR number/identifier for idempotent comment marker")
    p_check.add_argument("--out", default="", help="Write output to file instead of stdout")

    p_exp = sub.add_parser("explain-symbol", help="Explain upstream callers, taint flows, and tests for a symbol")
    p_exp.add_argument("symbol", help="Symbol spec (e.g. src/pricing.py::discount or discount)")
    p_exp.add_argument("--repo", default=".", help="Path to git repository")
    p_exp.add_argument("--policy", default="", help="Path to blast_radius_policy.yaml")
    p_exp.add_argument("--format", choices=["text", "json"], default="text")

    p_warm = sub.add_parser("cache-warm", help="Pre-build or incrementally update .semantic_cache")
    p_warm.add_argument("--repo", default=".", help="Path to git repository")
    p_warm.add_argument("--base", default="HEAD", help="Base git ref/SHA for cache key metadata")
    p_warm.add_argument("--force", action="store_true", help="Force full graph rebuild")

    p_exp_c = sub.add_parser("export-contracts", help="Export deterministic public symbol signature manifest")
    p_exp_c.add_argument("--repo", default=".", help="Path to git repository")
    p_exp_c.add_argument("--out", default="", help="Write JSON manifest to file instead of stdout")

    args = parser.parse_args(argv)
    if args.command == "check":
        return _cmd_check(args)
    if args.command == "explain-symbol":
        return _cmd_explain(args)
    if args.command == "cache-warm":
        return _cmd_cache_warm(args)
    if args.command == "export-contracts":
        return _cmd_export_contracts(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
