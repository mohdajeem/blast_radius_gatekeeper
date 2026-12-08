#!/usr/bin/env python3
"""
mcp_context_pack / mcp_check_change on small git repositories, one per language (no model calls).

The fixture: `pricing.discount` is called by `checkout.total`; `legacy.old_discount` repeats its code;
tests/test_checkout.py exercises it through total(); tests/test_other.py has a test that already
fails on HEAD. The change under test breaks discount() -- check_change must name the changed
function, its caller, the covering test file, the untouched copy in legacy.py, and, running only
that test file, report the new failure as caused by the change and the old one as already failing.

The JavaScript and TypeScript fixtures repeat the same story and run their tests with Node's built-in
runner (node --test; Node 22.18+ runs .ts directly). Java: the graph checks, Maven detection, and the
Maven / Gradle / jest / vitest output parsers on recorded output (no JDK build tool needed).

Run:  python tests/test_context_pack.py      (needs git; a `python` with pytest on PATH -- or
      TEST_PYTHON=<python with pytest> -- and node 22.18+ for the JS/TS run checks)
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FILES = {
    "pyproject.toml": "[project]\nname = 'shop'\n",
    "shop/__init__.py": "",
    "shop/pricing.py": textwrap.dedent("""\
        class Rates:
            def __init__(self):
                self.member_rate = 0.1


        def discount(amount, member):
            rate = Rates().member_rate if member else 0.0
            reduced = amount - amount * rate
            reduced = max(reduced, 0.0)
            return round(reduced, 2)
        """),
    "shop/legacy.py": textwrap.dedent("""\
        def old_discount(amount, member):
            rate = 0.1 if member else 0.0
            reduced = amount - amount * rate
            reduced = max(reduced, 0.0)
            return round(reduced, 2)
        """),
    "shop/checkout.py": textwrap.dedent("""\
        from shop.pricing import discount


        def total(items, member=False):
            subtotal = sum(items)
            return discount(subtotal, member)
        """),
    "tests/__init__.py": "",
    "tests/test_checkout.py": textwrap.dedent("""\
        from shop.checkout import total


        def test_member_total():
            assert total([50, 50], member=True) == 90.0


        def test_guest_total():
            assert total([10, 5]) == 15.0
        """),
    "tests/test_other.py": textwrap.dedent("""\
        from shop.legacy import old_discount


        def test_known_broken():
            assert old_discount(10, False) == 11
        """),
}

BREAKING = ("    reduced = amount - amount * rate\n", "    reduced = amount + amount * rate\n")

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {str(detail)[:900]}"))


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def test_python():
    for py in [os.environ.get("TEST_PYTHON"), shutil.which("python"), shutil.which("python3"), sys.executable]:
        if py and subprocess.run([py, "-c", "import pytest"], capture_output=True).returncode == 0:
            return py
    return None


JS_FILES = {
    "package.json": '{"name": "shopjs", "type": "module"}\n',
    "src/pricing.js": textwrap.dedent("""\
        export class Rates {
          constructor() {
            this.memberRate = 0.1;
          }

          rateFor(member) {
            return member ? this.memberRate : 0;
          }
        }

        export function discount(amount, member) {
          const rate = new Rates().rateFor(member);
          const reduced = amount - amount * rate;
          const floored = Math.max(reduced, 0);
          return Math.round(floored * 100) / 100;
        }
        """),
    "src/legacy.js": textwrap.dedent("""\
        export function oldDiscount(amount, member) {
          const rate = member ? 0.1 : 0;
          const reduced = amount - amount * rate;
          const floored = Math.max(reduced, 0);
          return Math.round(floored * 100) / 100;
        }
        """),
    "src/checkout.js": textwrap.dedent("""\
        import { discount } from './pricing.js';

        export function total(items, member = false) {
          const subtotal = items.reduce((a, b) => a + b, 0);
          return discount(subtotal, member);
        }
        """),
    "test/checkout.test.js": textwrap.dedent("""\
        import { test, describe, it } from 'node:test';
        import assert from 'node:assert';
        import { total } from '../src/checkout.js';

        test('member total', () => {
          assert.strictEqual(total([50, 50], true), 90);
        });

        describe('guests', () => {
          it('pays full price', () => {
            assert.strictEqual(total([10, 5]), 15);
          });
        });
        """),
    "test/legacy.test.js": textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import { oldDiscount } from '../src/legacy.js';

        test('known broken', () => {
          assert.strictEqual(oldDiscount(10, false), 11);
        });
        """),
}

