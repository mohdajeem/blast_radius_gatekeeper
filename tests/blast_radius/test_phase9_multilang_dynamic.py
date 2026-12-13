"""Phase 9 multi-language dynamic fusion tests: V8 JSON, Go coverprofile, Java JaCoCo, lcov, and dynamic_edges.json."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.coverage_fusion import (
    map_dynamic_edges_to_tests,
    parse_go_coverprofile,
    parse_jacoco_xml,
    parse_lcov,
    upsert_dynamic_edges,
)
from blast_radius.diff_runner import run_differential_tests
from blast_radius.models import BlastRadiusPolicy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_live_v8_coverage_populates_dynamic_edges_and_survives_pr_edit(tmp_path: Path):
    repo = tmp_path / "ts_dyn_app"
    (repo / "src").mkdir(parents=True)
    (repo / "test").mkdir(parents=True)
    (repo / "package.json").write_text(
        '{"name": "ts_dyn_app", "type": "module", "scripts": {"test": "node --test"}}\n',
        encoding="utf-8",
    )
    (repo / "src" / "pricing.ts").write_text(
        textwrap.dedent("""\
        export function discount(amount: number, member: boolean): number {
          const rate: number = member ? 0.1 : 0.0;
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )
    (repo / "test" / "dispatch.test.ts").write_text(
        textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import * as pricing from '../src/pricing.ts';

        test('dynamic dispatch discount', () => {
          const fnName = 'dis' + 'count';
          assert.strictEqual((pricing as any)[fnName](100, true), 90);
        });
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    # Initial benign edit so run_differential_tests executes test/dispatch.test.ts and records V8 coverage
    (repo / "src" / "pricing.ts").write_text(
        textwrap.dedent("""\
        export function discount(amount: number, member: boolean): number {
          const rate: number = member ? 0.1 : 0.0; // warm
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report1 = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    report1 = run_differential_tests(report1, analyzer=analyzer, timeout=30, collect_dynamic_edges=True)
    assert report1.metrics.get("dynamic_edges_upserted", 0) >= 1

    store_file = repo / ".semantic_cache" / "dynamic_edges.json"
    assert store_file.is_file()
    store_data = json.loads(store_file.read_text(encoding="utf-8"))
    assert any(e["source_file"] == "src/pricing.ts" for e in store_data["edges"])

    # Commit this state, then make a new PR edit to line 2 (file_hash changes on disk!)
    _git(repo, "add", "src/pricing.ts")
    _git(repo, "commit", "-m", "warmed")
    (repo / "src" / "pricing.ts").write_text(
        textwrap.dedent("""\
        export function discount(amount: number, member: boolean): number {
          const rate: number = member ? 0.2 : 0.0;
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )

    # map_dynamic_edges_to_tests MUST still match cached base edges even though disk file_hash changed
    targets = map_dynamic_edges_to_tests(str(repo), {"src/pricing.ts": [2]})
    assert any(t.file == "test/dispatch.test.ts" and t.observed and t.reason == "dynamic_edge_store" for t in targets)


def test_upsert_prunes_stale_file_hash_edges(tmp_path: Path):
    repo = tmp_path / "prune_repo"
    (repo / "src").mkdir(parents=True)
    a_file = repo / "src" / "a.py"
    b_file = repo / "src" / "b.py"
    a_file.write_text("x = 1\n", encoding="utf-8")
    b_file.write_text("y = 1\n", encoding="utf-8")

    upsert_dynamic_edges(
        str(repo),
        [
            {"source_file": "src/a.py", "lines": [1], "test": "tests/test_a.py", "lang": "python"},
            {"source_file": "src/b.py", "lines": [1], "test": "tests/test_b.py", "lang": "python"},
        ],
    )

    # Modify a.py so its old edge becomes stale, then upsert only b.py's fresh edge
    a_file.write_text("x = 2\n", encoding="utf-8")
    res = upsert_dynamic_edges(
        str(repo),
        [{"source_file": "src/b.py", "lines": [1, 2], "test": "tests/test_b.py", "lang": "python"}],
    )
    srcs = {e["source_file"] for e in res["edges"]}
    assert "src/a.py" not in srcs
    assert "src/b.py" in srcs


def test_go_coverprofile_java_jacoco_and_lcov_adapters(tmp_path: Path):
    repo = tmp_path / "poly_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "src" / "main" / "java" / "shop").mkdir(parents=True)

    # Go with go.mod module prefix stripping
    (repo / "go.mod").write_text("module github.com/acme/shop\n\ngo 1.22\n", encoding="utf-8")
    (repo / "pkg" / "calc.go").write_text("package pkg\nfunc Add(a, b int) int {\n\treturn a + b\n}\n", encoding="utf-8")
    (repo / "coverage.out").write_text(
        "mode: set\ngithub.com/acme/shop/pkg/calc.go:2.28,4.2 1 1\ngithub.com/acme/shop/pkg/calc.go:10.1,12.2 1 0\n",
        encoding="utf-8",
    )
    go_edges = parse_go_coverprofile(str(repo), repo / "coverage.out", test_label="pkg/calc_test.go")
    assert len(go_edges) == 1
    assert go_edges[0]["source_file"] == "pkg/calc.go"
    assert go_edges[0]["lines"] == [2, 3, 4]

    # Java JaCoCo XML
    (repo / "src" / "main" / "java" / "shop" / "Pricing.java").write_text(
        "package shop;\npublic class Pricing {\n  public int disc() { return 1; }\n}\n",
        encoding="utf-8",
    )
    (repo / "jacoco.xml").write_text(
        textwrap.dedent("""\
        <?xml version="1.0" encoding="UTF-8"?>
        <report name="shop">
          <package name="shop">
            <sourcefile name="Pricing.java">
              <line nr="3" mi="0" ci="1" mb="0" cb="0"/>
              <line nr="4" mi="1" ci="0" mb="0" cb="0"/>
            </sourcefile>
          </package>
        </report>
        """),
        encoding="utf-8",
    )
    java_edges = parse_jacoco_xml(str(repo), repo / "jacoco.xml", test_label="PricingTest")
    assert len(java_edges) == 1
    assert java_edges[0]["source_file"] == "src/main/java/shop/Pricing.java"
    assert java_edges[0]["lines"] == [3]

    # LCOV
    (repo / "lcov.info").write_text(
        "SF:pkg/calc.go\nDA:2,1\nDA:3,0\nend_of_record\n",
        encoding="utf-8",
    )
    lcov_edges = parse_lcov(str(repo), repo / "lcov.info", test_label="lcov_suite")
    assert len(lcov_edges) == 1
    assert lcov_edges[0]["lines"] == [2]
