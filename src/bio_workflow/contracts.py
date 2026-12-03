"""Pydantic v2 models for contracts C1-C7, the evidence pack and the literature pack.

Spec references: §2.2 (topic.yaml), §2.4 (run.yaml), §5.1-5.7 (contracts and
config schemas).

Design rules
------------
* Config models accept the spec's placeholders (``[CUSTOMIZE: ...]``,
  ``[MISSING: ...]``, ``null``). ``find_unset()`` lists every unresolved value so
  ``validate --strict`` and the pre-flight gate can refuse to run on them.
  Nothing here supplies a default threshold, window or path.
* Data contracts (C1, C3-C7, packs) are strict: they describe files a run
  produced, so a placeholder there is an error unless the spec allows it
  (e.g. literature fields kept as ``[UNVERIFIED / REQUIRES LIVE LOOKUP: ...]``).
"""

from __future__ import annotations

import csv
import io
import json
import re
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Literal, Optional, Sequence, Type, TypeVar

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

# ---------------------------------------------------------------------------
# Placeholders
# ---------------------------------------------------------------------------

PLACEHOLDER_RE = re.compile(r"\[(?:CUSTOMIZE|MISSING)(?::[^\]]*)?\]")
UNVERIFIED_RE = re.compile(r"\[UNVERIFIED / REQUIRES LIVE LOOKUP: [^\]]+\]")
FACT_ID_RE = re.compile(r"^F-\d{4}$")
LIT_ID_RE = re.compile(r"^LIT-\d{3,}$")
OUTPUT_ID_RE = re.compile(r"^OUT-\d{3,}$")
LINK_ID_RE = re.compile(r"^LK-\d{5,}$")
SHA256_RE = re.compile(r"^(sha256:)?[0-9a-f]{64}$")
RUN_ID_RE = re.compile(r"^\d{8}_[0-9a-f]{7,40}_[A-Za-z0-9][A-Za-z0-9._-]*$")
RESOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def is_placeholder(value: Any) -> bool:
    """True if ``value`` is a string holding a [CUSTOMIZE...] / [MISSING...] tag."""
    return isinstance(value, str) and bool(PLACEHOLDER_RE.search(value))


def find_unset(obj: Any, path: str = "", *, include_null: bool = True) -> list[str]:
    """Return dotted paths of every unresolved value in a config tree.

    A value is unresolved if it is a string containing a placeholder tag, or
    (when ``include_null``) ``None``. Works on dicts, lists, and pydantic models.
    """
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="python", by_alias=True, exclude_unset=True)
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(find_unset(v, f"{path}.{k}" if path else str(k), include_null=include_null))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out.extend(find_unset(v, f"{path}[{i}]", include_null=include_null))
    elif obj is None:
        if include_null and path:
            out.append(path)
    elif is_placeholder(obj):
        out.append(path)
    return out


def normalise_sha256(value: str) -> str:
    """Return the bare 64-hex digest from ``sha256:<hex>`` or ``<hex>``."""
    v = value.strip().lower()
    return v[7:] if v.startswith("sha256:") else v


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class ResourceClass(str, Enum):
    """§2.3 resource classes. Users may add classes via ``other:<name>``."""

    dna_chromatin = "dna_chromatin"
    dna_cellfree = "dna_cellfree"
    dna_variant = "dna_variant"
    dna_methylation = "dna_methylation"
    rna_bulk = "rna_bulk"
    rna_single_cell = "rna_single_cell"
    rna_small = "rna_small"
    regulatory_site = "regulatory_site"
    protein = "protein"
    metabolite = "metabolite"
    co_enzyme = "co_enzyme"
    sample_phenotype = "sample_phenotype"


class Anchor(str, Enum):
    """§2.3 anchor spaces A1-A6."""

    A1 = "A1"  # genomic interval, chrom:start-end, 0-based half-open
    A2 = "A2"  # gene/transcript, Ensembl ID
    A3 = "A3"  # protein, UniProt accession
    A4 = "A4"  # pathway/network
    A5 = "A5"  # metabolite, ChEBI/HMDB/KEGG
    A6 = "A6"  # sample/condition


