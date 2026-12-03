"""Deterministic [GATE] checks (spec v2.1 §2.3-2.6, §3.3, §5.9).

Every gate returns a ``GateResult``. A gate never passes on an unset threshold:
a ``null`` / ``[CUSTOMIZE]`` value gives status ``unconfigured``, which is not a
pass. Failures name the recovery path (F1-F7) from §5.9 where one applies.
"""

from __future__ import annotations

import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence, Type

from pydantic import BaseModel, ValidationError

from .contracts import (
    CONFIG_MODELS,
    AccessionRow,
    FeatureRow,
    IntegrationConfig,
    LinkRow,
    QCRow,
    QCThresholds,
    SampleRow,
    TopicConfig,
    find_unset,
    is_placeholder,
    load_config,
    validate_tsv,
)
from .hashing import checksum_matches, sha256_file


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNCONFIGURED = "UNCONFIGURED"  # a needed threshold/param is still [CUSTOMIZE]/null
    FLAG = "FLAG"  # failure under action_on_fail=flag_only: recorded, run continues


@dataclass
class Issue:
    item: str
    message: str
    recovery: Optional[str] = None  # F1..F7

    def as_row(self) -> dict[str, str]:
        return {"item": self.item, "message": self.message, "recovery": self.recovery or ""}


@dataclass
class GateResult:
    gate: str
    status: Status
    issues: list[Issue] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status in (Status.PASS, Status.FLAG)

    def summary(self) -> str:
        head = f"[{self.status.value}] {self.gate}"
        if not self.issues:
            return head
        lines = [head] + [
            f"  - {i.item}: {i.message}" + (f" -> {i.recovery}" if i.recovery else "") for i in self.issues[:50]
        ]
        if len(self.issues) > 50:
            lines.append(f"  ... {len(self.issues) - 50} more")
        return "\n".join(lines)


def _result(gate: str, issues: list[Issue], details: Optional[dict] = None, unconfigured: bool = False) -> GateResult:
    if unconfigured:
        st = Status.UNCONFIGURED
    else:
        st = Status.FAIL if issues else Status.PASS
    return GateResult(gate=gate, status=st, issues=issues, details=details or {})


# ---------------------------------------------------------------------------
# C2 config + C1 schema gates
# ---------------------------------------------------------------------------


def gate_configs(config_dir: str | Path, *, strict: bool = False, names: Optional[Iterable[str]] = None) -> GateResult:
    """Validate every config YAML against its model. ``strict``: unset values fail too."""
    cdir = Path(config_dir)
    issues: list[Issue] = []
    unset: dict[str, list[str]] = {}
    for name in names or CONFIG_MODELS:
        p = cdir / name
        if not p.exists():
            issues.append(Issue(name, "missing config file"))
            continue
        try:
            model = load_config(p)
        except (ValidationError, ValueError) as exc:
            issues.append(Issue(name, f"schema error: {exc}"))
            continue
        u = find_unset(model)
        if u:
            unset[name] = u
            if strict:
                for path in u:
                    issues.append(Issue(f"{name}:{path}", "unresolved [CUSTOMIZE]/[MISSING]/null value"))
    return _result("C2 config schemas", issues, {"unset": unset})


def gate_schema(path: str | Path, model: Type[BaseModel], label: Optional[str] = None) -> GateResult:
    rows, errors = validate_tsv(path, model)
    issues = [Issue(f"{Path(e.file).name}:{e.line}", e.message) for e in errors]
    return _result(label or f"schema {Path(path).name}", issues, {"n_rows": len(rows)})


