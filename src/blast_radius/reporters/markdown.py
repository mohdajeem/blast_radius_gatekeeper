"""Deterministic GitHub PR Comment & Job Summary Markdown reporter."""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

from blast_radius.models import BlastRadiusReport

_MAX_MERMAID_NODES = 12
_UNSAFE_MERMAID_CHARS = re.compile(r'["\[\]()<>;\r\n]+')

_BADGES = {
    "PASS": "PASS (Low Risk)",
    "WARN": "WARN (Review Recommended)",
    "BLOCK": "BLOCK (Gate Failed)",
}


def _sanitize_label(text: str, max_len: int = 48) -> str:
    cleaned = _UNSAFE_MERMAID_CHARS.sub(" ", str(text or ""))
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned or "node"


def _render_impact_mermaid(report: BlastRadiusReport) -> str:
    """Build a deterministic, 12-node-capped Mermaid flowchart LR for the PR blast radius."""
    has_content = bool(
        report.changed_symbols
        or report.upstream_callers
        or report.signature_breaks
        or report.untouched_clones
        or report.diff_test_results
        or report.impacted_tests
    )
    if not has_content:
        return ""

    # Ordered node specs: (key, label, style_class)
    nodes: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
    edges: List[Tuple[str, str, str]] = []
    omitted_keys: set[Tuple[str, str]] = set()

    def _ensure_node(key: Tuple[str, str], label: str, style: str) -> str | None:
        if key in nodes:
            return nodes[key][0]
        if len(nodes) >= _MAX_MERMAID_NODES:
            omitted_keys.add(key)
            return None
        nid = f"N{len(nodes) + 1}"
        nodes[key] = (nid, _sanitize_label(label), style)
        return nid

    def _add_edge(src_id: str | None, dst_id: str | None, edge_lbl: str) -> None:
        if src_id and dst_id and (src_id, dst_id, edge_lbl) not in edges:
            edges.append((src_id, dst_id, edge_lbl))

    # 1. Root changed nodes (changed_symbols, or changed_files fallback)
    root_ids: List[str] = []
    preferred_root_id: str | None = None
    if report.changed_symbols:
        for sym in report.changed_symbols:
            nid = _ensure_node(("changed", f"{sym.file}::{sym.name}"), f"{sym.file}::{sym.name}", "changed")
            if nid:
                root_ids.append(nid)
                if preferred_root_id is None and sym.kind in ("function", "method", "class"):
                    preferred_root_id = nid
    else:
        for cf in report.changed_files:
            nid = _ensure_node(("changed", cf), cf, "changed")
            if nid:
                root_ids.append(nid)

    primary_root = preferred_root_id or (root_ids[0] if root_ids else None)

    # 2. Prioritize high-risk paths first: NEW_REGRESSION & SignatureBreakAlert
    for sb in report.signature_breaks:
        nid = _ensure_node(("sig", sb.function), f"SIG BREAK: {sb.function}", "danger")
        _add_edge(primary_root, nid, "signature")

    new_regs = [t for t in report.diff_test_results if t.outcome == "NEW_REGRESSION"]
    for t in new_regs:
        nid = _ensure_node(("test", t.test_id), f"FAIL: {t.test_id}", "danger")
        _add_edge(primary_root, nid, "NEW_REGRESSION")

    # 3. Warnings: FLAKY_WARN & untouched clones
    flaky_warns = [t for t in report.diff_test_results if t.outcome == "FLAKY_WARN"]
    for t in flaky_warns:
        nid = _ensure_node(("test", t.test_id), f"FLAKY: {t.test_id}", "warn")
        _add_edge(primary_root, nid, "FLAKY_WARN")

    for c in report.untouched_clones:
        nid = _ensure_node(("clone", f"{c.file}::{c.symbol}"), f"CLONE: {c.file}::{c.symbol}", "warn")
        _add_edge(primary_root, nid, "same_pattern")

    # 4. Upstream callers & pre-existing failures
    caller_ids: List[str] = []
    for caller in report.upstream_callers:
        nid = _ensure_node(("caller", f"{caller.file}::{caller.symbol}"), f"{caller.file}::{caller.symbol}", "default")
        if nid:
            caller_ids.append(nid)
        target_entry = nodes.get(("changed", caller.target_symbol)) if caller.target_symbol else None
        target_id = target_entry[0] if target_entry else primary_root
        _add_edge(nid, target_id, f"hop {caller.hop_depth}")

    pre_existing = [t for t in report.diff_test_results if t.outcome == "PRE_EXISTING_FAILURE"]
    for t in pre_existing:
        nid = _ensure_node(("test", t.test_id), f"BASE FAIL: {t.test_id}", "warn")
        _add_edge(caller_ids[0] if caller_ids else primary_root, nid, "PRE_EXISTING")

    # 5. Remaining tests (PASSED / FIXED_FAILURE / impacted_tests)
    other_tests = [t for t in report.diff_test_results if t.outcome in ("PASSED", "FIXED_FAILURE")]
    if other_tests:
        for t in other_tests:
            nid = _ensure_node(("test", t.test_id), t.test_id, "default")
            _add_edge(caller_ids[0] if caller_ids else primary_root, nid, t.outcome)
    elif not report.diff_test_results:
        for it in report.impacted_tests:
            nid = _ensure_node(("test", it.nodeid), it.nodeid, "default")
            _add_edge(caller_ids[0] if caller_ids else primary_root, nid, it.reason)

    if not nodes:
        return ""

    mermaid_lines: List[str] = ["```mermaid", "flowchart LR"]
    for _key, (nid, lbl, _style) in nodes.items():
        mermaid_lines.append(f'  {nid}["{lbl}"]')
    for src_id, dst_id, edge_lbl in edges:
        mermaid_lines.append(f'  {src_id} -->|"{_sanitize_label(edge_lbl, 24)}"| {dst_id}')

    mermaid_lines.append("  classDef changed fill:#1f6feb,stroke:#1f6feb,color:#ffffff")
    mermaid_lines.append("  classDef warn fill:#d29922,stroke:#d29922,color:#ffffff")
    mermaid_lines.append("  classDef danger fill:#cf222e,stroke:#cf222e,color:#ffffff")
    for _key, (nid, _lbl, style) in nodes.items():
        if style in ("changed", "warn", "danger"):
            mermaid_lines.append(f"  class {nid} {style}")
    mermaid_lines.append("```")

    test_count = len(report.diff_test_results) if report.diff_test_results else len(report.impacted_tests)
    tag = "<details open>" if report.verdict in ("WARN", "BLOCK") else "<details>"
    out = [
        f"{tag}<summary>View Change Impact Flow ({len(nodes)} nodes · {test_count} tests)</summary>",
        "",
        "\n".join(mermaid_lines),
    ]
    if omitted_keys:
        out.append("")
        out.append(f"_{len(omitted_keys)} additional downstream node(s) omitted_")
    out.extend(["", "</details>", ""])
    return "\n".join(out)


