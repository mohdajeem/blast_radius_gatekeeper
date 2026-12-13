"""Phase 9 tests: TypeScript & Java Tier 1 verification, plus Go & Rust test runner/parser support."""

from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from api import context_pack
from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.diff_runner import classify_differential_results, run_differential_tests
from blast_radius.models import BlastRadiusPolicy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_typescript_differential_runner_with_node_test(tmp_path: Path):
    repo = tmp_path / "ts_app"
    (repo / "src").mkdir(parents=True)
    (repo / "test").mkdir(parents=True)
    (repo / "package.json").write_text(
        '{"name": "ts_app", "type": "module", "scripts": {"test": "node --test"}}\n',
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
    (repo / "src" / "checkout.ts").write_text(
        textwrap.dedent("""\
        import { discount } from './pricing.ts';

        export function total(items: number[], member: boolean = false): number {
          const subtotal = items.reduce((a, b) => a + b, 0);
          return discount(subtotal, member);
        }
        """),
        encoding="utf-8",
    )
    (repo / "test" / "checkout.test.ts").write_text(
        textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import { total } from '../src/checkout.ts';

        test('ts member total', () => {
          assert.strictEqual(total([50, 50], true), 90);
        });
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    # Break discount in working tree
    (repo / "src" / "pricing.ts").write_text(
        textwrap.dedent("""\
        export function discount(amount: number, member: boolean): number {
          const rate: number = member ? 0.5 : 0.0;
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert any(s.name == "discount" for s in report.changed_symbols)
    assert any(c.symbol == "total" for c in report.upstream_callers)

    report = run_differential_tests(report, analyzer=analyzer, timeout=30)
    assert any(r.outcome == "NEW_REGRESSION" for r in report.diff_test_results)
    assert report.verdict == "BLOCK"


def test_java_ast_callgraph_maven_gradle_and_parse_results(tmp_path: Path):
    repo = tmp_path / "java_app"
    (repo / "src" / "main" / "java" / "shop").mkdir(parents=True)
    (repo / "src" / "test" / "java" / "shop").mkdir(parents=True)
    (repo / "pom.xml").write_text("<project><modelVersion>4.0.0</modelVersion></project>\n", encoding="utf-8")
    (repo / "src" / "main" / "java" / "shop" / "Pricing.java").write_text(
        textwrap.dedent("""\
        package shop;

        public class Pricing {
            public double discount(double amount, boolean member) {
                double rate = member ? 0.1 : 0.0;
                return amount - amount * rate;
            }
        }
        """),
        encoding="utf-8",
    )
    (repo / "src" / "main" / "java" / "shop" / "Checkout.java").write_text(
        textwrap.dedent("""\
        package shop;

        public class Checkout {
            private final Pricing pricing = new Pricing();

            public double total(double subtotal, boolean member) {
                return pricing.discount(subtotal, member);
            }
        }
        """),
        encoding="utf-8",
    )
    (repo / "src" / "test" / "java" / "shop" / "CheckoutTest.java").write_text(
        textwrap.dedent("""\
        package shop;

        public class CheckoutTest {
            public void testMemberTotal() {
                new Checkout().total(100.0, true);
            }
        }
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    (repo / "src" / "main" / "java" / "shop" / "Pricing.java").write_text(
        textwrap.dedent("""\
        package shop;

        public class Pricing {
            public double discount(double amount, boolean member) {
                double rate = member ? 0.5 : 0.0;
                return amount - amount * rate;
            }
        }
        """),
        encoding="utf-8",
    )

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert any("discount" in s.name for s in report.changed_symbols)
    assert any("total" in c.symbol for c in report.upstream_callers)
    assert any("CheckoutTest.java" in t.file for t in report.impacted_tests)

    mvn_cmd = context_pack.default_command(str(repo), "java")
    assert mvn_cmd is not None and "mvn" in mvn_cmd and "-Dtest={classes}" in mvn_cmd

    gradle_dir = tmp_path / "gradle_app"
    gradle_dir.mkdir()
    (gradle_dir / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    gradle_cmd = context_pack.default_command(str(gradle_dir), "java")
    assert gradle_cmd is not None and "gradle" in gradle_cmd

    # Verify Maven Surefire output parsing & differential classification
    base_out = textwrap.dedent("""\
    [ERROR]   LegacyTest.testKnownBroken:12
    Tests run: 3, Failures: 1, Errors: 0, Skipped: 0
    """)
    head_out = textwrap.dedent("""\
    [ERROR]   CheckoutTest.testMemberTotal:10
    [ERROR]   LegacyTest.testKnownBroken:12
    Tests run: 3, Failures: 2, Errors: 0, Skipped: 0
    """)
    base_failed, base_counts = context_pack.parse_results(base_out)
    head_failed, head_counts = context_pack.parse_results(head_out)
    assert base_counts["failed"] == 1
    assert head_counts["failed"] == 2
    diff_res = classify_differential_results({"failed": head_failed}, {"failed": base_failed})
    outcomes = {r.test_id: r.outcome for r in diff_res}
    assert outcomes["CheckoutTest.testMemberTotal"] == "NEW_REGRESSION"
    assert outcomes["LegacyTest.testKnownBroken"] == "PRE_EXISTING_FAILURE"


def test_go_and_rust_command_and_output_parsers(tmp_path: Path):
    assert context_pack.lang_of("pkg/calc.go") == "go"
    assert context_pack.lang_of("src/lib.rs") == "rust"
    assert context_pack.default_command(str(tmp_path), "go") == "go test -v ./..."
    assert context_pack.default_command(str(tmp_path), "rust") == "cargo test"

    go_out = textwrap.dedent("""\
    === RUN   TestPass
    --- PASS: TestPass (0.00s)
    === RUN   TestDiscountBroken
    --- FAIL: TestDiscountBroken (0.01s)
    FAIL
    """)
    go_failed, go_counts = context_pack.parse_results(go_out)
    assert go_failed == ["TestDiscountBroken"]
    assert go_counts == {"passed": 1, "failed": 1}

    rust_out = textwrap.dedent("""\
    running 2 tests
    test tests::test_ok ... ok
    test tests::test_discount_broken ... FAILED
    test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out
    """)
    rs_failed, rs_counts = context_pack.parse_results(rust_out)
    assert rs_failed == ["tests::test_discount_broken"]
    assert rs_counts == {"passed": 1, "failed": 1}
