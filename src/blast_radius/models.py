"""Typed domain models, deterministic fingerprinting, and policy loading for Blast-Radius Gatekeeper."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

Verdict = Literal["PASS", "WARN", "BLOCK"]
TestOutcome = Literal["NEW_REGRESSION", "FLAKY_WARN", "FIXED_FAILURE", "PRE_EXISTING_FAILURE", "PASSED"]


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_scalar(val: str) -> Any:
    v = val.strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    low = v.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in inner.split(",")]
    return v


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Zero-dependency YAML subset parser supporting nested dicts and lists."""
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    root: Dict[str, Any] = {}
    stack: List[tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if stripped.startswith("- "):
            item_val = _parse_scalar(stripped[2:])
            if isinstance(parent, list):
                parent.append(item_val)
            continue

        if ":" in stripped:
            key, rest = stripped.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            if rest and not rest.startswith("#"):
                if "#" in rest and not (rest.startswith('"') or rest.startswith("'")):
                    rest = rest.split("#", 1)[0].strip()
                if isinstance(parent, dict):
                    parent[key] = _parse_scalar(rest)
            else:
                # Look ahead to see if next non-empty line is a list item
                next_is_list = False
                for nxt in lines[idx + 1 :]:
                    ns = nxt.strip()
                    if not ns or ns.startswith("#"):
                        continue
                    next_is_list = ns.startswith("- ")
                    break
                container: Any = [] if next_is_list else {}
                if isinstance(parent, dict):
                    parent[key] = container
                stack.append((indent, container))
    return root


@dataclass
class BlastRadiusPolicy:
    max_caller_depth: int = 3
    critical_paths: List[str] = field(
        default_factory=lambda: ["src/api/", "src/auth/", "src/payment/", "src/impact_engine/"]
    )
    weights: Dict[str, float] = field(
        default_factory=lambda: {
            "caller_per_hop_1": 6.0,
            "caller_per_hop_2_plus": 3.0,
            "critical_path_hit": 20.0,
            "taint_flow_hit": 25.0,
            "untouched_clone_hit": 10.0,
            "new_regression": 50.0,
            "flaky_warn": 15.0,
            "signature_break_hit": 25.0,
            "untested_diff_hit": 15.0,
            "cochange_miss_hit": 10.0,
        }
    )
    thresholds: Dict[str, Any] = field(
        default_factory=lambda: {
            "warn_score": 30.0,
            "block_score": 70.0,
            "block_on_new_regression": True,
            "min_clone_confidence": 0.45,
        }
    )
    fallback_triggers: List[str] = field(
        default_factory=lambda: [
            "conftest.py",
            "fixtures/",
            "schema",
            "migrations/",
            "alembic/",
            ".sql",
            ".yaml",
            ".yml",
        ]
    )
    invalidation_patterns: List[str] = field(
        default_factory=lambda: [
            "pyproject.toml",
            "requirements",
            "package.json",
            "package-lock.json",
            "Dockerfile",
            ".env",
            ".github/workflows/",
            ".gitlab-ci.yml",
        ]
    )
    invalidation_mode: Literal["smoke", "full_suite"] = "smoke"
    unmapped_change_mode: Literal["smoke", "full_suite", "warn_only", "block"] = "smoke"
    smoke_test_paths: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BlastRadiusPolicy":
        default = cls()
        weights = dict(default.weights)
        if isinstance(data.get("weights"), dict):
            weights.update({str(k): float(v) for k, v in data["weights"].items()})
        thresholds = dict(default.thresholds)
        if isinstance(data.get("thresholds"), dict):
            thresholds.update(data["thresholds"])
        crit = data.get("critical_paths")
        critical_paths = [str(x) for x in crit] if isinstance(crit, list) else list(default.critical_paths)
        fb = data.get("fallback_triggers")
        fallback_triggers = [str(x) for x in fb] if isinstance(fb, list) else list(default.fallback_triggers)
        smoke = data.get("smoke_test_paths")
        smoke_test_paths = [str(x) for x in smoke] if isinstance(smoke, list) else list(default.smoke_test_paths)
        inv = data.get("invalidation_patterns")
        invalidation_patterns = (
            [str(x) for x in inv] if isinstance(inv, list) else list(default.invalidation_patterns)
        )
        inv_mode_raw = str(data.get("invalidation_mode", default.invalidation_mode)).strip().lower()
        inv_mode: Literal["smoke", "full_suite"] = "full_suite" if inv_mode_raw == "full_suite" else "smoke"
        unmapped_raw = str(data.get("unmapped_change_mode", default.unmapped_change_mode)).strip().lower()
        unmapped_mode: Literal["smoke", "full_suite", "warn_only", "block"] = (
            unmapped_raw  # type: ignore[assignment]
            if unmapped_raw in ("smoke", "full_suite", "warn_only", "block")
            else "smoke"
        )
        return cls(
            max_caller_depth=int(data.get("max_caller_depth", default.max_caller_depth)),
            critical_paths=critical_paths,
            weights=weights,
            thresholds=thresholds,
            fallback_triggers=fallback_triggers,
            invalidation_patterns=invalidation_patterns,
            invalidation_mode=inv_mode,
            unmapped_change_mode=unmapped_mode,
            smoke_test_paths=smoke_test_paths,
        )


def load_policy(policy_path: Optional[str | Path] = None) -> BlastRadiusPolicy:
    if policy_path is None:
        return BlastRadiusPolicy()
    path = Path(policy_path)
    if not path.is_file():
        return BlastRadiusPolicy()
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = _parse_simple_yaml(text)
    return BlastRadiusPolicy.from_dict(data if isinstance(data, dict) else {})


@dataclass
class ChangedSymbol:
    file: str
    name: str
    kind: str = "function"
    start_line: int = 0
    end_line: int = 0
    hunks: List[int] = field(default_factory=list)

    def sort_key(self) -> tuple[str, int, str]:
        return (self.file, self.start_line, self.name)


@dataclass
class CallerImpact:
    file: str
    symbol: str
    line: int = 0
    hop_depth: int = 1
    confidence: str = "resolved"
    observed: bool = False
    target_symbol: str = ""

    def sort_key(self) -> tuple[int, str, int, str]:
        return (self.hop_depth, self.file, self.line, self.symbol)


@dataclass
class TaintImpactFlow:
    source: str
    sink: str
    severity: str = "HIGH"
    path: List[str] = field(default_factory=list)

    def sort_key(self) -> tuple[str, str, str]:
        return (self.severity, self.source, self.sink)


@dataclass
class CloneAlert:
    file: str
    symbol: str
    line: int
    of_symbol: str
    shared_pairs: int = 0
    unchanged_copies: List[str] = field(default_factory=list)
    confidence_score: float = 0.0

    def sort_key(self) -> tuple[float, str, int, str]:
        return (-self.confidence_score, self.file, self.line, self.symbol)


@dataclass
class TestTarget:
    nodeid: str
    file: str
    reason: str = "graph"
    observed: bool = False

    def sort_key(self) -> tuple[str, str]:
        return (self.file, self.nodeid)


@dataclass
class RouteImpact:
    route: str
    method: str = "ANY"
    file: str = ""
    handler: str = ""

    def sort_key(self) -> tuple[str, str, str]:
        return (self.route, self.method, self.handler)


@dataclass
class SignatureBreakAlert:
    function: str
    before: List[str] = field(default_factory=list)
    after: List[str] = field(default_factory=list)
    removed: bool = False
    callers_count: int = 0
    call_sites: List[str] = field(default_factory=list)

    def sort_key(self) -> tuple[str, bool]:
        return (self.function, self.removed)


@dataclass
class CoChangeAlert:
    file: str
    partner_file: str
    co_change_count: int
    confidence: float

    def sort_key(self) -> tuple[float, str, str]:
        return (-self.confidence, self.file, self.partner_file)


@dataclass
class DiffTestResult:
    test_id: str
    outcome: TestOutcome
    duration_s: float = 0.0
    message: str = ""

    def sort_key(self) -> tuple[str, str]:
        return (self.outcome, self.test_id)


@dataclass
class BlastRadiusReport:
    repo: str
    base_ref: str
    head_ref: str
    changed_files: List[str] = field(default_factory=list)
    changed_symbols: List[ChangedSymbol] = field(default_factory=list)
    upstream_callers: List[CallerImpact] = field(default_factory=list)
    taint_flows: List[TaintImpactFlow] = field(default_factory=list)
    untouched_clones: List[CloneAlert] = field(default_factory=list)
    impacted_tests: List[TestTarget] = field(default_factory=list)
    impacted_routes: List[RouteImpact] = field(default_factory=list)
    signature_breaks: List[SignatureBreakAlert] = field(default_factory=list)
    cochange_alerts: List[CoChangeAlert] = field(default_factory=list)
    untested_symbols: List[str] = field(default_factory=list)
    diff_test_results: List[DiffTestResult] = field(default_factory=list)
    risk_score: float = 0.0
    verdict: Verdict = "PASS"
    verdict_reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    fingerprint: str = ""

    def finalize(self) -> "BlastRadiusReport":
        """Sort all collections deterministically and compute stable SHA-256 fingerprint."""
        self.changed_files = sorted(set(self.changed_files))
        self.changed_symbols = sorted(self.changed_symbols, key=lambda x: x.sort_key())
        self.upstream_callers = sorted(self.upstream_callers, key=lambda x: x.sort_key())
        self.taint_flows = sorted(self.taint_flows, key=lambda x: x.sort_key())
        self.untouched_clones = sorted(self.untouched_clones, key=lambda x: x.sort_key())
        self.impacted_tests = sorted(self.impacted_tests, key=lambda x: x.sort_key())
        self.impacted_routes = sorted(self.impacted_routes, key=lambda x: x.sort_key())
        self.signature_breaks = sorted(self.signature_breaks, key=lambda x: x.sort_key())
        self.cochange_alerts = sorted(self.cochange_alerts, key=lambda x: x.sort_key())
        self.untested_symbols = sorted(set(self.untested_symbols))
        self.diff_test_results = sorted(self.diff_test_results, key=lambda x: x.sort_key())
        self.verdict_reasons = sorted(set(self.verdict_reasons))

        fp_payload = {
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "changed_files": self.changed_files,
            "changed_symbols": [asdict(s) for s in self.changed_symbols],
            "upstream_callers": [(c.file, c.symbol, c.hop_depth) for c in self.upstream_callers],
            "taint_flows": [(t.source, t.sink, t.severity) for t in self.taint_flows],
            "untouched_clones": [(c.file, c.symbol, c.line) for c in self.untouched_clones],
            "verdict": self.verdict,
            "risk_score": round(self.risk_score, 2),
        }
        self.fingerprint = _sha256_json(fp_payload)
        return self

    def to_dict(self) -> Dict[str, Any]:
        if not self.fingerprint:
            self.finalize()
        return asdict(self)