TS_FILES = {
    "package.json": '{"name": "shopts", "type": "module"}\n',
    "src/pricing.ts": textwrap.dedent("""\
        export class Rates {
          private memberRate: number = 0.1;

          rateFor(member: boolean): number {
            return member ? this.memberRate : 0;
          }
        }

        export function discount(amount: number, member: boolean): number {
          const rate = new Rates().rateFor(member);
          const reduced = amount - amount * rate;
          return Math.round(reduced * 100) / 100;
        }
        """),
    "test/pricing.test.ts": textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import { discount } from '../src/pricing.ts';

        test('member discount', () => {
          assert.strictEqual(discount(100, true), 90);
        });
        """),
}

JAVA_FILES = {
    "pom.xml": "<project><modelVersion>4.0.0</modelVersion><groupId>shop</groupId><artifactId>shop</artifactId><version>1</version></project>\n",
    "src/main/java/shop/BaseRates.java": "package shop;\n\npublic class BaseRates {\n}\n",
    "src/main/java/shop/Rates.java": textwrap.dedent("""\
        package shop;

        public class Rates extends BaseRates {
            public double rateFor(boolean member) {
                return member ? 0.1 : 0.0;
            }
        }
        """),
    "src/main/java/shop/Pricing.java": textwrap.dedent("""\
        package shop;

        public class Pricing {
            private final Rates rates = new Rates();

            public double discount(double amount, boolean member) {
                double rate = rates.rateFor(member);
                double reduced = amount - amount * rate;
                double floored = Math.max(reduced, 0.0);
                return Math.round(floored * 100) / 100.0;
            }
        }
        """),
    "src/main/java/shop/LegacyPricing.java": textwrap.dedent("""\
        package shop;

        public class LegacyPricing {
            public double oldDiscount(double amount, boolean member) {
                double rate = member ? 0.1 : 0.0;
                double reduced = amount - amount * rate;
                double floored = Math.max(reduced, 0.0);
                return Math.round(floored * 100) / 100.0;
            }
        }
        """),
    "src/main/java/shop/Checkout.java": textwrap.dedent("""\
        package shop;

        public class Checkout {
            private final Pricing pricing = new Pricing();

            public double total(double subtotal, boolean member) {
                return pricing.discount(subtotal, member);
            }
        }
        """),
    "src/test/java/shop/PricingTest.java": textwrap.dedent("""\
        package shop;

        import org.junit.jupiter.api.Test;
        import static org.junit.jupiter.api.Assertions.assertEquals;

        class PricingTest {
            @Test
            void memberDiscount() {
                assertEquals(90.0, new Pricing().discount(100, true));
            }
        }
        """),
}

# recorded runner output, for the parsers (no Maven / Gradle / jest / vitest needed)
MAVEN_OUT = """[INFO] Running shop.PricingTest
[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0, Time elapsed: 0.05 s <<< FAILURE! -- in shop.PricingTest
[ERROR] shop.PricingTest.memberDiscount -- Time elapsed: 0.01 s <<< FAILURE!
[ERROR] Failures:
[ERROR]   PricingTest.memberDiscount:9 expected: <90.0> but was: <110.0>
[INFO]
[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0
"""
GRADLE_OUT = "PricingTest > memberDiscount() FAILED\n    org.opentest4j.AssertionFailedError at PricingTest.java:9\n2 tests completed, 1 failed\n"
JEST_OUT = ("FAIL test/checkout.test.js\n  guests\n    x pays full price (3 ms)\n\n  ● guests › pays full price\n\n"
            "    expect(received).toBe(expected)\nTests:       1 failed, 1 passed, 2 total\n")
VITEST_OUT = (" FAIL  test/checkout.test.ts > guests > pays full price\nAssertionError: expected 16 to be 15\n"
              " Test Files  1 failed (1)\n      Tests  1 failed | 1 passed (2)\n")


def make_repo(files, prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    git(root, "init", "-q")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
    return root


def cleanup(root):
    try:
        from incremental_runtime.snapshot_manager import SnapshotManager
        SnapshotManager(str(root / ".semantic_cache")).wait()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(root, ignore_errors=True)


def edit(root, rel, old, new):
    p = root / rel
    text = p.read_text(encoding="utf-8")
    assert old in text, (rel, old)
    p.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def node_ok():
    node = shutil.which("node")
    if not node:
        return False
    v = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")
    return int(v[0]) > 22 or (int(v[0]) == 22 and int(v[1]) >= 18)


def javascript_tests(srv, cp):
    root = make_repo(JS_FILES, "ctxpack_js_")
    try:
        text = quiet(srv.mcp_context_pack, targets="src/pricing.js::discount", repo_path=str(root))
        check("JS pack: exact source", "export function discount(amount, member) {" in text, text)
        check("JS pack: call site in the caller", "src/checkout.js:5 (in total): return discount(subtotal, member);" in text, text)
        check("JS pack: what it calls (the method and the class it constructs)",
              "rateFor(member) {" in text and "export class Rates {" in text, text)
        check("JS pack: repeated code in legacy.js", "oldDiscount in file src/legacy.js" in text, text)
        check("JS pack: covering test source", "test('member total'" in text, text)
        method = quiet(srv.mcp_context_pack, targets="src/pricing.js::Rates.rateFor", repo_path=str(root))
        check("JS pack: where this.memberRate is set", "this.memberRate: set in Rates (src/pricing.js:3)" in method, method)

        edit(root, "src/pricing.js", "const reduced = amount - amount * rate;", "const reduced = amount + amount * rate;")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("JS check: changed function", [c["function"] for c in res["changed"]] == ["src/pricing.js :: discount"], res)
        check("JS check: caller listed", any("checkout.js :: total" in x for x in res["changed"][0]["callers"]), res)
        check("JS check: only the covering test file", res["test_files"] == ["test/checkout.test.js"], res["test_files"])
        check("JS check: untouched copy in legacy.js flagged",
              any(x["function"] == "oldDiscount" and x["unchanged_copies"] for x in res["same_pattern"]), res["same_pattern"])
        check("JS default test command: node --test (no framework in package.json)",
              cp.default_command(str(root), "javascript").startswith("node --test"), cp.default_command(str(root), "javascript"))
        if not node_ok():
            check("node 22.18+ available for the JS/TS run checks", False, shutil.which("node"))
            return
        out = quiet(srv.mcp_check_change, repo_path=str(root))
        check("JS run: the failure is reported as caused by the change",
              "BROKEN by this change" in out and "member total" in out.split("BROKEN by this change")[-1], out)
        check("JS run: the passing guest test is not reported", "pays full price" not in out.split("BROKEN by this change")[-1], out)
        git(root, "checkout", "-q", "--", "src/pricing.js")
        edit(root, "src/legacy.js", "const rate = member ? 0.1 : 0;", "const rate = member ? 0.1 : 0.0;")
        out2 = quiet(srv.mcp_check_change, repo_path=str(root))
        check("JS run: a test already failing on HEAD is not blamed",
              "Already failing on HEAD" in out2 and "known broken" in out2 and "No test newly fails" in out2, out2)
    finally:
        cleanup(root)


def typescript_tests(srv, cp):
    root = make_repo(TS_FILES, "ctxpack_ts_")
    try:
        text = quiet(srv.mcp_context_pack, targets="src/pricing.ts::Rates.rateFor", repo_path=str(root))
        check("TS pack: exact source", "rateFor(member: boolean): number {" in text, text)
        check("TS pack: where the field is declared",
              "this.memberRate: declared in Rates (src/pricing.ts:2): private memberRate: number = 0.1;" in text, text)
        check("TS pack: covering test source", "test('member discount'" in text, text)
        edit(root, "src/pricing.ts", "const reduced = amount - amount * rate;", "const reduced = amount + amount * rate;")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("TS check: changed function and its test file",
              [c["function"] for c in res["changed"]] == ["src/pricing.ts :: discount"] and res["test_files"] == ["test/pricing.test.ts"], res)
        if node_ok():
            out = quiet(srv.mcp_check_change, repo_path=str(root))
            check("TS run: node runs the .ts test and reports the break",
                  "BROKEN by this change" in out and "member discount" in out.split("BROKEN by this change")[-1], out)
        git(root, "checkout", "-q", "--", "src/pricing.ts")
        edit(root, "src/pricing.ts", "private memberRate: number = 0.1;", "private memberRate: number = 0.2;")
        res2 = quiet(cp.check_change, srv, str(root), None, run=False)
        check("TS check: a changed class field is found as Rates.memberRate",
              [c["function"] for c in res2["changed"]] == ["src/pricing.ts :: Rates.memberRate"], res2)
    finally:
        cleanup(root)


def java_tests(srv, cp):
    root = make_repo(JAVA_FILES, "ctxpack_java_")
    try:
        text = quiet(srv.mcp_context_pack, targets="src/main/java/shop/Pricing.java::Pricing.discount", repo_path=str(root))
        check("Java pack: exact source", "public double discount(double amount, boolean member) {" in text, text)
        check("Java pack: call site in the caller",
              "src/main/java/shop/Checkout.java:7 (in total): return pricing.discount(subtotal, member);" in text, text)
        check("Java pack: what it calls", "public double rateFor(boolean member) {" in text, text)
        check("Java pack: where the field it uses is declared",
              "rates: declared in Pricing (src/main/java/shop/Pricing.java:4): private final Rates rates = new Rates();" in text, text)
        check("Java pack: repeated code in LegacyPricing", "LegacyPricing.oldDiscount in file src/main/java/shop/LegacyPricing.java" in text, text)
        check("Java pack: covering test source", "void memberDiscount()" in text, text)
        rates = quiet(srv.mcp_context_pack, targets="src/main/java/shop/Rates.java::Rates.rateFor", repo_path=str(root))
        check("Java pack: class chain", "Class chain: Rates(BaseRates) -> BaseRates" in rates, rates)
        edit(root, "src/main/java/shop/Pricing.java", "double reduced = amount - amount * rate;", "double reduced = amount + amount * rate;")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("Java check: changed method", [c["function"] for c in res["changed"]] == ["src/main/java/shop/Pricing.java :: Pricing.discount"], res)
        check("Java check: only the covering test file", res["test_files"] == ["src/test/java/shop/PricingTest.java"], res["test_files"])
        check("Java check: untouched copy in LegacyPricing flagged",
              any(x["function"] == "LegacyPricing.oldDiscount" and x["unchanged_copies"] for x in res["same_pattern"]), res["same_pattern"])
        cmd = cp._fill(cp.default_command(str(root), "java"), res["test_files"])
        check("Java default test command: Maven, only the selected test class",
              cmd.split()[0] in ("mvn", "mvnw.cmd", "./mvnw") and "-Dtest=PricingTest " in cmd, cmd)
    finally:
        cleanup(root)


def parser_tests(cp):
    f, c = cp.parse_results(MAVEN_OUT)
    check("parse Maven: failing test and counts", f == ["PricingTest.memberDiscount"] and c.get("failed") == 1 and c.get("passed") == 1, (f, c))
    f, _ = cp.parse_results(GRADLE_OUT)
    check("parse Gradle: failing test", f == ["PricingTest > memberDiscount()"], f)
    f, c = cp.parse_results(JEST_OUT)
    check("parse jest: failing test and counts", f == ["guests › pays full price"] and c.get("failed") == 1, (f, c))
    f, _ = cp.parse_results(VITEST_OUT)
    check("parse vitest: failing test", f == ["test/checkout.test.ts > guests > pays full price"], f)
    pkg = Path(tempfile.mkdtemp(prefix="ctxpack_pkg_"))
    try:
        (pkg / "package.json").write_text('{"devDependencies": {"vitest": "^1"}}', encoding="utf-8")
        a = cp.default_command(str(pkg), "typescript")
        (pkg / "package.json").write_text('{"devDependencies": {"jest": "^29"}}', encoding="utf-8")
        b = cp.default_command(str(pkg), "javascript")
        check("JS/TS runner detected from package.json (vitest, jest)", a.startswith("npx vitest run") and b.startswith("npx jest"), (a, b))
    finally:
        shutil.rmtree(pkg, ignore_errors=True)


MONO_FILES = {
    "package.json": '{"name": "mono", "private": true, "workspaces": ["packages/*"]}\n',
    ".gitignore": "node_modules/\n",
    "packages/core/package.json": '{"name": "core", "type": "module"}\n',
    "packages/core/src/price.js": textwrap.dedent("""\
        import { round2 } from 'fmtlib';

        export function price(amount, member) {
          const rate = member ? 0.1 : 0;
          const reduced = amount - amount * rate;
          return round2(reduced);
        }
        """),
    "packages/core/test/price.test.js": textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import { price } from '../src/price.js';

        test('member price', () => {
          assert.strictEqual(price(100, true), 90);
        });

        test('guest price', () => {
          assert.strictEqual(price(100, false), 100);
        });
        """),
    "packages/web/package.json": '{"name": "web", "devDependencies": {"jest": "^29"}}\n',
    "packages/web/test/page.test.js": "test('renders', () => { expect(1).toBe(1); });\n",
}
# installed packages: in the package's own node_modules, ignored by git, so a clean checkout lacks them
MONO_INSTALLED = {
    "packages/core/node_modules/fmtlib/package.json": '{"name": "fmtlib", "type": "module", "main": "index.js"}\n',
    "packages/core/node_modules/fmtlib/index.js": "export function round2(x) {\n  return Math.round(x * 100) / 100;\n}\n",
}


def monorepo_tests(srv, cp):
    root = make_repo(MONO_FILES, "ctxpack_mono_")
    try:
        for rel, text in MONO_INSTALLED.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        check("monorepo: every node_modules folder found", [x.replace("\\", "/") for x in cp.node_modules_dirs(str(root))]
              == ["packages/core/node_modules"], cp.node_modules_dirs(str(root)))
        plan = cp._plan(str(root), ["packages/web/test/page.test.js"], None)
        check("monorepo: each package's own runner, run from its folder",
              len(plan) == 1 and plan[0][0].replace("\\", "/").endswith("packages/web")
              and plan[0][1] == "npx jest --ci test/page.test.js", plan)
        if not node_ok():
            return
        edit(root, "packages/core/src/price.js", "const reduced = amount - amount * rate;", "const reduced = amount + amount * rate;")
        out = quiet(srv.mcp_check_change, repo_path=str(root))
        check("monorepo run: from the package folder, with paths relative to it",
              "(in packages/core) node --test --test-reporter=tap test/price.test.js" in out, out)
        check("monorepo run: clean HEAD found the package's own node_modules and the break is the change's",
              "BROKEN by this change" in out and "member price" in out.split("BROKEN by this change")[-1]
              and "guest price" not in out.split("BROKEN by this change")[-1], out)
        check("monorepo run: the real node_modules is untouched after the clean-HEAD run",
              (root / "packages/core/node_modules/fmtlib/index.js").exists(), list((root / "packages/core").iterdir()))
        wt = subprocess.run(["git", "worktree", "list"], cwd=root, capture_output=True, text=True).stdout
        check("monorepo run: the temporary checkout was removed", len(wt.strip().splitlines()) == 1, wt)
    finally:
        cleanup(root)


def multimodule_tests(cp):
    m = Path(tempfile.mkdtemp(prefix="ctxpack_mods_"))
    g = Path(tempfile.mkdtemp(prefix="ctxpack_gradle_"))
    try:
        for rel in ("pom.xml", "core/pom.xml", "core/src/test/java/shop/PriceTest.java"):
            (m / rel).parent.mkdir(parents=True, exist_ok=True)
            (m / rel).write_text("x", encoding="utf-8")
        plan = cp._plan(str(m), ["core/src/test/java/shop/PriceTest.java"], None)
        check("Maven multi-module: built from the root for that module only",
              len(plan) == 1 and plan[0][0] == str(m) and " -pl core -am " in plan[0][1] and "-Dtest=PriceTest " in plan[0][1], plan)
        for rel in ("settings.gradle", "build.gradle", "svc/api/build.gradle", "svc/api/src/test/java/shop/ApiTest.java"):
            (g / rel).parent.mkdir(parents=True, exist_ok=True)
            (g / rel).write_text("x", encoding="utf-8")
        plan = cp._plan(str(g), ["svc/api/src/test/java/shop/ApiTest.java"], None)
        check("Gradle multi-project: the sub-project's test task", len(plan) == 1 and plan[0][1].endswith(" :svc:api:test --tests ApiTest"), plan)
    finally:
        shutil.rmtree(m, ignore_errors=True)
        shutil.rmtree(g, ignore_errors=True)
    after = {"status": "ran", "failed": ["member price"], "counts": {"passed": 1, "failed": 1}}
    cant = {"status": "ran", "failed": ["test/price.test.js"], "counts": {"passed": 0, "failed": 1}, "exit": 1}
    real = {"status": "ran", "failed": ["member price"], "counts": {"passed": 1, "failed": 1}}
    check("HEAD that ran nothing -> 'could not compare', not a verdict", cp.compare_runs(after, cant) == {"head_inconclusive": True},
          cp.compare_runs(after, cant))
    check("HEAD that ran -> a verdict", cp.compare_runs(after, real) == {"new_failures": [], "already_failing": ["member price"]},
          cp.compare_runs(after, real))
    quiet_ok = {"status": "ran", "failed": [], "counts": {}, "exit": 0}     # `mvn -q` prints nothing when all pass
    check("HEAD where everything passed quietly (mvn -q, exit 0) -> a verdict, not 'could not compare'",
          cp.compare_runs(after, quiet_ok) == {"new_failures": ["member price"], "already_failing": []}, cp.compare_runs(after, quiet_ok))
    broken_build = {"repo": "r", "note": "", "changed": [], "test_files": ["T.java"], "same_pattern": [], "run_unusable": True,
                    "run": {"status": "ran", "command": "./gradlew test", "exit": 1, "failed": [], "counts": {}, "seconds": 1.0,
                            "tail": "Cannot find a Java installation matching {languageVersion=17}"}}
    txt = cp.format_check(broken_build)
    check("a test command that failed before any test ran is reported as NOT run (never 'no test newly fails')",
          "The tests did NOT run" in txt and "languageVersion=17" in txt and "No test newly fails" not in txt, txt)
    f, c = cp.parse_results("OwnerTests > addPetAddsPersistedPet() FAILED\n12 tests completed, 2 failed\n")
    check("parse Gradle summary counts", c == {"failed": 2, "passed": 10} and f == ["OwnerTests > addPetAddsPersistedPet()"], (f, c))


MARKED_FILES = {
    "package.json": '{"name": "mk"}\n',
    "src/rules.js": textwrap.dedent(r"""        const inline = {
          del: /^~+(?=\S)([\s\S]*?\S)~+/,
          text: /^[^~]+/
        };
        inline.gfm = merge({}, inline, {
          del: /^~~(?=\S)([\s\S]*?\S)~~/
        });

        function merge(a, b, c) {
          return Object.assign(a, b, c);
        }

        module.exports = { inline };
        """),
    "src/Tokenizer.js": textwrap.dedent("""\
        module.exports = class Tokenizer {
          constructor(rules) {
            this.rules = rules;
          }

          del(src) {
            const cap = this.rules.inline.del.exec(src);
            if (cap) {
              return { type: 'del', text: cap[1] };
            }
          }
        };
        """),
    "test/tokenizer.test.js": textwrap.dedent("""\
        const Tokenizer = require('../src/Tokenizer.js');
        const { inline } = require('../src/rules.js');

        test('strikethrough', () => {
          expect(new Tokenizer({ inline }).del('~~a~~').text).toBe('a');
        });
        """),
}

P5_FILES = {
    "package.json": '{"name": "p5like"}\n',
    "src/webgl/p5.RendererGL.Immediate.js": textwrap.dedent("""\
        p5.RendererGL.prototype.endShape = function(mode) {
          const closed = mode === 'close';
          return closed;
        };
        """),
    "src/core/shape.js": textwrap.dedent("""\
        p5.prototype.ellipse = function(w) {
          return w;
        };
        """),
    # the tests load the built bundle, not src/: no import edge to the changed file
    "test/unit/webgl/p5.RendererGL.js": textwrap.dedent("""\
        suite('p5.RendererGL', function() {
          test('draws a closed shape', function() {
            myp5.createCanvas(10, 10, myp5.WEBGL);
            assert.ok(myp5.drawn());
          });
        });
        """),
    "test/unit/core/shape.js": textwrap.dedent("""\
        suite('shape', function() {
          test('ellipse', function() {
            assert.equal(myp5.ellipse(1), 1);
          });
        });
        """),
    "test/manual-test-examples/webgl/blendMode/sketch.js": textwrap.dedent("""\
        function setup() {
          createCanvas(10, 10, WEBGL);
        }
        """),
    "src/core/friendly_errors/fes_core.js": textwrap.dedent("""\
        function fesErrorMonitor(err) {
          return err.message;
        }
        """),
    "test/unit/core/error_helpers.js": textwrap.dedent("""\
        suite('Error Helpers', function() {
          test('reports the error', function() {
            assert.ok(myp5._fesReported());
          });
        });
        """),
}

# old marked: only a benchmark requires lib/marked.js; the spec runs through a global the graph cannot follow
BENCH_FILES = {
    "package.json": '{"name": "oldmarked", "main": "./lib/marked.js"}\n',
    "lib/marked.js": textwrap.dedent("""\
        function marked(src) {
          return src.trim();
        }

        module.exports = marked;
        """),
    "test/bench.js": textwrap.dedent("""\
        var marked = require('../lib/marked.js');
        function runBench() {
          for (var i = 0; i < 1000; i++) marked('# a');
        }
        runBench();
        """),
    "test/unit/marked-spec.js": textwrap.dedent("""\
        describe('marked', function() {
          it('trims', function() {
            expect(global.marked(' a ')).toBe('a');
          });
        });
        """),
}


def data_and_area_tests(srv, cp):
    root = make_repo(MARKED_FILES, "ctxpack_data_")
    try:
        text = quiet(srv.mcp_context_pack, targets="src/Tokenizer.js::Tokenizer.del", repo_path=str(root))
        check("pack shows the data the function reads, from rules.js", "Data it reads, defined elsewhere" in text
              and "src/rules.js:2  inline.del:" in text and "src/rules.js:6  inline.gfm.del:" in text, text)
        check("pack shows the regex itself and how to edit one property",
              "del: /^~~(?=\\S)([\\s\\S]*?\\S)~~/" in text and "'inline.gfm.del'" in text, text)
        check("data the function does not read is left out", "text: /^[^~]+/" not in text, text)
    finally:
        cleanup(root)
    root = make_repo(P5_FILES, "ctxpack_area_")
    try:
        edit(root, "src/webgl/p5.RendererGL.Immediate.js", "const closed = mode === 'close';", "const closed = mode !== 'close';")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("no test reaches the change: the same area's test file is selected (by file name first)",
              res.get("tests_by_area") and res["test_files"][:1] == ["test/unit/webgl/p5.RendererGL.js"]
              and "test/unit/core/shape.js" not in res["test_files"], res)
        check("the answer says the tests were chosen by area",
              "test files of the same area" in cp.format_check(res), cp.format_check(res))
        check("a demo sketch under manual-test-examples/ is not picked as a test",
              not any("manual-test-examples" in t for t in res["test_files"]), res["test_files"])
        git(root, "checkout", "-q", "--", ".")
        edit(root, "src/core/friendly_errors/fes_core.js", "return err.message;", "return err.stack;")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("no name or folder match: a test sharing a word is picked (friendly_errors -> error_helpers.js)",
              res["test_files"][:1] == ["test/unit/core/error_helpers.js"], res["test_files"])
    finally:
        cleanup(root)
    root = make_repo(BENCH_FILES, "ctxpack_bench_")
    try:
        edit(root, "lib/marked.js", "return src.trim();", "return src;")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("a benchmark the graph links to the change is dropped; the spec of the same name is run",
              res["test_files"] == ["test/unit/marked-spec.js"], res["test_files"])
    finally:
        cleanup(root)


def propagation_tests(srv, cp):
    # Python: discount() gains a parameter; checkout.total still calls the old form
    root = make_repo(FILES, "ctxpack_prop_py_")
    try:
        edit(root, "shop/pricing.py", "def discount(amount, member):", "def discount(amount, member, table):")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        prop = res.get("propagate") or []
        check("propagate (Python): a changed parameter list names the caller's line",
              any(p["function"] == "shop/pricing.py :: discount" and p["before"] == ["amount", "member"]
                  and p["after"] == ["amount", "member", "table"]
                  and any("shop/checkout.py:6" in x for x in p["call_sites"]) for p in prop), prop)
        text = cp.format_check(res)
        check("propagate (Python): the answer says to update the callers",
              "now takes (amount, member, table) instead of (amount, member)" in text and "update these too" in text, text)
        # a renamed function that source code still calls by its old name (callers in tests are left to
        # the test run; this lists source callers)
        git(root, "checkout", "-q", "--", "shop/pricing.py")
        edit(root, "shop/pricing.py", "def discount(amount, member):", "def apply_discount(amount, member):")
        res2 = quiet(cp.check_change, srv, str(root), None, run=False)
        gone = [p for p in res2.get("propagate") or [] if p.get("removed")]
        check("propagate (Python): a renamed function's remaining callers are listed",
              any(p["function"] == "shop/pricing.py :: discount" and any("shop/checkout.py:6" in x for x in p["call_sites"])
                  for p in gone), res2.get("propagate"))
    finally:
        cleanup(root)
    # an edit inside the body only: nothing to propagate
    root = make_repo(FILES, "ctxpack_prop_none_")
    try:
        edit(root, "shop/pricing.py", "    reduced = amount - amount * rate\n", "    reduced = amount - rate * amount\n")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        check("propagate: a body-only edit reports nothing to propagate", not res.get("propagate"), res.get("propagate"))
    finally:
        cleanup(root)
    # JavaScript: Rates.rateFor gains a parameter; discount() calls it
    root = make_repo(JS_FILES, "ctxpack_prop_js_")
    try:
        edit(root, "src/pricing.js", "  rateFor(member) {", "  rateFor(member, region) {")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        prop = res.get("propagate") or []
        check("propagate (JS): a changed method signature names the caller's line",
              any(p["function"] == "src/pricing.js :: Rates.rateFor" and p["after"] == ["member", "region"]
                  and any("src/pricing.js:12" in x for x in p["call_sites"]) for p in prop), prop)
    finally:
        cleanup(root)
    # Java: Pricing.discount gains a parameter; Checkout.total calls it
    root = make_repo(JAVA_FILES, "ctxpack_prop_java_")
    try:
        edit(root, "src/main/java/shop/Pricing.java", "public double discount(double amount, boolean member) {",
             "public double discount(double amount, boolean member, String region) {")
        res = quiet(cp.check_change, srv, str(root), None, run=False)
        prop = res.get("propagate") or []
        check("propagate (Java): a changed method signature names the caller's line",
              any(p["function"].endswith("Pricing.discount") and "String region" in p["after"]
                  and any("Checkout.java:7" in x for x in p["call_sites"]) for p in prop), prop)
    finally:
        cleanup(root)


OLD_MARKED_FILES = {
    "package.json": '{"name": "oldmarked", "main": "./lib/marked.js"}\n',
    "lib/marked.js": textwrap.dedent("""\
        function escape(html) {
          return html.replace(/&/g, '&amp;').replace(/</g, '&lt;');
        }

        function InlineLexer(links) {
          this.links = links;
        }

        InlineLexer.prototype.output = function(src) {
          return escape(src);
        };

        function marked(src) {
          return new InlineLexer({}).output(src);
        }

        module.exports = marked;
        """),
    "test/index.js": textwrap.dedent("""\
        var marked = require('../lib/marked.js');
        console.log(marked('a < b'));
        """),
}


def libdir_tests(srv, cp):
    from build_graph import is_bundle_path
    from api import locate_combined as LC
    root = make_repo(OLD_MARKED_FILES, "ctxpack_libdir_")
    newer = make_repo(JS_FILES, "ctxpack_libdir_src_")
    try:
        check("lib/ is the source when the repository has no src/ (old marked)",
              not is_bundle_path("lib/marked.js", str(root)), str(root))
        (newer / "lib").mkdir(exist_ok=True)
        check("lib/ is a built copy when the repository also has src/ (newer marked)",
              is_bundle_path("lib/marked.js", str(newer)), str(newer))
        check("a bundle file name is a copy either way", is_bundle_path("dist/marked.esm.js", str(root)))
        check("without a repository the old rule holds", is_bundle_path("lib/marked.js"))
        LC.set_repo_root(str(root))
        check("locate keeps old marked's lib/marked.js as a candidate file", not LC.is_test_any("lib/marked.js"))
        LC.set_repo_root(str(newer))
        check("locate still drops newer marked's built lib/", LC.is_test_any("lib/marked.js"))
        LC.set_repo_root(None)
        text = quiet(srv.mcp_context_pack, targets="lib/marked.js::marked", repo_path=str(root))
        check("the pack for old marked shows what marked() calls in lib/marked.js",
              "function marked(src) {" in text and "InlineLexer" in text, text)
        quiet(cp.ensure_graph, srv, str(root))
        check("old marked's lib/marked.js counts as source for callers and copies",
              "lib/marked.js" in cp._source_functions(srv), list(cp._source_functions(srv)))
    finally:
        cleanup(root)
        cleanup(newer)


def main():
    from api import mcp_server as srv
    from api import context_pack as cp
    root = Path(tempfile.mkdtemp(prefix="ctxpack_"))
    try:
        for rel, text in FILES.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        git(root, "init", "-q")
        git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
        git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
        os.environ["SEMANTIC_INDEX_TESTS"] = "1"

        # ---- the pack, from a known function (no model)
        with contextlib.redirect_stdout(io.StringIO()):
            text = srv.mcp_context_pack(targets="shop/pricing.py::discount", repo_path=str(root))
        check("pack has the function's exact source", "def discount(amount, member):" in text, text)
        check("pack shows the call site in the caller", "shop/checkout.py:6 (in total): return discount(subtotal, member)" in text, text)
        check("pack lists what it depends on (Rates.__init__)", "Calls:" in text and "Rates" in text, text)
        check("pack names the repeated code in legacy.py", "old_discount in file shop/legacy.py" in text, text)
        check("pack includes a covering test's source", "def test_member_total" in text, text)
        with contextlib.redirect_stdout(io.StringIO()):
            missing = srv.mcp_context_pack(targets="shop/nope.py::f", repo_path=str(root))
        check("unknown target -> a clear error", missing.startswith("error: none of the targets"), missing)
        with contextlib.redirect_stdout(io.StringIO()):
            method = srv.mcp_context_pack(targets="FUNCTION:shop/pricing.py:Rates.__init__", repo_path=str(root))
        check("FUNCTION:file:Class.method targets work", "self.member_rate = 0.1" in method, method)

        # ---- no change yet
        with contextlib.redirect_stdout(io.StringIO()):
            none = srv.mcp_check_change(repo_path=str(root), run_tests=False)
        check("check with a clean tree says so", "no change" in none, none)

        # ---- break discount() and check the change
        p = root / "shop/pricing.py"
        p.write_text(p.read_text(encoding="utf-8").replace(*BREAKING), encoding="utf-8", newline="\n")
        with contextlib.redirect_stdout(io.StringIO()):
            res = cp.check_change(srv, str(root), None, run=False)
        check("changed function found from git diff", [c["function"] for c in res["changed"]] == ["shop/pricing.py :: discount"], res)
        check("its caller is listed", any("checkout.py :: total" in x for x in res["changed"][0]["callers"]), res)
        check("covering test file selected (and only it)", res["test_files"] == ["tests/test_checkout.py"], res["test_files"])
        check("untouched copy flagged (legacy.old_discount still has the old line)",
              any(x["function"] == "old_discount" and x["unchanged_copies"] for x in res["same_pattern"]), res["same_pattern"])

        py = test_python()
        if not py:
            check("a python with pytest is available for the run checks", False, "set TEST_PYTHON")
        else:
            cmd = f'"{py}" -m pytest -q -p no:cacheprovider -rfE {{files}}'
            with contextlib.redirect_stdout(io.StringIO()):
                out = srv.mcp_check_change(repo_path=str(root), test_command=cmd)
            check("runs only the covering test file", "tests/test_checkout.py" in out and "test_other.py" not in out.split("Ran:")[-1].split("\n")[0], out)
            check("reports the failure as caused by the change",
                  "BROKEN by this change" in out and "tests/test_checkout.py::test_member_total" in out, out)
            check("guest test (rate 0, still passes) not reported as broken",
                  "test_guest_total" not in out.split("BROKEN by this change")[-1], out)

            # a change whose selected tests include one that already fails on HEAD
            q = root / "shop/legacy.py"
            q.write_text(q.read_text(encoding="utf-8").replace("rate = 0.1 if member else 0.0", "rate = 0.1 if member else 0"),
                         encoding="utf-8", newline="\n")
            git(root, "checkout", "-q", "--", "shop/pricing.py")
            with contextlib.redirect_stdout(io.StringIO()):
                out2 = srv.mcp_check_change(repo_path=str(root), test_command=cmd)
            check("a failure already on HEAD is not blamed on the change",
                  "Already failing on HEAD" in out2 and "test_known_broken" in out2 and "No test newly fails" in out2, out2)
            wt = subprocess.run(["git", "worktree", "list"], cwd=root, capture_output=True, text=True).stdout
            check("the temporary HEAD checkout was removed", len(wt.strip().splitlines()) == 1, wt)
    finally:
        try:
            from incremental_runtime.snapshot_manager import SnapshotManager
            SnapshotManager(str(root / ".semantic_cache")).wait()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(root, ignore_errors=True)
    javascript_tests(srv, cp)
    typescript_tests(srv, cp)
    java_tests(srv, cp)
    parser_tests(cp)
    monorepo_tests(srv, cp)
    multimodule_tests(cp)
    data_and_area_tests(srv, cp)
    propagation_tests(srv, cp)
    libdir_tests(srv, cp)
    print()
    if all(results):
        print(f"ALL {len(results)} CONTEXT PACK TESTS PASSED")
    else:
        print(f"{results.count(False)} of {len(results)} FAILED")
        sys.exit(1)


if __name__ == "__main__":
    main()