# Primary anchor per resource class (§2.3 table). Used by R.7 to decide which
# registry columns are mandatory for a feature of that class.
PRIMARY_ANCHOR: dict[str, Anchor] = {
    "dna_chromatin": Anchor.A1,
    "dna_cellfree": Anchor.A1,
    "dna_variant": Anchor.A1,
    "dna_methylation": Anchor.A1,
    "rna_bulk": Anchor.A2,
    "rna_single_cell": Anchor.A2,
    "rna_small": Anchor.A1,
    "regulatory_site": Anchor.A1,
    "protein": Anchor.A3,
    "metabolite": Anchor.A5,
    "co_enzyme": Anchor.A5,
    "sample_phenotype": Anchor.A6,
}


class RuleFamily(str, Enum):
    """§2.6 link grammar rule families."""

    overlap = "overlap"
    window = "window"
    assignment = "assignment"
    db_relation = "db_relation"
    membership = "membership"
    same_subject = "same_subject"


class Access(str, Enum):
    open = "open"
    controlled = "controlled"


class RecordStatus(str, Enum):
    verified = "verified"
    unverified = "unverified"
    excluded = "excluded"


class FieldStatus(str, Enum):
    verified = "verified"
    unverified = "unverified"


class LitScope(str, Enum):
    method = "method"
    background = "background"
    comparable_finding = "comparable_finding"
    contradicting_finding = "contradicting_finding"


class StatementBlock(str, Enum):
    """§4.1 the three kinds of statement."""

    run_fact = "RUN FACT"
    literature = "LITERATURE"
    hypothesis = "HYPOTHESIS / NEXT STEP"


# ---------------------------------------------------------------------------
# Base classes
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    """Data contract base: unknown columns rejected, whitespace stripped."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, use_enum_values=True)


class _Open(BaseModel):
    """Config base: extra keys allowed (users add resources/tools freely)."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True, use_enum_values=True)


def _blank_to_none(v: Any) -> Any:
    if isinstance(v, str) and v.strip() in {"", ".", "NA", "na", "None", "null"}:
        return None
    return v


def _no_placeholder(v: Any, field: str) -> Any:
    if is_placeholder(v):
        raise ValueError(f"{field} holds an unresolved placeholder: {v!r}")
    return v


# ---------------------------------------------------------------------------
# C1 Manifests (§5.2, §5.3)
# ---------------------------------------------------------------------------

KNOWN_SOURCE_DBS = {
    "SRA", "ENA", "DDBJ", "GEO", "GDC", "ENCODE", "EGA", "DBGAP", "JGA", "PRIDE",
    "METABOLIGHTS", "METABOLOMICS_WORKBENCH", "ARRAYEXPRESS", "BIOSTUDIES", "ICGC",
    "CPTAC", "CNGB", "GSA", "INHOUSE",
}


