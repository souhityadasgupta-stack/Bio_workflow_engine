"""[GATE] checks, anchor integration/link gates, the R.1-R.8 module runner and CLI.

All values below are test fixtures chosen for the test, not recommended thresholds.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest
import yaml

from bio_workflow.cli import main
from bio_workflow.contracts import (
    AccessionRow,
    FeatureRow,
    IntegrationConfig,
    IntegrationRule,
    LinkRow,
    QCThresholds,
    SampleRow,
    TopicConfig,
    load_config,
)
from bio_workflow.gates import (
    Status,
    gate_anchor_mapping,
    gate_feature_count,
    gate_integrity,
    gate_links,
    gate_pre_analytics,
    gate_preflight,
    gate_qc,
    gate_reconcile,
)
from bio_workflow.hashing import make_writable, verify_frozen
from bio_workflow.integration import (
    TSS,
    FeatureRegistry,
    build_links,
    ids_to_bed,
    parse_interval,
    rule_params_hash,
)
from bio_workflow.modules import ModuleError, ModuleRunner, StageResult, register_adapter
from bio_workflow.scaffold import init_project

RUN_ID = "20261202_abc1234_test"


# ---------------------------------------------------------------------------
# Fixture project
# ---------------------------------------------------------------------------


def _topic(paired: bool = False) -> dict:
    return {
        "research_topic": "test topic",
        "organism": {"taxon_id": 9606, "name": "Homo sapiens"},
        "assembly": "hg38",
        "annotation": {"source": "GENCODE", "release": "test"},
        "sample_design": {
            "condition_field": "condition", "baseline_level": "ctrl",
            "contrasts": [{"name": "case_vs_ctrl", "case": "case", "control": "ctrl"}],
            "pairing_field": "subject_id" if paired else None,
        },
        "resources": [
            {"id": "atac", "class": "dna_chromatin", "material": "tissue", "enabled": True},
            {"id": "tf", "class": "regulatory_site", "material": "ChIP", "enabled": True},
            {"id": "mirna", "class": "rna_small", "material": "tissue", "enabled": True},
            {"id": "cfdna", "class": "dna_cellfree", "material": "plasma", "enabled": False},
        ],
        "literature_scope": {"keywords": "k", "date_range": "2015-2026", "languages": "en"},
    }


def _integration(**over) -> dict:
    d = {
        "assembly": "hg38",
        "rules": [
            {"name": "tf_in_peak", "family": "overlap", "a": "tf", "b": "atac", "min_overlap_bp": 1},
            {"name": "mirna_locus", "family": "window", "a": "mirna", "b": "atac", "anchor_on": "precursor", "window_bp": 100},
            {"name": "peak_to_gene", "family": "assignment", "a": "atac", "method": "nearest_tss", "window_bp": None},
            {"name": "mirna_target", "family": "db_relation", "a": "mirna", "db": "targetdb", "release": "r1", "evidence_classes": ["validated"]},
            {"name": "same_subject", "family": "same_subject", "enabled": False},
        ],
    }
    d.update(over)
    return d


def _w(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _ydump(path: Path, data: dict) -> None:
    _w(path, yaml.safe_dump(data, sort_keys=False))


def make_project(tmp_path: Path, *, action: str = "exclude", qc_max_dup: float | None = 0.5, quantify: dict | None = None) -> Path:
    root = init_project(tmp_path / "proj").root
    _ydump(root / "config/topic.yaml", _topic())
    _ydump(root / "config/integration.yaml", _integration())
    _ydump(root / "config/qc_thresholds.yaml", {"action_on_fail": action, "atac": {"max_dup_fraction": qc_max_dup}})
    _ydump(root / "config/run.yaml", {
        "run_label": "test",
        "resources": {"atac": {
            "preprocess": {"tool": "none", "adapter": "qc_only", "metrics": "qc_in/{resource}_metrics.tsv"},
            "map": {"tool": "none", "adapter": "skip"},
            "quantify": quantify or {"tool": "processed_matrix", "adapter": "processed_matrix", "matrix": "raw/GEO/GSM1/matrix.tsv"},
            "expected": {"feature_count": None},
            "anchor": {"releases": {"GENCODE": "test"}},
        }},
    })
    matrix = "feature_id\ts1\ts2\nchr1:100-200\t5\t6\nchr1:300-400\t1\t2\nbadid\t0\t0\n"
    _w(root / "raw/GEO/GSM1/matrix.tsv", matrix)
    sha = hashlib.sha256(matrix.encode()).hexdigest()
    cols = "file_unit_id\tsample_accession\tstudy_accession\tsource_db\tresource\tdata_format\texpected_files\tchecksum_expected\taccess\tdac_approval_id\tinclude\texclude_reason\tcitation_lit_id\tretrieved_on\n"
    _w(root / "manifests/accessions.tsv", cols + f"GSM1\tGSM1\tGSE1\tGEO\tatac\tTSV\t1\tsha256:{sha}\topen\t\ttrue\t\t\t2026-12-01\n")
    _w(root / "manifests/samples.tsv",
       "sample_id\tsubject_id\tresource\tmaterial\tcondition\tis_baseline\tbatch\treplicate\tpre_analytics\tsample_accession\n"
       "s1\t\tatac\ttissue\tcase\tfalse\tb1\t1\t\tGSM1\n")
    _w(root / "qc_in/atac_metrics.tsv", "sample_id\tdup_fraction\ns1\t0.2\n")
    return root


# ---------------------------------------------------------------------------
# R.2 integrity
# ---------------------------------------------------------------------------


def _acc(fid="R1", **kw) -> AccessionRow:
    base = dict(file_unit_id=fid, sample_accession="S1", study_accession="ST", source_db="ENA", resource="atac",
                data_format="FASTQ", expected_files=1, access="open", include=True)
    base.update(kw)
    return AccessionRow.model_validate(base)


def test_integrity_match_mismatch_and_counts(tmp_path):
    f = _w(tmp_path / "a.fq", "ACGT\n")
    good = hashlib.sha256(b"ACGT\n").hexdigest()
    g, rows = gate_integrity({"R1": [f]}, [_acc(checksum_expected=good)])
    assert g.status is Status.PASS and rows[0].match == "true"
    g, _ = gate_integrity({"R1": [f]}, [_acc(checksum_expected="0" * 64)])
    assert g.status is Status.FAIL and g.issues[0].recovery == "F2"
    g, rows = gate_integrity({"R1": [f]}, [_acc()])
    assert g.status is Status.PASS and rows[0].match == "no_published_checksum"
    g, _ = gate_integrity({"R1": []}, [_acc(expected_files=2)])
    assert g.status is Status.FAIL
    empty = _w(tmp_path / "e.fq", "")
    g, _ = gate_integrity({"R1": [empty]}, [_acc()])
    assert any(i.recovery == "F3" for i in g.issues)
    # Excluded units are not checked.
    g, _ = gate_integrity({}, [_acc(include=False, exclude_reason="F1: not needed")])
    assert g.status is Status.PASS


def test_integrity_multi_file_checksums(tmp_path):
    a = _w(tmp_path / "r1.fq", "A\n")
    b = _w(tmp_path / "r2.fq", "B\n")
    md5a = hashlib.md5(b"A\n").hexdigest()
    exp = f"r1.fq=md5:{md5a};r2.fq={'0' * 32}"
    g, rows = gate_integrity({"R1": [a, b]}, [_acc(expected_files=2, checksum_expected=exp)])
    assert [r.match for r in rows] == ["true", "false"]
    assert g.status is Status.FAIL


# ---------------------------------------------------------------------------
# R.3 reconcile and pre-analytics
# ---------------------------------------------------------------------------


def _s(sid, cond="case", base=False, res="atac", acc=None, **kw) -> SampleRow:
    return SampleRow.model_validate(dict(sample_id=sid, resource=res, material="m", condition=cond, is_baseline=base,
                                         batch="b", replicate="1", sample_accession=acc, **kw))


def test_reconcile():
    accs = [_acc("R1", sample_accession="S1"), _acc("R2", sample_accession="S2"), _acc("R3", sample_accession="S3")]
    smps = [_s("x1", acc="S1"), _s("x2", acc="S2", cond="ctrl", base=True)]
    g = gate_reconcile(accs, smps, "atac", "ctrl")
    assert g.status is Status.FAIL
    assert [i.item for i in g.issues] == ["R3"]
    smps.append(_s("x3", acc="S3", cond="ctrl", base=False))
    g = gate_reconcile(accs, smps, "atac", "ctrl")
    assert [i.item for i in g.issues] == ["x3"]  # is_baseline disagrees with baseline level
    dup = [_s("x1", acc="S1"), _s("x1b", acc="S1")]
    g = gate_reconcile([_acc("R1", sample_accession="S1")], dup, "atac")
    assert "several samples" in g.issues[0].message


def test_pre_analytics():
    smps = [_s("p1", res="cfdna"), _s("p2", res="cfdna", pre_analytics='{"tube": "EDTA"}'), _s("t1")]
    g = gate_pre_analytics(smps, ["cfdna"], required=["tube", "kit"])
    msgs = {(i.item, i.message) for i in g.issues}
    assert ("p1", "[MISSING: pre-analytic metadata]") in msgs
    assert ("p2", "[MISSING: pre_analytics.kit]") in msgs
    assert all(i.item != "t1" for i in g.issues)


# ---------------------------------------------------------------------------
# R.4 QC
# ---------------------------------------------------------------------------


def _qc(action, **atac):
    return QCThresholds.model_validate({"action_on_fail": action, "atac": atac})


METRICS = [{"sample_id": "s1", "frip": "0.30"}, {"sample_id": "s2", "frip": "0.05"}]


def test_qc_actions():
    g, rows = gate_qc(METRICS, _qc("exclude", min_frip=0.1), "atac")
    assert g.status is Status.FAIL and g.details["failed_samples"] == ["s2"]
    assert [r.status for r in rows] == ["pass", "fail"]
    g, _ = gate_qc(METRICS, _qc("flag_only", min_frip=0.1), "atac")
    assert g.status is Status.FLAG and g.passed
    g, _ = gate_qc(METRICS, _qc("stop_run", min_frip=0.01), "atac")
    assert g.status is Status.PASS


def test_qc_never_passes_unconfigured():
    g, rows = gate_qc(METRICS, _qc("exclude", min_frip=None), "atac")
    assert g.status is Status.UNCONFIGURED and not g.passed
    assert {r.status for r in rows} == {"unconfigured"}
    g, _ = gate_qc(METRICS, _qc("[CUSTOMIZE: flag_only | exclude | stop_run]", min_frip=0.1), "atac")
    assert g.status is Status.UNCONFIGURED
    g, _ = gate_qc(METRICS, _qc("exclude"), "atac")
    assert g.status is Status.UNCONFIGURED  # no thresholds declared at all


def test_qc_missing_metric():
    g, rows = gate_qc([{"sample_id": "s1"}], _qc("exclude", min_frip=0.1), "atac")
    assert rows[0].status == "missing" and g.status is Status.FAIL


def test_feature_count_gate():
    assert gate_feature_count(10, None, "x").status is Status.UNCONFIGURED
    assert gate_feature_count(10, "[CUSTOMIZE]", "x").status is Status.UNCONFIGURED
    assert gate_feature_count(10, 10, "x").status is Status.PASS
    assert gate_feature_count(9, 10, "x").status is Status.FAIL


# ---------------------------------------------------------------------------
# R.7 anchors and C5 links
# ---------------------------------------------------------------------------


def _f(fid, chrom=None, start=None, end=None, **kw) -> FeatureRow:
    return FeatureRow(feature_id=fid, resource=fid.split(":")[0], feature_type="x", chrom=chrom, start=start, end=end,
                      source="test", **kw)


def test_anchor_gate():
    feats = [_f("atac:p1", "chr1", 0, 10)]
    assert gate_anchor_mapping(feats, [], {"GENCODE": "test"}, "atac").status is Status.PASS
    g = gate_anchor_mapping(feats, ["atac:bad"], {"GENCODE": "test"}, "atac")
    assert g.status is Status.FAIL and g.issues[0].recovery == "F4" and g.details["n_unmapped"] == 1
    g = gate_anchor_mapping(feats, [], {"miRBase": "[MISSING: release]"}, "atac")
    assert g.status is Status.FAIL and "release not recorded" in g.issues[0].message


def test_interval_parse_and_f4_conversion():
    assert str(parse_interval("chr2:1,000-2,000")) == "chr2:1000-2000"
    with pytest.raises(ValueError):
        parse_interval("chr1:20-10")
    ivs, log = ids_to_bed(["chr1:1-5", "foo", "chrX:7-9"])
    assert len(ivs) == 2 and log.unmatched == ["foo"]


def _registry() -> FeatureRegistry:
    reg = FeatureRegistry(assembly="hg38")
    reg.add(_f("atac:p1", "chr1", 100, 200))
    reg.add(_f("atac:p2", "chr1", 1000, 1100))
    reg.add(_f("tf:s1", "chr1", 150, 160))
    reg.add(_f("tf:s2", "chr2", 150, 160))
    reg.add(_f("mirna:m1", "chr1", 250, 260))
    return reg


def test_links_built_from_config_and_pass_gate():
    integ = IntegrationConfig.model_validate(_integration())
    topic = TopicConfig.model_validate(_topic())
    reg = _registry()
    tss = [TSS("ENSG01", "chr1", 90), TSS("ENSG02", "chr1", 1200)]
    rel = {"mirna_target": [("mirna:m1", "gene:ENSG01", "validated"), ("mirna:m1", "gene:ENSG02", "predicted")]}
    lb, status = build_links(integ.rules, reg, enabled_resources=topic.enabled, tss=tss, relations=rel)
    assert status["tf_in_peak"] == "ok: 1 links"
    assert status["mirna_locus"] == "ok: 1 links"  # m1 is 50 bp from p1
    assert status["peak_to_gene"] == "ok: 2 links"
    assert status["mirna_target"] == "ok: 1 links"  # 'predicted' filtered by evidence_classes
    assert status["same_subject"] == "skipped: disabled"
    by_rule = {lk.rule_name: lk for lk in lb.links}
    assert by_rule["mirna_locus"].distance_bp == 50
    assert by_rule["tf_in_peak"].params_hash == rule_params_hash(integ.rule("tf_in_peak"))
    gene_ids = ["gene:ENSG01", "gene:ENSG02"]
    g = gate_links(lb.links, reg.rows(), integ, topic, extra_ids=gene_ids, chrom_sizes={"chr1": 10_000, "chr2": 10_000})
    assert g.status is Status.PASS, g.summary()


def test_unset_rule_parameters_are_not_guessed():
    d = _integration()
    d["rules"][0]["min_overlap_bp"] = None
    d["rules"][1]["window_bp"] = "[CUSTOMIZE]"
    integ = IntegrationConfig.model_validate(d)
    lb, status = build_links(integ.rules, _registry(), enabled_resources=["atac", "tf", "mirna"])
    assert status["tf_in_peak"].startswith("not run:") and "min_overlap_bp" in status["tf_in_peak"]
    assert status["mirna_locus"].startswith("not run:")
    assert status["peak_to_gene"].startswith("not run:")  # no TSS table supplied
    assert not lb.links


def test_rules_skip_disabled_resources():
    integ = IntegrationConfig.model_validate(_integration())
    _, status = build_links(integ.rules, _registry(), enabled_resources=["atac", "mirna"])
    assert status["tf_in_peak"] == "skipped: resource not enabled (tf)"


def test_link_gate_failures():
    integ = IntegrationConfig.model_validate(_integration())
    topic = TopicConfig.model_validate(_topic())
    reg = _registry()
    lb, _ = build_links(integ.rules, reg, enabled_resources=topic.enabled)
    good = lb.links[0]
    dangling = good.model_copy(update={"link_id": "LK-00090", "feature_b": "atac:nope"})
    drift = good.model_copy(update={"link_id": "LK-00091", "params_hash": "sha256:" + "0" * 64})
    same = LinkRow(link_id="LK-00092", rule_family="same_subject", rule_name="same_subject", feature_a="atac:p1",
                   feature_b="tf:s1", anchor="A6", params_hash=rule_params_hash(integ.rule("same_subject")),
                   evidence_source="samples.tsv")
    rows = reg.rows() + [_f("atac:mm10", "chr1", 0, 5, assembly="mm10")]
    g = gate_links([good, dangling, drift, same], rows, integ, topic, chrom_sizes={"chr1": 150})
    msgs = " | ".join(i.message for i in g.issues)
    assert g.status is Status.FAIL
    assert "dangling feature id 'atac:nope'" in msgs
    assert "parameter drift" in msgs
    assert "no pairing_field" in msgs
    assert any(i.recovery == "F6" and "mm10" in i.message for i in g.issues)
    assert any(i.recovery == "F6" and "beyond chr1" in i.message for i in g.issues)


def test_same_subject_requires_pairing():
    d = _integration()
    d["rules"][-1] = {"name": "same_subject", "family": "same_subject", "a": "atac", "b": "tf", "enabled": True}
    integ = IntegrationConfig.model_validate(d)
    reg = FeatureRegistry()
    reg.add(_f("atac:p1", "chr1", 0, 10, subject_id="P1"))
    reg.add(_f("tf:s1", "chr1", 0, 10, subject_id="P1"))
    _, status = build_links(integ.rules, reg, enabled_resources=["atac", "tf"], paired=False)
    assert "pairing_field" in status["same_subject"]
    lb, status = build_links(integ.rules, reg, enabled_resources=["atac", "tf"], paired=True)
    assert status["same_subject"] == "ok: 1 links"


# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------


def test_preflight(tmp_path):
    root = init_project(tmp_path / "p").root
    g = gate_preflight(root, min_free_gb=None)
    assert g.status is Status.FAIL  # template configs still hold placeholders
    assert any(i.item == "min_free_space_gb" for i in g.issues)
    g = gate_preflight(root, min_free_gb=10**9)
    assert any(i.item == "disk" for i in g.issues)


# ---------------------------------------------------------------------------
# Module runner R.1-R.8
# ---------------------------------------------------------------------------


def test_module_runner_processed_matrix_route(tmp_path):
    root = make_project(tmp_path)
    results = ModuleRunner(root, RUN_ID, "atac").run()
    assert [r.stage for r in results] == ["R.1", "R.2", "R.3", "R.4", "R.5", "R.6", "R.7", "R.8"]
    assert all(r.ok for r in results), [(r.stage, r.status, r.message) for r in results]
    md = root / "modalities" / "atac" / RUN_ID
    reg = (md / "feature_registry.tsv").read_text(encoding="utf-8")
    assert "atac:chr1:100-200\tatac\tdna_chromatin\tchr1\t100\t200" in reg
    assert "badid\tunmatched" in (md / "conversion_log.tsv").read_text(encoding="utf-8")  # F4 logged, not dropped
    assert (root / "raw/GEO/GSM1/DOWNLOAD.json").exists()
    assert (root / f"qc/{RUN_ID}/R2_integrity_atac.tsv").read_text(encoding="utf-8").count("\ttrue") == 1
    assert (root / f"logs/{RUN_ID}/atac/module_run.json").exists()
    assert verify_frozen(md, check_permissions=False).ok
    # Frozen folders are never overwritten.
    again = ModuleRunner(root, RUN_ID, "atac").run(["R.6"])
    assert again[0].status == "failed" and "frozen" in again[0].message
    make_writable(root)


def test_module_runner_qc_exclude_and_stop(tmp_path):
    root = make_project(tmp_path, qc_max_dup=0.1)
    res = ModuleRunner(root, RUN_ID, "atac").run(["R.4"])
    assert res[0].ok and res[0].excluded_samples == ["s1"]
    root2 = make_project(tmp_path / "b", action="stop_run", qc_max_dup=0.1)
    res = ModuleRunner(root2, RUN_ID, "atac").run(["R.4"])
    assert res[0].status == "failed"
    root3 = make_project(tmp_path / "c", qc_max_dup=None)
    res = ModuleRunner(root3, RUN_ID, "atac").run(["R.4"])
    assert res[0].status == "failed" and "unconfigured" in res[0].message


def test_module_runner_checksum_failure_stops(tmp_path):
    root = make_project(tmp_path)
    make_writable(root / "raw")
    (root / "raw/GEO/GSM1/matrix.tsv").write_text("tampered\n", encoding="utf-8")
    res = ModuleRunner(root, RUN_ID, "atac").run()
    assert [r.stage for r in res] == ["R.1", "R.2"] and res[-1].status == "failed"
    assert res[-1].gates[0].issues[0].recovery == "F2"


def test_command_adapter_runs_argv_and_refuses_placeholder_tool(tmp_path):
    script = (
        "import sys, pathlib; out = pathlib.Path(sys.argv[1]); "
        "(out / 'feature_by_sample.tsv').write_text('feature_id\\ts1\\nchr1:0-10\\t3\\n'); "
        "(out / 'feature_annotation.tsv').write_text('feature_id\\tchrom\\tstart\\tend\\nchr1:0-10\\tchr1\\t0\\t10\\n')"
    )
    quant = {"tool": "python", "adapter": "command", "command": [sys.executable, "-c", script, "{out}"]}
    root = make_project(tmp_path, quantify=quant)
    res = ModuleRunner(root, RUN_ID, "atac").run(["R.6", "R.7"])
    assert all(r.ok for r in res), [(r.stage, r.message) for r in res]
    assert (root / f"work/{RUN_ID}/atac/_all/quantify/feature_by_sample.tsv").exists()
    assert not (root / f"work/{RUN_ID}/atac/_all/quantify.tmp").exists()

    bad = make_project(tmp_path / "b", quantify={"tool": "[CUSTOMIZE: macs3 | homer]", "adapter": "command", "command": ["x"]})
    res = ModuleRunner(bad, RUN_ID, "atac").run(["R.6"])
    assert res[0].status == "failed" and "tool is unset" in res[0].message


def test_command_adapter_failure_is_reported(tmp_path):
    quant = {"tool": "python", "adapter": "command", "command": [sys.executable, "-c", "import sys; sys.exit(3)"]}
    root = make_project(tmp_path, quantify=quant)
    res = ModuleRunner(root, RUN_ID, "atac").run(["R.6"])
    assert res[0].status == "failed" and "exited 3" in res[0].message


def test_runner_refuses_disabled_resource_and_bad_run_id(tmp_path):
    root = make_project(tmp_path)
    with pytest.raises(ModuleError, match="disabled"):
        ModuleRunner(root, RUN_ID, "cfdna")
    with pytest.raises(ModuleError, match="run_id"):
        ModuleRunner(root, "run 1", "atac")
    assert not (root / "modalities" / "cfdna").exists()


def test_custom_adapter_registration(tmp_path):
    @register_adapter("R.5", "unit_test_mapper")
    def _mapper(ctx, cfg):
        return StageResult("R.5", "done", f"mapped with {cfg['tool']}")

    root = make_project(tmp_path)
    run = load_config(root / "config/run.yaml").model_dump()
    run["resources"]["atac"]["map"] = {"tool": "unit", "adapter": "unit_test_mapper"}
    _ydump(root / "config/run.yaml", run)
    res = ModuleRunner(root, RUN_ID, "atac").run(["R.5"])
    assert res[0].message == "mapped with unit"


def test_dry_run_writes_nothing(tmp_path):
    root = make_project(tmp_path)
    res = ModuleRunner(root, RUN_ID, "atac", dry_run=True).run()
    assert all(r.status in ("dry_run", "skipped") for r in res), [(r.stage, r.status, r.message) for r in res]
    assert not (root / "modalities" / "atac").exists()
    assert not (root / "raw/GEO/GSM1/DOWNLOAD.json").exists()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_init_validate_run(tmp_path, capsys):
    proj = tmp_path / "cli_proj"
    assert main(["init", str(proj)]) == 0
    assert main(["validate", "--project", str(proj)]) == 0
    assert main(["validate", "--project", str(proj), "--strict"]) == 1
    root = make_project(tmp_path / "x")
    assert main(["run", "--project", str(root), "--resource", "atac", "--run-id", RUN_ID, "--stages", "R.1:R.3"]) == 0
    assert main(["run", "--project", str(root), "--resource", "cfdna", "--run-id", RUN_ID]) == 3
    out = capsys.readouterr().out
    assert "R.3 [done]" in out and "disabled" in out
    make_writable(root)