def gate_manifests(manifest_dir: str | Path, topic: Optional[TopicConfig] = None) -> GateResult:
    """D9 / R.3 prerequisites: C1 schemas plus resource ids known to topic.yaml."""
    mdir = Path(manifest_dir)
    issues: list[Issue] = []
    acc, acc_err = validate_tsv(mdir / "accessions.tsv", AccessionRow)
    smp, smp_err = validate_tsv(mdir / "samples.tsv", SampleRow)
    for e in acc_err + smp_err:
        issues.append(Issue(f"{Path(e.file).name}:{e.line}", e.message))
    if topic is not None:
        known = {r.id for r in topic.resources}
        for r in acc:
            if r.resource not in known:
                issues.append(Issue(r.file_unit_id, f"resource '{r.resource}' not declared in topic.yaml"))
        for s in smp:
            if s.resource not in known:
                issues.append(Issue(s.sample_id, f"resource '{s.resource}' not declared in topic.yaml"))
    dup = [k for k, n in Counter(r.file_unit_id for r in acc).items() if n > 1]
    for d in dup:
        issues.append(Issue(d, "duplicate file_unit_id"))
    dup_s = [k for k, n in Counter((s.resource, s.sample_id) for s in smp).items() if n > 1]
    for res, sid in dup_s:
        issues.append(Issue(sid, f"duplicate sample_id within resource '{res}'"))
    return _result("C1 manifests", issues, {"n_accessions": len(acc), "n_samples": len(smp)})


# ---------------------------------------------------------------------------
# R.2 Integrity
# ---------------------------------------------------------------------------


@dataclass
class IntegrityRow:
    file_unit_id: str
    path: str
    sha256: str
    checksum_expected: str
    algorithm: str
    match: str  # "true" | "false" | "no_published_checksum"


def gate_integrity(
    files: Mapping[str, Sequence[Path]],
    accessions: Sequence[AccessionRow],
) -> tuple[GateResult, list[IntegrityRow]]:
    """R.2: sha256 every file; compare to published checksum; check file counts.

    ``files`` maps file_unit_id -> files found under raw/<source>/<accession>/.
    Mismatch -> F2 (re-fetch). Missing/empty/too few files -> F3 if unreadable,
    F1/F5 decided by a human (reported as F1 when the unit is not included).
    """
    issues: list[Issue] = []
    rows: list[IntegrityRow] = []
    for acc in accessions:
        if not acc.include:
            continue
        found = list(files.get(acc.file_unit_id, []))
        if len(found) < acc.expected_files:
            issues.append(
                Issue(acc.file_unit_id, f"expected {acc.expected_files} file(s), found {len(found)}", "F2")
            )
        for f in found:
            try:
                digest = sha256_file(f)
            except OSError as exc:
                issues.append(Issue(f.name, f"unreadable: {exc}", "F3"))
                continue
            if f.stat().st_size == 0:
                issues.append(Issue(f.name, "empty file", "F3"))
            exp = acc.checksum_expected or ""
            if not exp:
                rows.append(IntegrityRow(acc.file_unit_id, f.as_posix(), digest, "", "", "no_published_checksum"))
                continue
            # A unit with several files may list ``name=checksum;name=checksum``.
            exp_for_file = exp
            if "=" in exp:
                parts = dict(p.split("=", 1) for p in exp.split(";") if "=" in p)
                exp_for_file = parts.get(f.name, "")
                if not exp_for_file:
                    rows.append(IntegrityRow(acc.file_unit_id, f.as_posix(), digest, "", "", "no_published_checksum"))
                    continue
            try:
                ok, algo, _actual = checksum_matches(f, exp_for_file)
            except ValueError as exc:
                issues.append(Issue(f.name, str(exc)))
                continue
            rows.append(IntegrityRow(acc.file_unit_id, f.as_posix(), digest, exp_for_file, algo, str(ok).lower()))
            if not ok:
                issues.append(Issue(f.name, f"{algo} checksum mismatch", "F2"))
    return _result("R.2 integrity", issues, {"n_files": len(rows)}), rows


# ---------------------------------------------------------------------------
# R.3 Metadata reconcile
# ---------------------------------------------------------------------------