class AccessionRow(_Strict):
    """C1 ``manifests/accessions.tsv`` (§5.2)."""

    file_unit_id: str = Field(min_length=1)
    sample_accession: str = Field(min_length=1)
    study_accession: str = Field(min_length=1)
    source_db: str
    resource: str
    data_format: str = Field(min_length=1)
    expected_files: int = Field(ge=0)
    checksum_expected: Optional[str] = None
    access: Access
    dac_approval_id: Optional[str] = None
    include: bool
    exclude_reason: Optional[str] = None
    citation_lit_id: Optional[str] = None
    retrieved_on: Optional[str] = None

    _blanks = field_validator(
        "checksum_expected", "dac_approval_id", "exclude_reason", "citation_lit_id", "retrieved_on",
        mode="before",
    )(_blank_to_none)

    @field_validator("source_db")
    @classmethod
    def _source_db(cls, v: str) -> str:
        # The spec lists the enum with "…": known values are normalised, others
        # are allowed but must be an upper-case token without spaces.
        up = v.strip().upper()
        if " " in up or not up:
            raise ValueError(f"source_db must be a single token, got {v!r}")
        return up

    @field_validator("resource")
    @classmethod
    def _resource(cls, v: str) -> str:
        if not RESOURCE_ID_RE.match(v):
            raise ValueError(f"resource id {v!r} must be lower-case snake_case")
        return v

    @field_validator("citation_lit_id")
    @classmethod
    def _lit(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not LIT_ID_RE.match(v):
            raise ValueError(f"citation_lit_id must look like LIT-001, got {v!r}")
        return v

    @field_validator("retrieved_on")
    @classmethod
    def _date(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
            raise ValueError("retrieved_on must be YYYY-MM-DD")
        return v

    @model_validator(mode="after")
    def _conditionals(self) -> "AccessionRow":
        if self.access == Access.controlled.value and not self.dac_approval_id:
            raise ValueError(f"{self.file_unit_id}: controlled access requires dac_approval_id")
        if not self.include and not self.exclude_reason:
            raise ValueError(f"{self.file_unit_id}: include=false requires exclude_reason")
        return self


class SampleRow(_Strict):
    """C1 ``manifests/samples.tsv`` (§5.3). Covariate columns are allowed as extras."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    sample_id: str = Field(min_length=1)
    subject_id: Optional[str] = None
    resource: str
    material: str = Field(min_length=1)
    condition: str = Field(min_length=1)
    is_baseline: bool
    batch: str = Field(min_length=1)
    replicate: str = Field(min_length=1)
    pre_analytics: Optional[dict[str, Any]] = None
    # Optional explicit join to accessions.tsv; if absent, sample_accession == sample_id.
    sample_accession: Optional[str] = None

    _blanks = field_validator("subject_id", "sample_accession", mode="before")(_blank_to_none)

    @field_validator("sample_id")
    @classmethod
    def _safe_id(cls, v: str) -> str:
        if re.search(r"\s", v):
            raise ValueError(f"sample_id {v!r} must not contain whitespace")
        return v

    @field_validator("pre_analytics", mode="before")
    @classmethod
    def _json(cls, v: Any) -> Any:
        v = _blank_to_none(v)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except json.JSONDecodeError as exc:
                raise ValueError(f"pre_analytics must be a JSON object: {exc}") from exc
        return v


class ResourceRow(_Strict):
    """C1 ``manifests/resources.tsv``: external databases + releases used."""

    db: str = Field(min_length=1)
    release: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: Optional[str] = None
    retrieved_on: Optional[str] = None
    licence: Optional[str] = None

    _blanks = field_validator("sha256", "retrieved_on", "licence", mode="before")(_blank_to_none)

    @field_validator("release", "path")
    @classmethod
    def _resolved(cls, v: str, info) -> str:
        return _no_placeholder(v, info.field_name)


# ---------------------------------------------------------------------------
# C2 Configs (§2.2, §2.4, §4.3, §5.6)
# ---------------------------------------------------------------------------


class Organism(_Open):
    taxon_id: Any
    name: Any


class Annotation(_Open):
    source: Any
    release: Any


class Contrast(_Open):
    name: Any
    case: Any
    control: Any


class SampleDesign(_Open):
    condition_field: Any
    baseline_level: Any
    contrasts: list[Contrast] = Field(min_length=1)
    pairing_field: Any = None

    @property
    def paired(self) -> bool:
        p = self.pairing_field
        return isinstance(p, str) and bool(p.strip()) and not is_placeholder(p) and p.strip() != "null"


class ResourceDecl(_Open):
    id: str
    # str, not ResourceClass: users may declare new classes ("add new ones freely").
    class_: str = Field(alias="class")
    material: Any
    enabled: bool

    model_config = ConfigDict(extra="allow", populate_by_name=True, str_strip_whitespace=True)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not RESOURCE_ID_RE.match(v):
            raise ValueError(f"resource id {v!r} must be lower-case snake_case")
        return v


class LiteratureScope(_Open):
    keywords: Any
    date_range: Any
    languages: Any


class TopicConfig(_Open):
    """``config/topic.yaml`` (§2.2)."""

    research_topic: Any
    organism: Organism
    assembly: Any
    annotation: Annotation
    sample_design: SampleDesign
    resources: list[ResourceDecl] = Field(min_length=1)
    literature_scope: LiteratureScope

    @model_validator(mode="after")
    def _unique_ids(self) -> "TopicConfig":
        ids = [r.id for r in self.resources]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate resource ids in topic.yaml: {sorted(dupes)}")
        return self

    @property
    def enabled(self) -> list[str]:
        return [r.id for r in self.resources if r.enabled]

    @property
    def not_available(self) -> list[str]:
        return [r.id for r in self.resources if not r.enabled]

    def resource(self, rid: str) -> ResourceDecl:
        for r in self.resources:
            if r.id == rid:
                return r
        raise KeyError(rid)


class RunConfig(_Open):
    """``config/run.yaml`` (§2.4). Per-resource blocks are free-form: each stage
    block conventionally has ``tool`` and ``params``; R-module adapters read them."""

    resources: dict[str, dict[str, Any]] = Field(default_factory=dict)
    run_label: Any = None


class QCThresholds(_Open):
    """``config/qc_thresholds.yaml`` (§5.6). Keys per resource; values null until set."""

    action_on_fail: Any

    def for_resource(self, rid: str) -> dict[str, Any]:
        extra = self.model_extra or {}
        block = extra.get(rid) or {}
        if not isinstance(block, dict):
            raise ValueError(f"qc_thresholds.{rid} must be a mapping")
        return block

    @property
    def action(self) -> Optional[str]:
        a = self.action_on_fail
        if a in {"flag_only", "exclude", "stop_run"}:
            return a
        return None


class IntegrationRule(_Open):
    name: str
    family: RuleFamily
    a: Optional[str] = None
    b: Optional[str] = None
    enabled: bool = True


class IntegrationConfig(_Open):
    """``config/integration.yaml`` (§5.6)."""

    assembly: Any
    rules: list[IntegrationRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> "IntegrationConfig":
        names = [r.name for r in self.rules]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate rule names: {sorted(dupes)}")
        return self

    def rule(self, name: str) -> IntegrationRule:
        for r in self.rules:
            if r.name == name:
                return r
        raise KeyError(name)


class AnalysisConfig(_Open):
    """``config/analysis.yaml`` (§5.6). Blocks are free-form mappings."""

    differential: dict[str, Any] = Field(default_factory=dict)
    concordance: dict[str, Any] = Field(default_factory=dict)
    correlation: dict[str, Any] = Field(default_factory=dict)
    enrichment: dict[str, Any] = Field(default_factory=dict)
    multiomic: dict[str, Any] = Field(default_factory=dict)
    predictive: dict[str, Any] = Field(default_factory=dict)
    profiles: dict[str, Any] = Field(default_factory=dict)


class LitQuery(_Open):
    id: str
    source: str  # pubmed | pmc | europepmc | crossref | openalex
    term: str


class LiteraturePlan(_Open):
    """``config/literature_plan.yaml`` (§4.3)."""

    lit_id: str
    built_from: dict[str, Any] = Field(default_factory=dict)
    queries: list[LitQuery] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    max_per_query: Any = None
    approved_by: Any = None


CONFIG_MODELS: dict[str, Type[BaseModel]] = {
    "topic.yaml": TopicConfig,
    "run.yaml": RunConfig,
    "qc_thresholds.yaml": QCThresholds,
    "integration.yaml": IntegrationConfig,
    "analysis.yaml": AnalysisConfig,
    "literature_plan.yaml": LiteraturePlan,
}


# ---------------------------------------------------------------------------
# C3 Run bundle (§5.7)
# ---------------------------------------------------------------------------


class SampleCounts(_Strict):
    n_total: int = Field(ge=0)
    n_pass: int = Field(ge=0)
    n_fail: int = Field(ge=0)
    n_rebuild: int = Field(ge=0)
    n_excluded: int = Field(ge=0)

    @model_validator(mode="after")
    def _sum(self) -> "SampleCounts":
        if self.n_pass + self.n_fail + self.n_excluded > self.n_total:
            raise ValueError("n_pass + n_fail + n_excluded exceeds n_total")
        return self


class ToolRecord(_Strict):
    name: str
    version: str
    env: str

    @field_validator("version", "env")
    @classmethod
    def _resolved(cls, v: str, info) -> str:
        return _no_placeholder(v, info.field_name)


class ExternalResource(_Strict):
    db: str
    release: str
    sha256: str

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not SHA256_RE.match(v.lower()):
            raise ValueError(f"invalid sha256: {v!r}")
        return v


class OutputRef(_Strict):
    id: str
    path: str
    sha256: str
    analysis_type: Optional[str] = None

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not OUTPUT_ID_RE.match(v):
            raise ValueError(f"output id must look like OUT-001, got {v!r}")
        return v

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not SHA256_RE.match(v.lower()):
            raise ValueError(f"invalid sha256: {v!r}")
        return v


class ResourcesStatus(_Strict):
    enabled: list[str]
    not_available: list[str]


class RunSummary(_Strict):
    """C3 ``results/<run_id>/run_summary.json`` (§5.7)."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    run_id: str
    topic_sha256: str
    resources: ResourcesStatus
    pipeline: dict[str, Any]
    configs: dict[str, str]
    external_resources: list[ExternalResource] = Field(default_factory=list)
    tools: list[ToolRecord] = Field(default_factory=list)
    samples: SampleCounts
    outputs: list[OutputRef] = Field(default_factory=list)
    analysis_methods: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, v: str) -> str:
        if not RUN_ID_RE.match(v):
            raise ValueError(f"run_id {v!r} must match <YYYYMMDD>_<git_short_hash>_<label>")
        return v

    @model_validator(mode="after")
    def _overlap(self) -> "RunSummary":
        both = set(self.resources.enabled) & set(self.resources.not_available)
        if both:
            raise ValueError(f"resources both enabled and not_available: {sorted(both)}")
        ids = [o.id for o in self.outputs]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate output ids")
        return self


class QCRow(_Strict):
    """C3 ``qc_table.tsv``."""

    sample_id: str
    resource: str
    metric: str
    value: Optional[float] = None
    threshold: Optional[str] = None
    status: Literal["pass", "fail", "unconfigured", "missing"]
    action: Optional[str] = None

    _blanks = field_validator("value", "threshold", "action", mode="before")(_blank_to_none)


class ArtifactIndexRow(_Strict):
    """C3 ``artifact_index.tsv``."""

    path: str
    sha256: str
    size_bytes: int = Field(ge=0)
    stage: Optional[str] = None
    frozen_on: Optional[str] = None

    _blanks = field_validator("stage", "frozen_on", mode="before")(_blank_to_none)

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not SHA256_RE.match(v.lower()):
            raise ValueError(f"invalid sha256: {v!r}")
        return v


# ---------------------------------------------------------------------------
# C4 Feature registry (§5.4)
# ---------------------------------------------------------------------------


class FeatureRow(_Strict):
    """C4 ``integration/<run_id>/feature_registry.tsv``."""

    feature_id: str
    resource: str
    feature_type: str = Field(min_length=1)
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    strand: Optional[Literal["+", "-", "."]] = None
    gene_id: Optional[str] = None
    protein_id: Optional[str] = None
    pathway_ids: Optional[str] = None
    metabolite_id: Optional[str] = None
    source: str = Field(min_length=1)
    # Optional: assembly the interval is on, so the link gate can check it (F6).
    assembly: Optional[str] = None
    # Optional: subject for A6 / same-subject links.
    subject_id: Optional[str] = None

    _blanks = field_validator(
        "chrom", "start", "end", "strand", "gene_id", "protein_id", "pathway_ids",
        "metabolite_id", "assembly", "subject_id", mode="before",
    )(_blank_to_none)

    @model_validator(mode="after")
    def _checks(self) -> "FeatureRow":
        prefix = self.feature_id.split(":", 1)[0]
        if ":" not in self.feature_id or prefix != self.resource:
            raise ValueError(
                f"feature_id {self.feature_id!r} must be prefixed with its resource id '{self.resource}:'"
            )
        coords = (self.chrom, self.start, self.end)
        if any(c is not None for c in coords) and not all(c is not None for c in coords):
            raise ValueError(f"{self.feature_id}: chrom/start/end must be all set or all blank")
        if self.start is not None and self.end is not None:
            if self.start < 0 or self.end <= self.start:
                raise ValueError(
                    f"{self.feature_id}: interval must be 0-based half-open with 0 <= start < end"
                )
        if not self.anchors:
            raise ValueError(f"{self.feature_id}: feature has no anchor (A1-A5) mapped")
        return self

    @property
    def anchors(self) -> set[str]:
        a: set[str] = set()
        if self.chrom is not None:
            a.add("A1")
        if self.gene_id:
            a.add("A2")
        if self.protein_id:
            a.add("A3")
        if self.pathway_ids:
            a.add("A4")
        if self.metabolite_id:
            a.add("A5")
        if self.subject_id:
            a.add("A6")
        return a


# ---------------------------------------------------------------------------
# C5 Link table (§5.5)
# ---------------------------------------------------------------------------


class LinkRow(_Strict):
    """C5 ``integration/<run_id>/links.tsv``."""

    link_id: str
    rule_family: RuleFamily
    rule_name: str
    feature_a: str
    feature_b: str
    anchor: Anchor
    distance_bp: Optional[int] = None
    params_hash: str
    evidence_source: str

    _blanks = field_validator("distance_bp", mode="before")(_blank_to_none)

    @field_validator("link_id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not LINK_ID_RE.match(v):
            raise ValueError(f"link_id must look like LK-00001, got {v!r}")
        return v

    @field_validator("params_hash")
    @classmethod
    def _hash(cls, v: str) -> str:
        if not SHA256_RE.match(v.lower()):
            raise ValueError(f"params_hash must be sha256:<hex>, got {v!r}")
        return v


# ---------------------------------------------------------------------------
# C7 Analysis results (§2.7)
# ---------------------------------------------------------------------------


class DifferentialRow(_Strict):
    """C7 ``analysis/<run>/diff/<resource>/<contrast>.tsv``."""

    feature_id: str
    effect: Optional[float] = None
    se: Optional[float] = None
    p: Optional[float] = Field(default=None, ge=0, le=1)
    padj: Optional[float] = Field(default=None, ge=0, le=1)
    method: str

    _blanks = field_validator("effect", "se", "p", "padj", mode="before")(_blank_to_none)


class ConcordanceResult(_Strict):
    """C7 ``analysis/<run>/concordance/<contrast>.json``."""

    model_config = ConfigDict(extra="allow")

    output_id: str
    contrast: str
    rule_names: list[str] = Field(min_length=1)
    test: str
    background: str
    n_links: int = Field(ge=0)
    statistic: Optional[float] = None
    p: Optional[float] = Field(default=None, ge=0, le=1)
    seed: Optional[int] = None
    n_perm: Optional[int] = None

    @field_validator("output_id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not OUTPUT_ID_RE.match(v):
            raise ValueError(f"output_id must look like OUT-001, got {v!r}")
        return v

    @field_validator("test", "background")
    @classmethod
    def _resolved(cls, v: str, info) -> str:
        return _no_placeholder(v, info.field_name)


class AnalysisOutput(_Strict):
    """C7 output descriptor recorded in run_summary (method, version, params, seed)."""

    output_id: str
    analysis_type: Literal[
        "differential", "concordance", "correlation", "enrichment", "multiomic",
        "network", "predictive", "profiles",
    ]
    path: str
    method: str
    version: str
    params: dict[str, Any] = Field(default_factory=dict)
    seed: Optional[int] = None
    held_out_defined_before_training: Optional[bool] = None

    @model_validator(mode="after")
    def _predictive(self) -> "AnalysisOutput":
        if self.analysis_type == "predictive" and self.held_out_defined_before_training is not True:
            raise ValueError("predictive outputs must declare a held-out split defined before training")
        return self


# ---------------------------------------------------------------------------
# C6 Literature pack (§4.3-4.4, §5.7)
# ---------------------------------------------------------------------------


class EvidenceSnippet(_Strict):
    text: str = Field(min_length=1)
    source: str
    retrieved_on: str


BIB_FIELDS = ("title", "authors", "year", "journal", "doi", "pmid", "pmcid", "url")
PERSISTENT_IDS = ("doi", "pmid", "pmcid")


class LiteratureRecord(_Strict):
    id: str
    query_ids: list[str] = Field(default_factory=list)
    title: Optional[str] = None
    authors: Optional[str] = None
    year: Optional[str] = None
    journal: Optional[str] = None
    doi: Optional[str] = None
    pmid: Optional[str] = None
    pmcid: Optional[str] = None
    url: Optional[str] = None
    field_status: dict[str, FieldStatus] = Field(default_factory=dict)
    status: RecordStatus
    status_reason: str = ""
    is_retracted: bool = False
    is_preprint: bool = False
    resources: list[str] = Field(default_factory=list)
    scope: Optional[LitScope] = None
    relevance: Optional[str] = None
    relevance_by: Optional[Literal["human", "llm"]] = None
    evidence_snippets: list[EvidenceSnippet] = Field(default_factory=list)
    sources_seen: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not LIT_ID_RE.match(v):
            raise ValueError(f"literature id must look like LIT-001, got {v!r}")
        return v

    @model_validator(mode="after")
    def _rules(self) -> "LiteratureRecord":
        fs = {k: (v.value if isinstance(v, Enum) else v) for k, v in self.field_status.items()}
        # §4.4: verified only if title + at least one persistent ID pass.
        if self.status == RecordStatus.verified.value:
            if fs.get("title") != "verified":
                raise ValueError(f"{self.id}: status verified requires a verified title")
            if not any(fs.get(k) == "verified" for k in PERSISTENT_IDS):
                raise ValueError(f"{self.id}: status verified requires a verified DOI, PMID or PMCID")
            if self.is_retracted:
                raise ValueError(f"{self.id}: a retracted record cannot be verified")
        # An unverified field must carry the marker, never a guessed value.
        for name in BIB_FIELDS:
            val = getattr(self, name)
            if fs.get(name) == "unverified" and val is not None and not UNVERIFIED_RE.fullmatch(val):
                raise ValueError(
                    f"{self.id}: field '{name}' is unverified but holds a value; "
                    "use [UNVERIFIED / REQUIRES LIVE LOOKUP: <query>]"
                )
        if self.status in (RecordStatus.excluded.value, RecordStatus.unverified.value) and not self.status_reason:
            raise ValueError(f"{self.id}: status {self.status} requires status_reason")
        return self


class LiteraturePack(_Strict):
    """C6 ``literature/<lit_id>/literature_pack.json``."""

    lit_id: str
    retrieved_on: str
    plan_sha256: str
    records: list[LiteratureRecord] = Field(default_factory=list)
    network_status: Literal["ok", "partial", "unreachable"] = "ok"
    unresolved_queries: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> "LiteraturePack":
        ids = [r.id for r in self.records]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate LIT ids in literature pack")
        return self

    @property
    def verified(self) -> bool:
        """Header flag (§4.7): VERIFIED only if every query reached live sources."""
        return self.network_status == "ok" and not self.unresolved_queries

    def get(self, lit_id: str) -> Optional[LiteratureRecord]:
        for r in self.records:
            if r.id == lit_id:
                return r
        return None


# ---------------------------------------------------------------------------
# Evidence pack (§5.7 last paragraph)
# ---------------------------------------------------------------------------


class Fact(_Strict):
    id: str
    type: str = Field(min_length=1)
    value: Any
    source: str = Field(min_length=1)
    output_id: Optional[str] = None  # C7 output ID, required for agreement claims (V9)
    resource: Optional[str] = None

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not FACT_ID_RE.match(v):
            raise ValueError(f"fact id must look like F-0001, got {v!r}")
        return v

    @field_validator("output_id")
    @classmethod
    def _out(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not OUTPUT_ID_RE.match(v):
            raise ValueError(f"output_id must look like OUT-001, got {v!r}")
        return v


class LiteraturePackRef(_Strict):
    lit_id: str
    sha256: str
    accepted_ids: list[str] = Field(default_factory=list)
    verified: bool = False
    retrieved_on: Optional[str] = None


class EvidencePack(_Strict):
    """``reports/<run_id>/v<N>/evidence_pack.json``."""

    run_id: str
    report_version: int = Field(ge=1)
    topic: str
    facts: list[Fact]
    literature_pack: LiteraturePackRef
    not_available: list[str] = Field(default_factory=list)
    enabled: list[str] = Field(default_factory=list)
    run_summary_sha256: Optional[str] = None

    @model_validator(mode="after")
    def _unique(self) -> "EvidencePack":
        ids = [f.id for f in self.facts]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate fact ids in evidence pack")
        return self

    def fact(self, fid: str) -> Optional[Fact]:
        for f in self.facts:
            if f.id == fid:
                return f
        return None


# ---------------------------------------------------------------------------
# File I/O helpers
# ---------------------------------------------------------------------------

M = TypeVar("M", bound=BaseModel)


class RowError(BaseModel):
    file: str
    line: int
    message: str


def load_yaml(path: str | Path) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_config(path: str | Path, model: Optional[Type[M]] = None) -> M:
    """Load and validate a config YAML. Model inferred from file name if omitted."""
    p = Path(path)
    model = model or CONFIG_MODELS.get(p.name)  # type: ignore[assignment]
    if model is None:
        raise ValueError(f"no config model registered for {p.name}")
    data = load_yaml(p)
    if not isinstance(data, dict):
        raise ValueError(f"{p}: expected a YAML mapping at top level")
    return model.model_validate(data)


def read_tsv(path: str | Path) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def validate_tsv(path: str | Path, model: Type[M]) -> tuple[list[M], list[RowError]]:
    """Validate every row; return parsed rows and per-line errors (never raises on rows)."""
    rows: list[M] = []
    errors: list[RowError] = []
    p = Path(path)
    try:
        raw = read_tsv(p)
    except FileNotFoundError:
        return [], [RowError(file=str(p), line=0, message="file not found")]
    for i, r in enumerate(raw, start=2):  # line 1 is header
        clean = {k: v for k, v in r.items() if k is not None}
        try:
            rows.append(model.model_validate(clean))
        except ValidationError as exc:
            msgs = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'row'}: {e['msg']}" for e in exc.errors())
            errors.append(RowError(file=str(p), line=i, message=msgs))
    return rows, errors


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, Enum):
        return str(v.value)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, separators=(",", ":"))
    return str(v)


def rows_to_tsv(rows: Sequence[BaseModel] | Sequence[dict], columns: Optional[Sequence[str]] = None) -> str:
    dicts = [r.model_dump(mode="python", by_alias=True) if isinstance(r, BaseModel) else dict(r) for r in rows]
    if columns is None:
        columns = list(dicts[0].keys()) if dicts else []
    buf = io.StringIO()
    w = csv.writer(buf, delimiter="\t", lineterminator="\n")
    w.writerow(columns)
    for d in dicts:
        w.writerow([_cell(d.get(c)) for c in columns])
    return buf.getvalue()


def model_columns(model: Type[BaseModel]) -> list[str]:
    return [f.alias or name for name, f in model.model_fields.items()]


def write_tsv(path: str | Path, rows: Iterable[BaseModel], model: Type[BaseModel]) -> Path:
    from .hashing import atomic_write_text

    rows = list(rows)
    return atomic_write_text(path, rows_to_tsv(rows, model_columns(model)))


def load_json_model(path: str | Path, model: Type[M]) -> M:
    with open(path, "r", encoding="utf-8") as fh:
        return model.model_validate(json.load(fh))


def export_json_schemas(out_dir: str | Path) -> list[Path]:
    """Write JSON Schemas for C1-C7 + packs to ``schemas/`` (§3.4)."""
    from .hashing import atomic_write_text

    targets: dict[str, Type[BaseModel]] = {
        "C1_accessions.schema.json": AccessionRow,
        "C1_samples.schema.json": SampleRow,
        "C1_resources.schema.json": ResourceRow,
        "C2_topic.schema.json": TopicConfig,
        "C2_run.schema.json": RunConfig,
        "C2_qc_thresholds.schema.json": QCThresholds,
        "C2_integration.schema.json": IntegrationConfig,
        "C2_analysis.schema.json": AnalysisConfig,
        "C2_literature_plan.schema.json": LiteraturePlan,
        "C3_run_summary.schema.json": RunSummary,
        "C3_qc_table.schema.json": QCRow,
        "C3_artifact_index.schema.json": ArtifactIndexRow,
        "C4_feature_registry.schema.json": FeatureRow,
        "C5_links.schema.json": LinkRow,
        "C6_literature_pack.schema.json": LiteraturePack,
        "C7_differential.schema.json": DifferentialRow,
        "C7_concordance.schema.json": ConcordanceResult,
        "C7_analysis_output.schema.json": AnalysisOutput,
        "evidence_pack.schema.json": EvidencePack,
    }
    out = Path(out_dir)
    written = []
    for name, model in targets.items():
        written.append(
            atomic_write_text(out / name, json.dumps(model.model_json_schema(by_alias=True), indent=2) + "\n")
        )
    return written
