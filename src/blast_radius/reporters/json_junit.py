"""Machine-readable JSON, JUnit XML, and GitHub Actions workflow command reporters."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import List

from blast_radius.models import BlastRadiusReport


def render_json(report: BlastRadiusReport, indent: int = 2) -> str:
    return json.dumps(report.to_dict(), indent=indent, sort_keys=True)


def render_junit_xml(report: BlastRadiusReport) -> str:
    if not report.fingerprint:
        report.finalize()

    suite = ET.Element(
        "testsuite",
        attrib={
            "name": "blast-radius-gatekeeper",
            "tests": str(max(1, len(report.diff_test_results))),
            "failures": str(sum(1 for t in report.diff_test_results if t.outcome == "NEW_REGRESSION")),
            "skipped": str(
                sum(1 for t in report.diff_test_results if t.outcome in ("PRE_EXISTING_FAILURE", "FLAKY_WARN"))
            ),
        },
    )

    if not report.diff_test_results:
        tc = ET.SubElement(suite, "testcase", attrib={"classname": "blast_radius", "name": "gate_verdict"})
        if report.verdict == "BLOCK":
            fail = ET.SubElement(tc, "failure", attrib={"message": "; ".join(report.verdict_reasons)})
            fail.text = "\n".join(report.verdict_reasons)
    else:
        for res in report.diff_test_results:
            tc = ET.SubElement(
                suite,
                "testcase",
                attrib={"classname": "differential_test", "name": res.test_id, "time": str(res.duration_s)},
            )
            if res.outcome == "NEW_REGRESSION":
                fail = ET.SubElement(tc, "failure", attrib={"message": "NEW_REGRESSION"})
                fail.text = res.message or "Passed on base, failed on head"
            elif res.outcome in ("PRE_EXISTING_FAILURE", "FLAKY_WARN"):
                ET.SubElement(tc, "skipped", attrib={"message": res.outcome})

    return ET.tostring(suite, encoding="unicode")


def render_github_annotations(report: BlastRadiusReport) -> str:
    """Emit GitHub Actions workflow commands (::error / ::warning) for impacted locations."""
    lines: List[str] = []
    for c in report.untouched_clones:
        lines.append(
            f"::warning file={c.file},line={max(1, c.line)}::Untouched duplicate clone '{c.symbol}' "
            f"(confidence {c.confidence_score}) matches changed '{c.of_symbol}'."
        )
    for c in report.upstream_callers:
        if c.hop_depth == 1:
            lines.append(
                f"::notice file={c.file},line={max(1, c.line)}::Direct 1-hop caller '{c.symbol}' "
                f"impacted by '{c.target_symbol}'."
            )
    for sb in report.signature_breaks:
        f_part = sb.function.split("::", 1)[0].strip()
        lines.append(f"::warning file={f_part},line=1::Signature break in '{sb.function}' ({sb.callers_count} caller(s))")
    unmapped_mode = (report.metrics or {}).get("unmapped_change_mode")
    unmapped_level = "::error" if (report.verdict == "BLOCK" and unmapped_mode == "block") else "::warning"
    for sym in report.untested_symbols:
        f_part = sym.split("::", 1)[0].strip()
        extra = f" ({report.metrics['unmapped_test_skip_reason']})" if (report.metrics or {}).get("unmapped_test_skip_reason") else ""
        lines.append(f"{unmapped_level} file={f_part},line=1::Modified symbol '{sym}' has 0 mapped tests{extra}")
    for ca in report.cochange_alerts:
        lines.append(
            f"::warning file={ca.file},line=1::Modified '{ca.file}' without frequent co-change partner '{ca.partner_file}'"
        )
    for t in report.diff_test_results:
        if t.outcome == "NEW_REGRESSION":
            test_file = t.test_id.split("::", 1)[0]
            lines.append(f"::error file={test_file},line=1::NEW_REGRESSION in {t.test_id}")
        elif t.outcome == "FLAKY_WARN":
            test_file = t.test_id.split("::", 1)[0]
            lines.append(f"::warning file={test_file},line=1::FLAKY_WARN (passed on retry) in {t.test_id}")
    if report.verdict == "BLOCK" and not any(t.outcome == "NEW_REGRESSION" for t in report.diff_test_results):
        for sym in report.changed_symbols[:3]:
            lines.append(
                f"::error file={sym.file},line={max(1, sym.start_line)}::Blast-radius gate BLOCK "
                f"(score {report.risk_score}/100)"
            )
    return "\n".join(lines) + ("\n" if lines else "")
