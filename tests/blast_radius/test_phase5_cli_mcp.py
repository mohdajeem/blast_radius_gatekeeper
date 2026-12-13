"""Phase 5 tests: Unified CLI, MCP get_pr_blast_radius tool, and packaging files."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from api import mcp_server
from blast_radius.cli import main as cli_main


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _create_cli_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "cli_app"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "calc.py").write_text(
        textwrap.dedent("""\
        def add(a, b):
            return a + b
        """),
        encoding="utf-8",
    )
    (repo / "src" / "service.py").write_text(
        textwrap.dedent("""\
        from src.calc import add

        def compute(x):
            return add(x, 1)
        """),
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        textwrap.dedent("""\
        from src.service import compute

        def test_compute():
            assert compute(2) == 3
        """),
        encoding="utf-8",
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    (repo / "src" / "calc.py").write_text(
        textwrap.dedent("""\
        def add(a, b):
            return a + b + 0
        """),
        encoding="utf-8",
    )
    return repo


def test_cli_check_explain_and_cache_warm(tmp_path: Path, capsys):
    repo = _create_cli_repo(tmp_path)
    out_json = tmp_path / "report.json"

    rc_warm = cli_main(["cache-warm", "--repo", str(repo), "--base", "HEAD"])
    assert rc_warm == 0
    warm_out = json.loads(capsys.readouterr().out)
    assert "cache_key" in warm_out

    rc_check = cli_main(
        [
            "check",
            "--repo",
            str(repo),
            "--base",
            "HEAD",
            "--head",
            "WORKING",
            "--format",
            "json",
            "--out",
            str(out_json),
        ]
    )
    assert rc_check == 0
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep["verdict"] in ("PASS", "WARN", "BLOCK")
    assert any(s["name"] == "add" for s in rep["changed_symbols"])

    rc_exp = cli_main(["explain-symbol", "src/calc.py::add", "--repo", str(repo), "--format", "json"])
    assert rc_exp == 0
    exp = json.loads(capsys.readouterr().out)
    assert any(c["symbol"] == "compute" for c in exp["upstream_callers"])

    # Verify --format github-actions --out writes clean Markdown to file and annotations to stdout
    out_md = tmp_path / "summary.md"
    rc_gh = cli_main(
        [
            "check",
            "--repo",
            str(repo),
            "--base",
            "HEAD",
            "--head",
            "WORKING",
            "--format",
            "github-actions",
            "--out",
            str(out_md),
        ]
    )
    assert rc_gh == 0
    stdout_ann = capsys.readouterr().out
    md_body = out_md.read_text(encoding="utf-8")
    assert "::notice" in stdout_ann
    assert "::notice" not in md_body
    assert "<!-- blast-radius-gatekeeper:pr-latest -->" in md_body


def test_mcp_get_pr_blast_radius_and_packaging_files(tmp_path: Path):
    repo = _create_cli_repo(tmp_path)
    res = mcp_server.get_pr_blast_radius(repo_path=str(repo), base_ref="HEAD", head_ref="WORKING", run_tests=False)
    assert "verdict" in res
    assert "fingerprint" in res
    assert any(s["name"] == "add" for s in res["changed_symbols"])

    root = Path(__file__).resolve().parents[2]
    assert (root / "Dockerfile").is_file()
    assert (root / "action.yml").is_file()
    assert (root / ".github" / "workflows" / "blast-radius-gate.yml").is_file()
