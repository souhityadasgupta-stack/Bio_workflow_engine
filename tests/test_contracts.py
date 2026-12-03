"""Contracts C1-C7, packs, placeholders, hashing/freeze and scaffold."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from bio_workflow import TAG_SUGGESTED, unverified_tag
from bio_workflow.contracts import (
    CONFIG_MODELS,
    AccessionRow,
    AnalysisOutput,
    ConcordanceResult,
    EvidencePack,
    FeatureRow,
    LinkRow,
    LiteraturePack,
    LiteratureRecord,
    RunSummary,
    SampleRow,
    TopicConfig,
    export_json_schemas,
    find_unset,
    is_placeholder,
    load_config,
    validate_tsv,
)
from bio_workflow.gates import Status, gate_configs
from bio_workflow.hashing import (
    FreezeError,
    atomic_write_text,
    checksum_matches,
    freeze_dir,
    make_writable,
    sha256_bytes,
    sha256_json,
    verify_frozen,
)
from bio_workflow.scaffold import CONFIG_TEMPLATES, TREE_DIRS, ScaffoldError, init_project, template_dir

ROOT = Path(__file__).resolve().parents[1]
H64 = "a" * 64


# ---------------------------------------------------------------------------
# Tags and placeholders
# ---------------------------------------------------------------------------


def test_suggested_tag_is_exact_em_dash():
    assert TAG_SUGGESTED == "[SUGGESTED — VERIFY]"
    assert unverified_tag("q") == "[UNVERIFIED / REQUIRES LIVE LOOKUP: q]"


@pytest.mark.parametrize(
    "value,expected",
    [("[CUSTOMIZE]", True), ("[CUSTOMIZE: x]", True), ("[MISSING: release]", True), ("[MISSING]", True),
     ("hg38", False), (None, False), (5, False), ("[SUGGESTED — VERIFY]", False)],
)
def test_is_placeholder(value, expected):
    assert is_placeholder(value) is expected


def test_find_unset_lists_paths():
    tree = {"a": "[CUSTOMIZE]", "b": {"c": None, "d": 3}, "e": ["ok", "[MISSING: x]"]}
    assert sorted(find_unset(tree)) == ["a", "b.c", "e[1]"]
    assert find_unset(tree, include_null=False) == ["a", "e[1]"]


# ---------------------------------------------------------------------------
# C2 config templates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(CONFIG_MODELS))
def test_config_templates_validate_and_keep_placeholders(name):
    model = load_config(ROOT / "config" / name)
    assert find_unset(model), f"{name} template should keep [CUSTOMIZE]/[MISSING] placeholders"


def test_templates_contain_no_invented_thresholds():
    qc = load_config(ROOT / "config" / "qc_thresholds.yaml")
    for rid in ("atac", "cfdna", "ctdna", "mirna", "prot", "metab"):
        for k, v in qc.for_resource(rid).items():
            assert v is None, f"qc_thresholds.{rid}.{k} must be null in the template"
    integ = load_config(ROOT / "config" / "integration.yaml")
    for r in integ.rules:
        extra = r.model_extra or {}
        for key in ("window_bp", "min_overlap_bp"):
            if key in extra:
                assert extra[key] is None


def test_gate_configs_strict_vs_template():
    assert gate_configs(ROOT / "config").status is Status.PASS
    strict = gate_configs(ROOT / "config", strict=True)
    assert strict.status is Status.FAIL
    assert any("topic.yaml:research_topic" == i.item for i in strict.issues)


def test_topic_enabled_and_not_available():
    t = load_config(ROOT / "config" / "topic.yaml")
    assert t.enabled == ["atac", "mirna", "tf"]
    assert set(t.not_available) == {"cfdna", "ctdna", "prot", "metab"}
    assert t.sample_design.paired is False


def test_topic_rejects_duplicate_resource_ids():
    data = load_config(ROOT / "config" / "topic.yaml").model_dump(by_alias=True)
    data["resources"].append(dict(data["resources"][0]))
    with pytest.raises(ValidationError, match="duplicate resource ids"):
        TopicConfig.model_validate(data)


# ---------------------------------------------------------------------------
# C1
# ---------------------------------------------------------------------------


def _acc(**kw):
    base = dict(file_unit_id="RUN1", sample_accession="S1", study_accession="ST1", source_db="ena",
                resource="atac", data_format="FASTQ", expected_files=2, access="open", include=True)
    base.update(kw)
    return AccessionRow.model_validate(base)


def test_accession_row_rules():
    assert _acc().source_db == "ENA"
    with pytest.raises(ValidationError, match="dac_approval_id"):
        _acc(access="controlled")
    assert _acc(access="controlled", dac_approval_id="DAC-1").dac_approval_id == "DAC-1"
    with pytest.raises(ValidationError, match="exclude_reason"):
        _acc(include=False)
    with pytest.raises(ValidationError):
        _acc(citation_lit_id="Smith2020")
    with pytest.raises(ValidationError):
        _acc(resource="ATAC seq")


def test_sample_row_json_and_ids():
    s = SampleRow.model_validate(dict(sample_id="s1", resource="cfdna", material="plasma", condition="case",
                                      is_baseline="false", batch="b1", replicate="1",
                                      pre_analytics='{"tube": "EDTA"}', age="61"))
    assert s.pre_analytics == {"tube": "EDTA"}
    assert s.model_extra == {"age": "61"}  # covariates kept as given
    with pytest.raises(ValidationError):
        SampleRow.model_validate(dict(sample_id="John Smith", resource="x", material="m", condition="c",
                                      is_baseline=True, batch="b", replicate="1"))


def test_validate_tsv_reports_line_numbers(tmp_path):
    p = tmp_path / "accessions.tsv"
    p.write_text(
        "file_unit_id\tsample_accession\tstudy_accession\tsource_db\tresource\tdata_format\texpected_files\t"
        "checksum_expected\taccess\tdac_approval_id\tinclude\texclude_reason\tcitation_lit_id\tretrieved_on\n"
        "R1\tS1\tST\tENA\tatac\tFASTQ\t1\t\topen\t\ttrue\t\t\t\n"
        "R2\tS2\tST\tEGA\tatac\tFASTQ\t1\t\tcontrolled\t\ttrue\t\t\t\n",
        encoding="utf-8",
    )
    rows, errors = validate_tsv(p, AccessionRow)
    assert len(rows) == 1 and len(errors) == 1
    assert errors[0].line == 3 and "dac_approval_id" in errors[0].message


# ---------------------------------------------------------------------------
# C3-C5, C7
# ---------------------------------------------------------------------------


def _summary(**kw):
    base = dict(
        run_id="20261202_abc1234_pilot", topic_sha256=H64,
        resources={"enabled": ["atac"], "not_available": ["cfdna"]},
        pipeline={"git_commit": "abc1234", "manager": "snakemake 8"},
        configs={"run.yaml": f"sha256:{H64}"},
        samples={"n_total": 4, "n_pass": 3, "n_fail": 1, "n_rebuild": 0, "n_excluded": 0},
    )
    base.update(kw)
    return RunSummary.model_validate(base)


def test_run_summary_rules():
    assert _summary().run_id.endswith("pilot")
    for bad in ("2026-12-02_abc_x", "20261202_abc1234_has space", "20261202_ZZZZZZZ_x"):
        with pytest.raises(ValidationError):
            _summary(run_id=bad)
    with pytest.raises(ValidationError, match="both enabled and not_available"):
        _summary(resources={"enabled": ["atac"], "not_available": ["atac"]})
    with pytest.raises(ValidationError, match="exceeds n_total"):
        _summary(samples={"n_total": 1, "n_pass": 1, "n_fail": 1, "n_rebuild": 0, "n_excluded": 0})
    with pytest.raises(ValidationError):
        _summary(tools=[{"name": "fastp", "version": "[MISSING: version]", "env": "x"}])


def test_feature_row_rules():
    ok = FeatureRow(feature_id="atac:peak_1", resource="atac", feature_type="peak", chrom="chr1", start=0, end=10, source="f#L2")
    assert ok.anchors == {"A1"}
    with pytest.raises(ValidationError, match="prefixed"):
        FeatureRow(feature_id="peak_1", resource="atac", feature_type="peak", chrom="chr1", start=0, end=10, source="f")
    with pytest.raises(ValidationError, match="half-open"):
        FeatureRow(feature_id="atac:p", resource="atac", feature_type="peak", chrom="chr1", start=10, end=10, source="f")
    with pytest.raises(ValidationError, match="all set or all blank"):
        FeatureRow(feature_id="atac:p", resource="atac", feature_type="peak", chrom="chr1", source="f")
    with pytest.raises(ValidationError, match="no anchor"):
        FeatureRow(feature_id="atac:p", resource="atac", feature_type="peak", source="f")
    prot = FeatureRow.model_validate({"feature_id": "prot:P04637", "resource": "prot", "feature_type": "protein",
                                      "protein_id": "P04637", "gene_id": "", "source": "db"})
    assert prot.anchors == {"A3"} and prot.gene_id is None


def test_link_row_rules():
    row = dict(link_id="LK-00001", rule_family="overlap", rule_name="r", feature_a="a:1", feature_b="b:1",
               anchor="A1", distance_bp="0", params_hash=f"sha256:{H64}", evidence_source="integration.yaml#r")
    assert LinkRow.model_validate(row).distance_bp == 0
    assert LinkRow.model_validate({**row, "distance_bp": "."}).distance_bp is None
    with pytest.raises(ValidationError):
        LinkRow.model_validate({**row, "link_id": "L1"})
    with pytest.raises(ValidationError):
        LinkRow.model_validate({**row, "anchor": "A7"})
    with pytest.raises(ValidationError):
        LinkRow.model_validate({**row, "params_hash": "abc"})


def test_c7_models():
    with pytest.raises(ValidationError, match="held-out"):
        AnalysisOutput(output_id="OUT-001", analysis_type="predictive", path="p", method="rf", version="1")
    assert AnalysisOutput(output_id="OUT-001", analysis_type="predictive", path="p", method="rf", version="1",
                          held_out_defined_before_training=True)
    with pytest.raises(ValidationError, match="placeholder"):
        ConcordanceResult(output_id="OUT-002", contrast="c", rule_names=["r"], test="[CUSTOMIZE: fisher]",
                          background="bg", n_links=3)


# ---------------------------------------------------------------------------
# C6 literature, evidence pack
# ---------------------------------------------------------------------------


def _rec(**kw):
    base = dict(id="LIT-001", title="A title", doi="10.1/x", status="verified",
                field_status={"title": "verified", "doi": "verified"})
    base.update(kw)
    return LiteratureRecord.model_validate(base)


def test_literature_record_verification_rules():
    assert _rec().status == "verified"
    with pytest.raises(ValidationError, match="verified title"):
        _rec(field_status={"title": "unverified", "doi": "verified"}, title=unverified_tag("t"))
    with pytest.raises(ValidationError, match="DOI, PMID or PMCID"):
        _rec(field_status={"title": "verified", "doi": "unverified"}, doi=unverified_tag("doi"))
    # An unverified field may not hold a typed value.
    with pytest.raises(ValidationError, match="unverified but holds a value"):
        _rec(authors="Smith J", field_status={"title": "verified", "doi": "verified", "authors": "unverified"})
    with pytest.raises(ValidationError, match="retracted"):
        _rec(is_retracted=True)
    with pytest.raises(ValidationError, match="status_reason"):
        _rec(status="excluded")
    r = _rec(status="unverified", status_reason="no live access", title=unverified_tag("q"),
             field_status={"title": "unverified"}, doi=None)
    assert r.title.startswith("[UNVERIFIED")


def test_literature_pack_verified_flag():
    pk = LiteraturePack(lit_id="lit_x", retrieved_on="2026-12-02", plan_sha256=H64, records=[_rec()])
    assert pk.verified
    pk2 = LiteraturePack(lit_id="lit_x", retrieved_on="2026-12-02", plan_sha256=H64, network_status="unreachable",
                         unresolved_queries=["Q-1: " + unverified_tag("x")])
    assert not pk2.verified
    with pytest.raises(ValidationError, match="duplicate LIT"):
        LiteraturePack(lit_id="l", retrieved_on="d", plan_sha256=H64, records=[_rec(), _rec()])


def test_evidence_pack_rules():
    ref = {"lit_id": "l", "sha256": f"sha256:{H64}"}
    f = {"id": "F-0001", "type": "t", "value": 1, "source": "s"}
    EvidencePack(run_id="r", report_version=1, topic="t", facts=[f], literature_pack=ref)
    with pytest.raises(ValidationError, match="duplicate fact"):
        EvidencePack(run_id="r", report_version=1, topic="t", facts=[f, f], literature_pack=ref)
    with pytest.raises(ValidationError):
        EvidencePack(run_id="r", report_version=1, topic="t", facts=[{**f, "id": "F-1"}], literature_pack=ref)


def test_export_json_schemas(tmp_path):
    paths = export_json_schemas(tmp_path)
    names = {p.name for p in paths}
    assert {"C1_accessions.schema.json", "C4_feature_registry.schema.json", "C5_links.schema.json",
            "C6_literature_pack.schema.json", "evidence_pack.schema.json"} <= names
    assert json.loads((tmp_path / "C5_links.schema.json").read_text())["title"] == "LinkRow"


# ---------------------------------------------------------------------------
# Hashing and freeze
# ---------------------------------------------------------------------------


def test_hash_helpers(tmp_path):
    assert sha256_json({"b": 1, "a": 2}) == sha256_json({"a": 2, "b": 1})
    p = atomic_write_text(tmp_path / "f.txt", "hello")
    assert not (tmp_path / "f.txt.tmp").exists()
    ok, algo, _ = checksum_matches(p, sha256_bytes(b"hello"))
    assert ok and algo == "sha256"
    ok, algo, _ = checksum_matches(p, "md5:5d41402abc4b2a76b9719d911017c592")
    assert ok and algo == "md5"
    assert checksum_matches(p, "0" * 32)[0] is False
    with pytest.raises(ValueError):
        checksum_matches(p, "xyz")


def test_freeze_and_verify(tmp_path):
    d = tmp_path / "modalities" / "atac" / "run"
    atomic_write_text(d / "a.tsv", "x\n")
    atomic_write_text(d / "sub" / "b.tsv", "y\n")
    freeze_dir(d, stage="R.8")
    rep = verify_frozen(d)
    assert rep.ok, rep
    with pytest.raises(FreezeError, match="already frozen"):
        freeze_dir(d)
    make_writable(d)
    (d / "a.tsv").write_text("changed\n")
    (d / "new.tsv").write_text("z\n")
    rep = verify_frozen(d, check_permissions=False)
    assert not rep.ok and rep.modified == ["a.tsv"] and rep.added == ["new.tsv"]


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="root ignores POSIX write bits; Windows has no read-only directories")
def test_frozen_tree_rejects_writes(tmp_path):
    d = tmp_path / "frozen"
    atomic_write_text(d / "a.tsv", "x\n")
    freeze_dir(d)
    with pytest.raises(PermissionError):
        (d / "a.tsv").write_text("y")
    make_writable(d)


def test_freeze_refuses_empty(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(FreezeError, match="empty"):
        freeze_dir(tmp_path / "empty")


# ---------------------------------------------------------------------------
# Scaffold
# ---------------------------------------------------------------------------


def test_scaffold_creates_tree(tmp_path):
    res = init_project(tmp_path / "proj")
    root = res.root
    for d in TREE_DIRS:
        assert (root / d).is_dir(), d
    for name in CONFIG_TEMPLATES:
        assert (root / "config" / name).read_bytes() == (template_dir() / name).read_bytes()
    for f in ("config/search_plan.yaml", "config/slurm/profile.yaml", "manifests/accessions.tsv",
              "manifests/samples.tsv", "manifests/resources.tsv", "README.md", "schemas/C4_feature_registry.schema.json"):
        assert (root / f).exists(), f
    assert "[MISSING: account]" in (root / "config/slurm/profile.yaml").read_text(encoding="utf-8")
    # Existing files are kept unless --force.
    (root / "config" / "topic.yaml").write_text("edited", encoding="utf-8")
    res2 = init_project(root)
    assert "config/topic.yaml" in res2.skipped_files
    assert (root / "config" / "topic.yaml").read_text(encoding="utf-8") == "edited"


def test_scaffold_rejects_whitespace(tmp_path):
    with pytest.raises(ScaffoldError):
        init_project(tmp_path / "my project")