def gate_reconcile(
    accessions: Sequence[AccessionRow],
    samples: Sequence[SampleRow],
    resource: Optional[str] = None,
    baseline_level: Optional[str] = None,
) -> GateResult:
    """R.3: every included file unit <-> exactly one sample_id <-> one condition level."""
    issues: list[Issue] = []
    accs = [a for a in accessions if a.include and (resource is None or a.resource == resource)]
    smps = [s for s in samples if resource is None or s.resource == resource]
    by_key: dict[tuple[str, str], list[SampleRow]] = defaultdict(list)
    for s in smps:
        by_key[(s.resource, s.sample_accession or s.sample_id)].append(s)
    for a in accs:
        matches = by_key.get((a.resource, a.sample_accession), [])
        if not matches:
            issues.append(Issue(a.file_unit_id, f"no samples.tsv row for sample_accession '{a.sample_accession}'"))
        elif len(matches) > 1:
            ids = ", ".join(m.sample_id for m in matches)
            issues.append(Issue(a.file_unit_id, f"maps to several samples: {ids}"))
    for s in smps:
        if is_placeholder(s.condition):
            issues.append(Issue(s.sample_id, "condition is a placeholder"))
    # One condition per sample_id (a sample listed twice with different conditions is mislabelled).
    cond: dict[tuple[str, str], set[str]] = defaultdict(set)
    for s in smps:
        cond[(s.resource, s.sample_id)].add(s.condition)
    for (res, sid), levels in cond.items():
        if len(levels) > 1:
            issues.append(Issue(sid, f"several condition levels: {sorted(levels)}"))
    if baseline_level is not None and not is_placeholder(baseline_level):
        for s in smps:
            if s.is_baseline != (s.condition == baseline_level):
                issues.append(Issue(s.sample_id, f"is_baseline={s.is_baseline} disagrees with baseline_level '{baseline_level}'"))
    return _result(f"R.3 reconcile{f' [{resource}]' if resource else ''}", issues, {"n_units": len(accs), "n_samples": len(smps)})


def gate_pre_analytics(samples: Sequence[SampleRow], resources: Iterable[str], required: Sequence[str] = ()) -> GateResult:
    """cfDNA-type resources: blank pre-analytic metadata -> [MISSING], sample flagged (§2.5).

    ``required`` lists keys that must be present in the JSON (e.g. tube,
    time_to_spin, kit, input_amount); the spec names them but not their keys, so
    the caller supplies them. With no ``required`` keys only blanks are flagged.
    """
    res = set(resources)
    issues: list[Issue] = []
    for s in samples:
        if s.resource not in res:
            continue
        pa = s.pre_analytics or {}
        if not pa:
            issues.append(Issue(s.sample_id, "[MISSING: pre-analytic metadata]"))
            continue
        for k in required:
            v = pa.get(k)
            if v in (None, "") or is_placeholder(v):
                issues.append(Issue(s.sample_id, f"[MISSING: pre_analytics.{k}]"))
    return _result("pre-analytics", issues)


# ---------------------------------------------------------------------------
# R.4 QC thresholds
# ---------------------------------------------------------------------------


def _threshold_number(v: Any) -> Optional[float]:
    if v is None or is_placeholder(v) or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def gate_qc(
    metrics: Sequence[Mapping[str, Any]],
    thresholds: QCThresholds,
    resource: str,
) -> tuple[GateResult, list[QCRow]]:
    """R.4: compare a per-sample metrics table to ``qc_thresholds.yaml``.

    ``metrics`` rows: {"sample_id": ..., "<metric>": value, ...}. Threshold keys
    ``min_<m>`` / ``max_<m>`` apply to metric ``<m>``. Non-numeric keys (e.g.
    ``expected_counts``) are skipped here and checked by dedicated gates.

    Outcome follows ``action_on_fail``: flag_only -> FLAG, exclude -> FAIL for
    those samples (details lists them), stop_run -> FAIL. An unset
    ``action_on_fail`` or an unset threshold makes the gate UNCONFIGURED.
    """
    block = thresholds.for_resource(resource)
    action = thresholds.action
    qc_rows: list[QCRow] = []
    issues: list[Issue] = []
    unconfigured: list[str] = []
    bounds: list[tuple[str, str, Optional[float], str]] = []  # (key, metric, value, kind)
    for key, raw in block.items():
        if key.startswith("min_") or key.startswith("max_"):
            bounds.append((key, key[4:], _threshold_number(raw), key[:3]))
    for key, _m, val, _k in bounds:
        if val is None:
            unconfigured.append(key)
    failed_samples: set[str] = set()
    for row in metrics:
        sid = str(row.get("sample_id", ""))
        for key, metric, limit, kind in bounds:
            raw_val = row.get(metric)
            if raw_val in (None, ""):
                qc_rows.append(QCRow(sample_id=sid, resource=resource, metric=metric, status="missing", threshold=key))
                issues.append(Issue(sid, f"metric '{metric}' missing from metrics table"))
                continue
            value = float(raw_val)
            if limit is None:
                qc_rows.append(QCRow(sample_id=sid, resource=resource, metric=metric, value=value, status="unconfigured", threshold=key))
                continue
            ok = value >= limit if kind == "min" else value <= limit
            qc_rows.append(
                QCRow(
                    sample_id=sid, resource=resource, metric=metric, value=value,
                    threshold=f"{key}={limit:g}", status="pass" if ok else "fail",
                    action=None if ok else (action or "unset"),
                )
            )
            if not ok:
                failed_samples.add(sid)
                issues.append(Issue(sid, f"{metric}={value:g} violates {key}={limit:g}"))
    details = {"failed_samples": sorted(failed_samples), "unconfigured": unconfigured, "action_on_fail": action}
    gate = f"R.4 QC [{resource}]"
    if action is None or unconfigured or not bounds:
        if not bounds:
            details["unconfigured"] = ["no min_/max_ thresholds declared"]
        return GateResult(gate, Status.UNCONFIGURED, issues, details), qc_rows
    if not issues:
        return GateResult(gate, Status.PASS, issues, details), qc_rows
    if action == "flag_only":
        return GateResult(gate, Status.FLAG, issues, details), qc_rows
    return GateResult(gate, Status.FAIL, issues, details), qc_rows