def render_pr_markdown(report: BlastRadiusReport, pr_id: str | int = "latest") -> str:
    """Render deterministic PR comment / GITHUB_STEP_SUMMARY Markdown with collapsible details."""
    if not report.fingerprint:
        report.finalize()

    lines: List[str] = [
        f"<!-- blast-radius-gatekeeper:pr-{pr_id} -->",
        f"## Blast-Radius Gatekeeper: **{_BADGES.get(report.verdict, report.verdict)}**",
        "",
        f"- **Risk Score:** `{report.risk_score}/100` | **Fingerprint:** `{report.fingerprint[:12]}`",
        (
            f"- **Impact Summary:** `{len(report.changed_symbols)}` changed symbol(s), "
            f"`{len(report.upstream_callers)}` upstream caller(s), "
            f"`{len(report.untouched_clones)}` untouched clone(s), "
            f"`{len(report.impacted_tests)}` targeted test(s)"
        ),
    ]

    m = report.metrics or {}
    if m.get("targeted_test_files") is not None and m.get("total_suite_test_files"):
        ran = m["targeted_test_files"]
        total = m["total_suite_test_files"]
        secs = m.get("head_test_seconds", 0.0)
        red = m.get("test_reduction_pct", 0.0)
        lines.append(
            f"- **CI Savings:** Ran `{ran}` of `{total}` test file(s) in `{secs}s` (`{red}%` suite reduction)"
        )
    elif m.get("unmapped_test_skip_reason"):
        lines.append(f"- **Test Execution:** `{m['unmapped_test_skip_reason']}`")

    lines.append("")
    if report.verdict_reasons:
        lines.append("### Gate Verdict Reasons")
        for r in report.verdict_reasons:
            lines.append(f"- {r}")
        lines.append("")

    mermaid_block = _render_impact_mermaid(report)
    if mermaid_block:
        lines.append(mermaid_block)

    # 1. Highlight NEW_REGRESSION failures first
    new_regs = [t for t in report.diff_test_results if t.outcome == "NEW_REGRESSION"]
    if new_regs:
        lines.append("### New Regressions (Passed on Base, Failed on Head)")
        for t in new_regs:
            lines.append(f"- `{t.test_id}`")
        lines.append("")

    # 1b. Highlight FLAKY_WARN (downgraded after passing on retry)
    flaky_warns = [t for t in report.diff_test_results if t.outcome == "FLAKY_WARN"]
    if flaky_warns:
        lines.append("### Flaky Warnings (Failed Initially, Passed on Retry)")
        for t in flaky_warns:
            lines.append(f"- `{t.test_id}` ({t.message or 'passed on retry'})")
        lines.append("")

    # 2. Untouched duplicate clones
    if report.untouched_clones:
        lines.append("### Untouched Duplicate Clones (`same_pattern`)")
        for c in report.untouched_clones:
            lines.append(
                f"- `{c.file}::{c.symbol}` (line {c.line}, confidence `{c.confidence_score}`, matches `{c.of_symbol}`)"
            )
        lines.append("")

    # 3. Taint / impact flows
    if report.taint_flows:
        lines.append("### Taint & Impact Flows")
        for tf in report.taint_flows:
            lines.append(f"- **[{tf.severity}]** `{tf.source}` -> `{tf.sink}`")
        lines.append("")

    # 3b. Signature breaks
    if report.signature_breaks:
        lines.append("### Un-Updated Signature Breaks")
        for sb in report.signature_breaks:
            if sb.removed:
                lines.append(f"- `{sb.function}` was removed but still has `{sb.callers_count}` call site(s)")
            else:
                lines.append(
                    f"- `{sb.function}` changed `({', '.join(sb.before)})` -> `({', '.join(sb.after)})` "
                    f"with `{sb.callers_count}` caller(s)"
                )
        lines.append("")

    # 3c. Untested symbols & missing co-change partners
    if report.untested_symbols:
        lines.append("### Untested Modified Symbols (0% Mapped Coverage)")
        if m.get("unmapped_fallback_triggered"):
            lines.append(
                f"_Fallback executed (`unmapped_change_mode={m.get('unmapped_change_mode', 'smoke')}`): "
                "no graph/coverage test reached these symbols, so smoke/suite fallback tests ran._"
            )
        elif m.get("unmapped_test_skip_reason"):
            lines.append(f"_{m['unmapped_test_skip_reason']}_")
        for sym in report.untested_symbols:
            lines.append(f"- `{sym}`")
        lines.append("")

    if report.cochange_alerts:
        lines.append("### Missing Git Co-Change Partners")
        for ca in report.cochange_alerts:
            lines.append(
                f"- `{ca.file}` is frequently modified with `{ca.partner_file}` "
                f"({ca.co_change_count} commits, `{int(ca.confidence * 100)}%`)"
            )
        lines.append("")

    # 4. Collapsible upstream caller tree & runtime trace edges
    if report.upstream_callers:
        lines.append(f"<details><summary>Upstream Callers ({len(report.upstream_callers)})</summary>\n")
        for c in report.upstream_callers:
            obs = " [runtime-observed]" if c.observed else ""
            lines.append(
                f"- Hop `{c.hop_depth}`: `{c.file}::{c.symbol}` (line {c.line}, confidence `{c.confidence}`{obs})"
            )
        lines.append("\n</details>\n")

    # 5. Collapsible pre-existing failures
    pre_existing = [t for t in report.diff_test_results if t.outcome == "PRE_EXISTING_FAILURE"]
    if pre_existing:
        lines.append(f"<details><summary>Pre-Existing Failures on Base ({len(pre_existing)})</summary>\n")
        for t in pre_existing:
            lines.append(f"- `{t.test_id}`")
        lines.append("\n</details>\n")

    return "\n".join(lines).strip() + "\n"
