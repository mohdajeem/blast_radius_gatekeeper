"""keyword_search JS/TS additions (2026-10-24): stack-frame keywords and the JS "defines this name" bonus -- and
the Python path unchanged (compared with the committed version of the module, file by file)."""
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))
from api import keyword_search as kw  # noqa: E402

ISSUE_2576 = """Can't deploy with master branch: "Cannot read property 'endsWith' of null"
ServerlessError: Cannot read property 'endsWith' of null
    at sdk.request.then.catch (/home/ubuntu/.npm-global/lib/node_modules/serverless/lib/plugins/aws/lib/monitorStack.js:97:26)
    at tryCatcher (/home/ubuntu/.npm-global/lib/node_modules/serverless/node_modules/bluebird/js/release/util.js:16:23)
    at Promise._settlePromiseFromHandler (/home/ubuntu/.npm-global/lib/node_modules/serverless/node_modules/bluebird/js/release/promise.js:510:31)
"""


def test_js_frames_give_the_file_name():
    k = kw._js_frame_keywords(ISSUE_2576)
    assert k.get("monitorStack") == 3
    assert "request" in k and "sdk" in k
    assert "tryCatcher" not in k and "Promise" not in k
    assert "monitorStack" not in kw._weighted_keywords(ISSUE_2576)       # what was lost before


@pytest.mark.parametrize("line", [
    "function foo(a) {", "export default function foo(a) {", "export function foo(a: string): number {",
    "  foo(a, b) {", "  async foo() {", "  private foo(a: string): void {", "  static foo<T>(x: T) {",
    "  foo: function (a) {", "Lexer.prototype.foo = function (src) {", "const foo = (a) => a", "export const foo = x => x",
    "exports.foo = function () {", "class foo {", "export interface foo {", "type foo = string"])
def test_js_def_matches_definitions(line):
    assert kw._js_def_re("foo").search(line)


@pytest.mark.parametrize("line", ["  foo(a, b);", "  return foo(x);", "  if (foo(x)) {", "  const y = foo(1);",
                                  "  bar.foo(a);", "  // call foo(a) {", "  foofoo(a) {", "  barfoo(a) {"])
def test_js_def_ignores_calls(line):
    assert not kw._js_def_re("foo").search(line)


def _repo(files):
    d = Path(tempfile.mkdtemp()) / "r"
    for rel, text in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text, encoding="utf-8")
    return d


def test_js_definer_ranks_above_callers():
    d = _repo({
        "lib/plugins/aws/lib/monitorStack.js": "module.exports = {\n  monitorStack(action, cfData) {\n"
                                               "    return status.endsWith('FAILED');\n  },\n};\n",
        "lib/deploy.js": "const m = require('./plugins/aws/lib/monitorStack');\nfunction deploy() {\n"
                         "  return this.monitorStack('update', x);\n}\n",
        "lib/remove.js": "function remove() {\n  return this.monitorStack('delete', y);\n}\n"})
    files, used = kw.find_candidate_files(d, ISSUE_2576, max_files=3, exts=kw.JS_EXTS)
    assert files[0] == "lib/plugins/aws/lib/monitorStack.js", files
    assert "monitorStack" in used


def _committed_module():
    root = SRC.parent
    text = subprocess.run(["git", "show", "HEAD:src/api/keyword_search.py"], cwd=str(root), capture_output=True,
                          text=True, encoding="utf-8").stdout
    if not text:
        pytest.skip("no committed keyword_search.py to compare with")
    path = Path(tempfile.mkdtemp()) / "keyword_search_head.py"
    path.write_text(text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("keyword_search_head", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_python_path_unchanged():
    old = _committed_module()
    d = _repo({
        "pkg/core.py": "def separability_matrix(m):\n    return m\n\nclass Blueprint:\n    pass\n",
        "pkg/util.py": "from pkg.core import separability_matrix\n\ndef helper():\n    return separability_matrix(1)\n",
        "pkg/js_like.py": "# at foo (lib/bar.js:1:2)\ndef bar():\n    return 1\n",
        "web/app.js": "function separability_matrix() {}\n"})
    for issue in ("`separability_matrix` is wrong for nested `Blueprint`",
                  'Traceback:\n  File "/usr/lib/python3/pkg/core.py", line 2, in separability_matrix\n',
                  ISSUE_2576 + "\nalso `bar` in Blueprint"):
        assert kw.find_candidate_files(d, issue, max_files=10) == old.find_candidate_files(d, issue, max_files=10)
        assert kw._weighted_keywords(issue) == old._weighted_keywords(issue)


@pytest.mark.parametrize("rel,expected", [
    ("lib/Serverless.test.js", True), ("src/Foo.spec.ts", True), ("src/__tests__/a.js", True),
    ("types/index.d.ts", True), ("src/Button.stories.tsx", True), ("test/fixtures/x.js", True),
    ("lib/Serverless.js", False), ("src/compiler/compile/nodes/Element.ts", False), ("src/testing.js", False)])
def test_js_not_source(rel, expected):
    assert kw._js_not_source(rel) is expected


def test_js_test_files_take_no_keyword_slot():
    d = _repo({"lib/monitorStack.js": "function monitorStack() { return x.endsWith('A'); }\n",
               "lib/monitorStack.test.js": "describe('monitorStack', () => { monitorStack(); monitorStack(); });\n"})
    files, _ = kw.find_candidate_files(d, ISSUE_2576, max_files=5, exts=kw.JS_EXTS)
    assert files == ["lib/monitorStack.js"], files