def gate_feature_count(observed: int, expected: Any, label: str) -> GateResult:
    """Count gate vs ``run.yaml expected.feature_count`` or ``qc_thresholds.tf.expected_counts``."""
    exp = _threshold_number(expected)
    if exp is None:
        return GateResult(f"count [{label}]", Status.UNCONFIGURED, [], {"observed": observed})
    issues = [] if observed == int(exp) else [Issue(label, f"observed {observed}, expected {int(exp)}")]
    return _result(f"count [{label}]", issues, {"observed": observed, "expected": int(exp)})


# ---------------------------------------------------------------------------
# R.7 Anchor mapping
# ---------------------------------------------------------------------------


def gate_anchor_mapping(
    features: Sequence[FeatureRow],
    unmapped: Sequence[str],
    db_releases: Mapping[str, Any],
    resource: str,
) -> GateResult:
    """R.7: rows valid, every converter DB release recorded, unmapped items counted.

    Unmapped items are reported with recovery F4 and are never silently dropped.
    """
    issues: list[Issue] = []
    if not db_releases:
        issues.append(Issue(resource, "no anchor database release recorded"))
    for db, rel in db_releases.items():
        if rel in (None, "") or is_placeholder(rel):
            issues.append(Issue(db, "database release not recorded"))
    for f in features:
        if f.resource != resource:
            issues.append(Issue(f.feature_id, f"resource '{f.resource}' != '{resource}'"))
    for u in unmapped:
        issues.append(Issue(u, "unmapped to any anchor", "F4"))
    ids = [f.feature_id for f in features]
    for d in [k for k, n in Counter(ids).items() if n > 1]:
        issues.append(Issue(d, "duplicate feature_id"))
    return _result(
        f"R.7 anchors [{resource}]",
        issues,
        {"n_mapped": len(features), "n_unmapped": len(unmapped), "releases": dict(db_releases)},
    )


# ---------------------------------------------------------------------------
# C5 Link table gates (§2.6)
# ---------------------------------------------------------------------------


