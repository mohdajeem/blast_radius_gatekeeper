"""Phase 4 tests: Markdown PR comment, JSON, JUnit XML, and GitHub Actions annotations."""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.models import (
    BlastRadiusReport,
    CallerImpact,
    ChangedSymbol,
    CloneAlert,
    DiffTestResult,
)
from blast_radius.reporters import (
    render_github_annotations,
    render_json,
    render_junit_xml,
    render_pr_markdown,
)


def _sample_report() -> BlastRadiusReport:
    return BlastRadiusReport(
        repo="/tmp/repo",
        base_ref="main",
        head_ref="feature",
        changed_files=["src/pricing.py"],
        changed_symbols=[ChangedSymbol(file="src/pricing.py", name="discount", start_line=10, end_line=20)],
        upstream_callers=[
            CallerImpact(file="src/checkout.py", symbol="total", line=5, hop_depth=1, observed=True, target_symbol="src/pricing.py::discount"),
        ],
        untouched_clones=[
            CloneAlert(file="src/legacy.py", symbol="old_discount", line=4, of_symbol="src/pricing.py::discount", shared_pairs=3, confidence_score=0.7),
        ],
        diff_test_results=[
            DiffTestResult(test_id="tests/test_checkout.py::test_member", outcome="NEW_REGRESSION"),
            DiffTestResult(test_id="tests/test_legacy.py::test_old", outcome="PRE_EXISTING_FAILURE"),
        ],
        risk_score=85.0,
        verdict="BLOCK",
        verdict_reasons=["Detected 1 NEW_REGRESSION test failure(s)"],
        metrics={"targeted_test_files": 1, "total_suite_test_files": 4, "head_test_seconds": 0.4, "test_reduction_pct": 75.0},
    ).finalize()


def test_markdown_reporter_structure_and_marker():
    md = render_pr_markdown(_sample_report(), pr_id=42)
    assert "<!-- blast-radius-gatekeeper:pr-42 -->" in md
    assert "BLOCK" in md
    assert "New Regressions" in md
    assert "Untouched Duplicate Clones" in md
    assert "<details><summary>Upstream Callers (1)</summary>" in md
    assert "<details><summary>Pre-Existing Failures on Base (1)</summary>" in md


def test_json_junit_and_annotations():
    rep = _sample_report()
    parsed = json.loads(render_json(rep))
    assert parsed["verdict"] == "BLOCK"
    assert len(parsed["fingerprint"]) == 64

    xml_str = render_junit_xml(rep)
    root = ET.fromstring(xml_str)
    assert root.attrib["failures"] == "1"
    assert root.attrib["skipped"] == "1"

    ann = render_github_annotations(rep)
    assert "::error file=tests/test_checkout.py" in ann
    assert "::warning file=src/legacy.py,line=4::" in ann


def test_mermaid_visibility_pass_collapsed_vs_warn_block_open():
    rep_pass = BlastRadiusReport(
        repo="/tmp/repo",
        base_ref="main",
        head_ref="feat",
        changed_files=["src/a.py"],
        changed_symbols=[ChangedSymbol(file="src/a.py", name="fn_a", start_line=1, end_line=5)],
        diff_test_results=[DiffTestResult(test_id="tests/test_a.py::test_ok", outcome="PASSED")],
        verdict="PASS",
    ).finalize()
    md_pass = render_pr_markdown(rep_pass)
    assert "<details><summary>View Change Impact Flow (" in md_pass
    assert "<details open><summary>View Change Impact Flow" not in md_pass

    rep_block = _sample_report()
    md_block = render_pr_markdown(rep_block)
    assert "<details open><summary>View Change Impact Flow (" in md_block
    assert "NEW_REGRESSION" in md_block
    assert "same_pattern" in md_block

    rep_warn = _sample_report()
    rep_warn.verdict = "WARN"
    md_warn = render_pr_markdown(rep_warn)
    assert "<details open><summary>View Change Impact Flow (" in md_warn


def test_mermaid_12_node_cap_and_sanitization_and_determinism():
    callers = [
        CallerImpact(file="src/c.py", symbol=f"caller_{i}(a, b)[0] <T>;\n", line=i, hop_depth=1)
        for i in range(20)
    ]
    rep = BlastRadiusReport(
        repo="/tmp/repo",
        base_ref="main",
        head_ref="feat",
        changed_files=["src/a.py"],
        changed_symbols=[ChangedSymbol(file="src/a.py", name="foo(x, y)[0];\n", start_line=1, end_line=5)],
        upstream_callers=callers,
        verdict="WARN",
    ).finalize()

    md1 = render_pr_markdown(rep, pr_id=7)
    md2 = render_pr_markdown(rep, pr_id=7)
    assert md1 == md2
    assert 'N12["' in md1
    assert 'N13["' not in md1
    assert "additional downstream node(s) omitted" in md1
    # Verify unsafe Mermaid characters are stripped from node labels
    for line in md1.splitlines():
        if line.strip().startswith("N") and '["' in line:
            label = line.split('["', 1)[1].rsplit('"]', 1)[0]
            for ch in ("(", ")", "[", "]", "<", ">", ";", '"'):
                assert ch not in label


def test_mermaid_prefers_code_symbol_over_workflow_config_for_arrows():
    rep = BlastRadiusReport(
        repo="/tmp/repo",
        base_ref="main",
        head_ref="feat",
        changed_files=[".github/workflows/ci.yml", "src/app.py"],
        changed_symbols=[
            ChangedSymbol(file=".github/workflows/ci.yml", name="ci", kind="module_constant", start_line=1, end_line=5),
            ChangedSymbol(file="src/app.py", name="url_for", kind="function", start_line=10, end_line=20),
        ],
        diff_test_results=[DiffTestResult(test_id="tests/test_app.py::test_url", outcome="NEW_REGRESSION")],
        verdict="BLOCK",
    ).finalize()
    md = render_pr_markdown(rep)
    # N1 is .github/workflows/ci.yml, N2 is src/app.py::url_for, N3 is FAIL: ...
    assert 'N2 -->|"NEW_REGRESSION"| N3' in md
    assert 'N1 -->|"NEW_REGRESSION"| N3' not in md
