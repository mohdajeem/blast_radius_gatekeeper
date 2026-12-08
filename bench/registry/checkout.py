"""One working copy per repository, moved to each task's base commit in turn.

Clones are partial (`--filter=blob:none`): history is fetched once, file contents only for the
commits actually checked out. The first task of a repo pays for the clone.
"""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPOS_DIR = ROOT / "bench" / ".repos"


class CheckoutError(RuntimeError):
    pass


def _git(cwd, *args, check=True, input_text=None):
    # bytes in, bytes out: in text mode Windows rewrites \n as \r\n and encodes with the locale
    # codepage, which corrupts a patch (it no longer applies) or raises on non-ASCII
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=1800,
                       input=input_text.encode("utf-8") if input_text is not None else None)
    stderr = r.stderr.decode("utf-8", errors="replace").strip()
    if check and r.returncode != 0:
        raise CheckoutError(f"git {' '.join(args[:3])}: {stderr[:400]}")
    return r


def repo_dir(repo, repos_dir=DEFAULT_REPOS_DIR):
    return Path(repos_dir) / repo.replace("/", "__")


def is_cloned(repo, repos_dir=DEFAULT_REPOS_DIR):
    return (repo_dir(repo, repos_dir) / ".git").exists()


def ensure_clone(repo, repos_dir=DEFAULT_REPOS_DIR, allow_clone=False):
    d = repo_dir(repo, repos_dir)
    if (d / ".git").exists():
        return d
    if not allow_clone:
        raise CheckoutError(f"{repo} is not cloned under {repos_dir} (pass --clone to fetch it)")
    d.parent.mkdir(parents=True, exist_ok=True)
    _git(d.parent, "clone", "--quiet", "--filter=blob:none", "--no-checkout",
         f"https://github.com/{repo}.git", d.name)
    _git(d, "config", "core.autocrlf", "false")        # line numbers must match the patch
    _git(d, "config", "core.longpaths", "true")
    return d


def checkout(task, repos_dir=DEFAULT_REPOS_DIR, allow_clone=False, with_test_patch=True):
    """Working copy at the task's base commit, clean. With `with_test_patch` the task's new and
    changed tests are applied, so tests_for can see the FAIL_TO_PASS tests the fix adds."""
    d = ensure_clone(task["repo"], repos_dir, allow_clone)
    if _git(d, "cat-file", "-e", task["base_commit"] + "^{commit}", check=False).returncode != 0:
        _git(d, "fetch", "--quiet", "origin", task["base_commit"])
    _git(d, "checkout", "--quiet", "--force", task["base_commit"])
    _git(d, "clean", "-fdxq")
    applied = False
    if with_test_patch and task.get("test_patch"):
        r = _git(d, "apply", "--whitespace=nowarn", "-", check=False, input_text=task["test_patch"])
        applied = r.returncode == 0
    return d, applied