def gate_links(
    links: Sequence[LinkRow],
    registry: Sequence[FeatureRow],
    integration: IntegrationConfig,
    topic: TopicConfig,
    *,
    extra_ids: Iterable[str] = (),
    chrom_sizes: Optional[Mapping[str, int]] = None,
    rule_hashes: Optional[Mapping[str, str]] = None,
) -> GateResult:
    """Link-table gates:

    * both features exist in the registry (no dangling IDs); ``extra_ids`` may
      add IDs from relation tables (e.g. ``gene:ENSG...``, ``pathway:R-HSA-...``)
    * rule parameters match ``integration.yaml`` (params_hash)
    * same-subject links only where ``pairing_field`` declares pairing
    * all A1 features on the declared assembly (F6 otherwise)
    """
    from .integration import rule_params_hash

    issues: list[Issue] = []
    known = {f.feature_id for f in registry} | set(extra_ids)
    hashes = dict(rule_hashes or {r.name: rule_params_hash(r) for r in integration.rules})
    for lk in links:
        for side in (lk.feature_a, lk.feature_b):
            if side not in known:
                issues.append(Issue(lk.link_id, f"dangling feature id '{side}'"))
        exp = hashes.get(lk.rule_name)
        if exp is None:
            issues.append(Issue(lk.link_id, f"rule '{lk.rule_name}' not in integration.yaml"))
        elif lk.params_hash.removeprefix("sha256:") != exp.removeprefix("sha256:"):
            issues.append(Issue(lk.link_id, f"params_hash differs from integration.yaml rule '{lk.rule_name}' (parameter drift)"))
        if lk.rule_family == "same_subject" and not topic.sample_design.paired:
            issues.append(Issue(lk.link_id, "same-subject link but topic.yaml declares no pairing_field"))
    declared = integration.assembly if not is_placeholder(integration.assembly) else topic.assembly
    if is_placeholder(declared) or declared in (None, ""):
        issues.append(Issue("assembly", "declared assembly is unset"))
        declared = None
    for f in registry:
        if f.chrom is None:
            continue
        if declared and f.assembly and f.assembly != declared:
            issues.append(Issue(f.feature_id, f"on assembly '{f.assembly}', declared '{declared}'", "F6"))
        if chrom_sizes is not None:
            size = chrom_sizes.get(f.chrom)
            if size is None:
                issues.append(Issue(f.feature_id, f"chrom '{f.chrom}' not in declared assembly", "F6"))
            elif f.end is not None and f.end > size:
                issues.append(Issue(f.feature_id, f"end {f.end} beyond {f.chrom} length {size}", "F6"))
    ids = [lk.link_id for lk in links]
    for d in [k for k, n in Counter(ids).items() if n > 1]:
        issues.append(Issue(d, "duplicate link_id"))
    return _result("C5 link table", issues, {"n_links": len(links)})


# ---------------------------------------------------------------------------
# Pre-flight (§3.3)
# ---------------------------------------------------------------------------


def gate_preflight(
    project_root: str | Path,
    *,
    min_free_gb: Any = None,
    required_envs: Sequence[str | Path] = (),
    cwd: Optional[Path] = None,
) -> GateResult:
    """Correct project and working dir; free space >= [CUSTOMIZE]; environments
    present; all configs validate strictly; action_on_fail set."""
    root = Path(project_root).resolve()
    issues: list[Issue] = []
    unconf = False
    if not (root / "config").is_dir():
        issues.append(Issue(str(root), "not a project root (no config/)"))
    if cwd is not None and Path(cwd).resolve() != root:
        issues.append(Issue(str(cwd), f"working directory is not the project root {root}"))
    need = _threshold_number(min_free_gb)
    free_gb = shutil.disk_usage(root if root.exists() else root.parent).free / 1e9
    if need is None:
        unconf = True
        issues.append(Issue("min_free_space_gb", "unset [CUSTOMIZE]"))
    elif free_gb < need:
        issues.append(Issue("disk", f"free {free_gb:.1f} GB < required {need:g} GB"))
    for env in required_envs:
        p = Path(env)
        if not p.is_absolute():
            p = root / p
        if not p.exists():
            issues.append(Issue(str(env), "environment not found"))
    cfg = gate_configs(root / "config", strict=True)
    issues.extend(cfg.issues)
    try:
        qc = load_config(root / "config" / "qc_thresholds.yaml")
        if qc.action is None:
            issues.append(Issue("action_on_fail", "must be flag_only | exclude | stop_run"))
    except Exception:  # already reported by gate_configs
        pass
    res = _result("pre-flight", issues, {"free_gb": round(free_gb, 1)})
    if unconf and res.status == Status.FAIL and all(i.item == "min_free_space_gb" for i in issues):
        res.status = Status.UNCONFIGURED
    return res
