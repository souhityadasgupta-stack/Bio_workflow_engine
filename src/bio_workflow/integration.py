"""Anchor mapping (A1-A6), feature registry (C4) and link table (C5).

Spec v2.1 §2.3 (anchor spaces), §2.6 (link grammar), §5.4-5.5 (C4/C5).

Every link builder reads its parameters from the ``integration.yaml`` rule and
refuses to run when a needed parameter is ``null`` or a placeholder: no window,
overlap or assignment method is assumed. Each link carries the rule's
``params_hash`` so the link-table gate can detect parameter drift.
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from .contracts import (
    Anchor,
    FeatureRow,
    IntegrationRule,
    LinkRow,
    RuleFamily,
    is_placeholder,
    write_tsv,
)
from .hashing import prefixed, sha256_json

INTERVAL_RE = re.compile(r"^(?P<chrom>[^:\s]+):(?P<start>\d[\d,]*)-(?P<end>\d[\d,]*)$")


class RuleConfigError(ValueError):
    """A rule parameter is unset ([CUSTOMIZE]/null) or invalid."""


# ---------------------------------------------------------------------------
# A1 interval helpers and F4 conversion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Interval:
    chrom: str
    start: int  # 0-based
    end: int  # half-open

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError(f"invalid interval {self.chrom}:{self.start}-{self.end}")

    def __str__(self) -> str:
        return f"{self.chrom}:{self.start}-{self.end}"


def parse_interval(text: str) -> Interval:
    """Parse canonical A1 ``chrom:start-end`` (0-based half-open, commas allowed)."""
    m = INTERVAL_RE.match(text.strip())
    if not m:
        raise ValueError(f"not a chrom:start-end interval: {text!r}")
    return Interval(m["chrom"], int(m["start"].replace(",", "")), int(m["end"].replace(",", "")))


@dataclass
class ConversionLog:
    """F4: log mapping and unmatched count for every conversion attempt."""

    converted: list[tuple[str, str]] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)

    @property
    def n_unmatched(self) -> int:
        return len(self.unmatched)


def ids_to_bed(ids: Iterable[str]) -> tuple[list[Interval], ConversionLog]:
    """F4: convert ``chr:start-end`` matrix IDs to 3-column BED intervals, validating coordinates."""
    out: list[Interval] = []
    log = ConversionLog()
    for i in ids:
        try:
            iv = parse_interval(i)
        except ValueError:
            log.unmatched.append(i)
            continue
        out.append(iv)
        log.converted.append((i, f"{iv.chrom}\t{iv.start}\t{iv.end}"))
    return out, log


def write_bed(path: str | Path, intervals: Iterable[Interval]) -> Path:
    from .hashing import atomic_write_text

    return atomic_write_text(path, "".join(f"{iv.chrom}\t{iv.start}\t{iv.end}\n" for iv in intervals))


def map_ids(ids: Iterable[str], mapping: Mapping[str, str]) -> tuple[dict[str, str], ConversionLog]:
    """Generic ID harmonisation (miRBase / UniProt / ChEBI ...) against one recorded release."""
    out: dict[str, str] = {}
    log = ConversionLog()
    for i in ids:
        if i in mapping:
            out[i] = mapping[i]
            log.converted.append((i, mapping[i]))
        else:
            log.unmatched.append(i)
    return out, log


# ---------------------------------------------------------------------------
# C4 Feature registry
# ---------------------------------------------------------------------------


class FeatureRegistry:
    """In-memory C4 registry with uniqueness and per-resource unmapped tracking."""

    def __init__(self, assembly: Optional[str] = None) -> None:
        self.assembly = assembly
        self._rows: dict[str, FeatureRow] = {}
        self.unmapped: dict[str, list[str]] = defaultdict(list)
        self.releases: dict[str, dict[str, str]] = defaultdict(dict)

    def __len__(self) -> int:
        return len(self._rows)

    def __contains__(self, fid: str) -> bool:
        return fid in self._rows

    def __iter__(self):
        return iter(self._rows.values())

    def get(self, fid: str) -> Optional[FeatureRow]:
        return self._rows.get(fid)

    def add(self, row: FeatureRow | Mapping[str, Any]) -> FeatureRow:
        r = row if isinstance(row, FeatureRow) else FeatureRow.model_validate(dict(row))
        if r.feature_id in self._rows:
            raise ValueError(f"duplicate feature_id {r.feature_id}")
        if r.chrom is not None and r.assembly is None and self.assembly:
            r = r.model_copy(update={"assembly": self.assembly})
        self._rows[r.feature_id] = r
        return r

    def add_unmapped(self, resource: str, item: str) -> None:
        self.unmapped[resource].append(item)

    def record_release(self, resource: str, db: str, release: str) -> None:
        self.releases[resource][db] = release

    def by_resource(self, resource: str) -> list[FeatureRow]:
        return [r for r in self._rows.values() if r.resource == resource]

    def rows(self) -> list[FeatureRow]:
        return list(self._rows.values())

    def write(self, path: str | Path) -> Path:
        return write_tsv(path, self.rows(), FeatureRow)


# ---------------------------------------------------------------------------
# Rule parameters
# ---------------------------------------------------------------------------


def rule_params(rule: IntegrationRule) -> dict[str, Any]:
    return rule.model_dump(mode="json", by_alias=True)


def rule_params_hash(rule: IntegrationRule) -> str:
    return prefixed(sha256_json(rule_params(rule)))


def require_param(rule: IntegrationRule, key: str, *, kind: type = int) -> Any:
    extra = rule.model_extra or {}
    v = extra.get(key, getattr(rule, key, None))
    if v is None or is_placeholder(v):
        raise RuleConfigError(f"rule '{rule.name}': '{key}' is unset in integration.yaml [CUSTOMIZE]")
    if kind is int:
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise RuleConfigError(f"rule '{rule.name}': '{key}' must be a non-negative integer, got {v!r}")
    return v


def _release_param(rule: IntegrationRule) -> str:
    db = require_param(rule, "db", kind=str)
    rel = require_param(rule, "release", kind=str)
    return f"resources/{db}/{rel}"


# ---------------------------------------------------------------------------
# Link builders
# ---------------------------------------------------------------------------


class LinkBuilder:
    """Accumulates C5 rows with sequential LK-xxxxx IDs."""

    def __init__(self, start: int = 1) -> None:
        self._n = start - 1
        self.links: list[LinkRow] = []

    def _next(self) -> str:
        self._n += 1
        return f"LK-{self._n:05d}"

    def add(self, rule: IntegrationRule, a: str, b: str, anchor: Anchor, distance: Optional[int], evidence: str) -> LinkRow:
        row = LinkRow(
            link_id=self._next(),
            rule_family=rule.family,
            rule_name=rule.name,
            feature_a=a,
            feature_b=b,
            anchor=anchor,
            distance_bp=distance,
            params_hash=rule_params_hash(rule),
            evidence_source=evidence,
        )
        self.links.append(row)
        return row

    def write(self, path: str | Path) -> Path:
        return write_tsv(path, self.links, LinkRow)


class _ChromIndex:
    """Sorted per-chromosome index for interval queries (O(log n) lookup start)."""

    def __init__(self, features: Iterable[FeatureRow]) -> None:
        self.by_chrom: dict[str, list[FeatureRow]] = defaultdict(list)
        for f in features:
            if f.chrom is not None:
                self.by_chrom[f.chrom].append(f)
        self.starts: dict[str, list[int]] = {}
        self.max_len: dict[str, int] = {}
        for c, fs in self.by_chrom.items():
            fs.sort(key=lambda r: (r.start, r.end))
            self.starts[c] = [f.start for f in fs]  # type: ignore[misc]
            self.max_len[c] = max(f.end - f.start for f in fs)  # type: ignore[operator]

    def near(self, chrom: str, start: int, end: int, pad: int) -> Iterable[FeatureRow]:
        fs = self.by_chrom.get(chrom)
        if not fs:
            return []
        lo = bisect.bisect_left(self.starts[chrom], start - pad - self.max_len[chrom])
        hi = bisect.bisect_right(self.starts[chrom], end + pad)
        return fs[lo:hi]


def _gap(a: FeatureRow, b: FeatureRow) -> int:
    """Distance between half-open intervals; 0 if they overlap or touch."""
    return max(0, max(a.start, b.start) - min(a.end, b.end))  # type: ignore[arg-type, type-var]


def _overlap(a: FeatureRow, b: FeatureRow) -> int:
    return max(0, min(a.end, b.end) - max(a.start, b.start))  # type: ignore[arg-type, type-var]


def link_overlap(rule: IntegrationRule, reg: FeatureRegistry, lb: LinkBuilder) -> int:
    """Overlap family (A1): interval intersect with min overlap from config."""
    min_bp = require_param(rule, "min_overlap_bp")
    idx = _ChromIndex(reg.by_resource(rule.b))
    n = 0
    for a in reg.by_resource(rule.a):
        if a.chrom is None:
            continue
        for b in idx.near(a.chrom, a.start, a.end, 0):  # type: ignore[arg-type]
            ov = _overlap(a, b)
            if ov > 0 and ov >= max(min_bp, 1):
                lb.add(rule, a.feature_id, b.feature_id, Anchor.A1, 0, f"integration.yaml#{rule.name}")
                n += 1
    return n


def link_window(rule: IntegrationRule, reg: FeatureRegistry, lb: LinkBuilder) -> int:
    """Window family (A1): feature b within +/-W of feature a."""
    w = require_param(rule, "window_bp")
    extra = rule.model_extra or {}
    if "anchor_on" in extra and is_placeholder(extra["anchor_on"]):
        raise RuleConfigError(f"rule '{rule.name}': 'anchor_on' is unset [CUSTOMIZE]")
    idx = _ChromIndex(reg.by_resource(rule.b))
    n = 0
    for a in reg.by_resource(rule.a):
        if a.chrom is None:
            continue
        for b in idx.near(a.chrom, a.start, a.end, w):  # type: ignore[arg-type]
            d = _gap(a, b)
            if d <= w:
                lb.add(rule, a.feature_id, b.feature_id, Anchor.A1, d, f"integration.yaml#{rule.name}")
                n += 1
    return n


@dataclass(frozen=True)
class TSS:
    gene_id: str
    chrom: str
    pos: int  # 0-based TSS coordinate
    strand: str = "."


def link_assignment(rule: IntegrationRule, reg: FeatureRegistry, lb: LinkBuilder, tss: Sequence[TSS]) -> int:
    """Assignment family (A1 -> A2): nearest TSS or window. contact_map needs an
    external contact table and is not implemented here (raises)."""
    method = require_param(rule, "method", kind=str)
    by_chrom: dict[str, list[TSS]] = defaultdict(list)
    for t in tss:
        by_chrom[t.chrom].append(t)
    for c in by_chrom:
        by_chrom[c].sort(key=lambda t: t.pos)
    pos_idx = {c: [t.pos for t in ts] for c, ts in by_chrom.items()}
    n = 0
    window = require_param(rule, "window_bp") if method in ("window", "nearest_tss") and (rule.model_extra or {}).get("window_bp") is not None else None
    if method == "window" and window is None:
        raise RuleConfigError(f"rule '{rule.name}': method 'window' needs window_bp")
    if method not in ("nearest_tss", "window"):
        raise RuleConfigError(f"rule '{rule.name}': assignment method {method!r} not supported by the built-in builder")

    def dist(f: FeatureRow, t: TSS) -> int:
        if f.start <= t.pos < f.end:  # type: ignore[operator]
            return 0
        return min(abs(t.pos - f.start), abs(t.pos - (f.end - 1)))  # type: ignore[operator]

    for f in reg.by_resource(rule.a):
        if f.chrom is None or f.chrom not in by_chrom:
            continue
        ts, ps = by_chrom[f.chrom], pos_idx[f.chrom]
        if method == "nearest_tss":
            i = bisect.bisect_left(ps, f.start)
            cands = [ts[j] for j in (i - 1, i) if 0 <= j < len(ts)]
            j = i + 1
            while j < len(ts) and ps[j] < f.end:  # TSSs inside the feature
                cands.append(ts[j])
                j += 1
            if not cands:
                continue
            best = min(cands, key=lambda t: (dist(f, t), t.gene_id))
            d = dist(f, best)
            if window is not None and d > window:
                continue
            lb.add(rule, f.feature_id, f"gene:{best.gene_id}", Anchor.A2, d, f"integration.yaml#{rule.name}")
            n += 1
        else:
            lo = bisect.bisect_left(ps, f.start - window)
            hi = bisect.bisect_right(ps, f.end + window)
            for t in ts[lo:hi]:
                d = dist(f, t)
                if d <= window:
                    lb.add(rule, f.feature_id, f"gene:{t.gene_id}", Anchor.A2, d, f"integration.yaml#{rule.name}")
                    n += 1
    return n


def link_db_relation(
    rule: IntegrationRule,
    reg: FeatureRegistry,
    lb: LinkBuilder,
    relations: Iterable[tuple[str, str, str]],
    anchor: Anchor = Anchor.A2,
) -> int:
    """Database relation family: join through a curated table of
    (feature_a_id, target_id, evidence_class) rows, release recorded."""
    evidence = _release_param(rule)
    allowed = set((rule.model_extra or {}).get("evidence_classes") or [])
    n = 0
    for a_id, target, ev_class in relations:
        if a_id not in reg:
            continue
        if allowed and ev_class not in allowed:
            continue
        lb.add(rule, a_id, target, anchor, None, evidence)
        n += 1
    return n


def link_membership(rule: IntegrationRule, reg: FeatureRegistry, lb: LinkBuilder) -> int:
    """Membership family (A4): feature in pathway, from registry ``pathway_ids``."""
    evidence = _release_param(rule)
    n = 0
    for f in reg:
        if rule.a not in (None, "*") and f.resource != rule.a:
            continue
        for pid in (f.pathway_ids or "").split(";"):
            pid = pid.strip()
            if pid:
                lb.add(rule, f.feature_id, f"pathway:{pid}", Anchor.A4, None, evidence)
                n += 1
    return n


def link_same_subject(rule: IntegrationRule, reg: FeatureRegistry, lb: LinkBuilder, paired: bool) -> int:
    """Same-subject family (A6): only when topic.yaml declares a pairing field."""
    if not rule.enabled:
        return 0
    if not paired:
        raise RuleConfigError("same_subject links need sample_design.pairing_field in topic.yaml")
    by_subject: dict[str, list[FeatureRow]] = defaultdict(list)
    for f in reg:
        if f.subject_id:
            by_subject[f.subject_id].append(f)
    n = 0
    for subj, fs in sorted(by_subject.items()):
        a_side = [f for f in fs if rule.a in (None, "*") or f.resource == rule.a]
        b_side = [f for f in fs if rule.b in (None, "*") or f.resource == rule.b]
        for a in a_side:
            for b in b_side:
                if a.resource != b.resource:
                    lb.add(rule, a.feature_id, b.feature_id, Anchor.A6, None, f"samples.tsv#subject:{subj}")
                    n += 1
    return n


def build_links(
    rules: Sequence[IntegrationRule],
    reg: FeatureRegistry,
    *,
    enabled_resources: Iterable[str],
    paired: bool = False,
    tss: Sequence[TSS] = (),
    relations: Optional[Mapping[str, Iterable[tuple[str, str, str]]]] = None,
) -> tuple[LinkBuilder, dict[str, str]]:
    """Run every enabled rule whose resources are enabled.

    Returns the builder and a status per rule (count, or the reason it was skipped).
    A rule with unset parameters is reported, never run with a guessed value.
    """
    enabled = set(enabled_resources)
    lb = LinkBuilder()
    status: dict[str, str] = {}
    relations = relations or {}
    for rule in rules:
        if not rule.enabled:
            status[rule.name] = "skipped: disabled"
            continue
        needed = [x for x in (rule.a, rule.b) if x not in (None, "*")]
        off = [x for x in needed if x not in enabled]
        if off:
            status[rule.name] = f"skipped: resource not enabled ({', '.join(off)})"
            continue
        try:
            fam = RuleFamily(rule.family)
            if fam is RuleFamily.overlap:
                n = link_overlap(rule, reg, lb)
            elif fam is RuleFamily.window:
                n = link_window(rule, reg, lb)
            elif fam is RuleFamily.assignment:
                if not tss:
                    raise RuleConfigError(f"rule '{rule.name}': no TSS table supplied")
                n = link_assignment(rule, reg, lb, tss)
            elif fam is RuleFamily.db_relation:
                if rule.name not in relations:
                    raise RuleConfigError(f"rule '{rule.name}': no relation table supplied")
                n = link_db_relation(rule, reg, lb, relations[rule.name])
            elif fam is RuleFamily.membership:
                n = link_membership(rule, reg, lb)
            else:
                n = link_same_subject(rule, reg, lb, paired)
            status[rule.name] = f"ok: {n} links"
        except RuleConfigError as exc:
            status[rule.name] = f"not run: {exc}"
    return lb, status
