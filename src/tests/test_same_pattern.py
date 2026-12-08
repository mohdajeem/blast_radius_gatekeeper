"""Same-pattern siblings: a LOCAL_EDIT query also returns functions in the target's file that
repeat its code, and nothing that merely shares a docstring.

Fixture shaped like scikit-learn's optics_.py (scikit-learn-14496): two functions carry the
same two buggy lines, a third shares only a numpy-style docstring header, a fourth only a
trivial `return` line. Bodies are kept long because a small file comes back whole and would
hide what the selection does.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.mcp_server import mcp_build_graph, mcp_query_context  # noqa: E402

DOC = '''    """Compute something.

    Parameters
    ----------
    X : array, shape (n_samples, n_features)
        The input samples.
    """
'''
FILLER = "".join("    step_%d = n_samples + %d\n" % (i, i) for i in range(25))

SRC = (
    "import math\n\n\n"
    "def compute_graph(X, min_samples):\n" + DOC +
    "    n_samples = len(X)\n"
    "    _validate_size(min_samples, n_samples, 'min_samples')\n"
    "    if min_samples <= 1:\n"
    "        min_samples = max(2, min_samples * n_samples)\n" + FILLER +
    "    return min_samples\n\n\n"
    "def cluster_xi(reachability, min_samples):\n" + DOC +
    "    n_samples = len(reachability)\n"
    "    _validate_size(min_samples, n_samples, 'min_samples')\n"
    "    if min_samples <= 1:\n"
    "        min_samples = max(2, min_samples * n_samples)\n"
    "    return min_samples\n\n\n"
    "def only_docstring(X):\n" + DOC +
    "    total = sum(value for value in X if value is not None)\n"
    "    return math.sqrt(total)\n\n\n"
    "def only_trivial(X):\n"
    "    for item in X:\n"
    "        continue\n"
    "    return None\n\n\n"
    "def _validate_size(size, n_samples, name):\n"
    "    if size > n_samples:\n"
    "        raise ValueError('%s must be no greater than the number of samples' % name)\n"
)


def _query(repo, same):
    os.environ["MCP_SAME_PATTERN"] = same
    try:
        return mcp_query_context("FUNCTION:pkg/optics.py:compute_graph", policy="LOCAL_EDIT")
    finally:
        os.environ.pop("MCP_SAME_PATTERN", None)


def test_same_pattern_siblings():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "pkg").mkdir()
        (Path(d) / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (Path(d) / "pkg" / "optics.py").write_text(SRC, encoding="utf-8")
        assert "error" not in mcp_build_graph(d, force_rebuild=True, watch=False)

        on = _query(d, "1")
        off = _query(d, "0")
        assert "error" not in on and "error" not in off, (on, off)
        names_on = [s.get("function") for s in on["code_snippets"]]
        names_off = [s.get("function") for s in off["code_snippets"]]

        # the repeated code comes back, and only it
        assert "cluster_xi" in names_on, names_on
        assert "only_docstring" not in names_on, names_on
        assert "only_trivial" not in names_on, names_on
        # off means off: exactly the old output
        assert "cluster_xi" not in names_off, names_off
        assert [s for s in on["code_snippets"] if not s.get("relation")] == off["code_snippets"]

        sib = next(s for s in on["code_snippets"] if s.get("function") == "cluster_xi")
        # quotable: every line is verbatim from the file, so the model can patch it
        assert sib["kind"] == "editable"
        file_lines = set(SRC.split("\n"))
        assert all(l in file_lines for l in sib["code"].split("\n"))
        assert sib["code"].startswith("def cluster_xi(")
        assert sib["relation"]["direction"] == "same_pattern"
        assert sib["relation"]["shared_line_pairs"] == 2
        assert "REPEATS CODE from compute_graph" in sib["why"]
        assert on["editable_count"] == off["editable_count"] + 1


if __name__ == "__main__":
    test_same_pattern_siblings()
    print("ok")
