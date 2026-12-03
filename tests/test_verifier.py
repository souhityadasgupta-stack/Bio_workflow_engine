"""Literature client (mocked, offline), evidence pack builder and R3 verifier V1-V12.

All bibliographic records here are synthetic fixtures served by a fake transport
(DOI prefix 10.5555 is the DOI handbook's example prefix). Nothing is fetched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

import pytest
import yaml

from bio_workflow import TAG_SUGGESTED
from bio_workflow.cli import main
from bio_workflow.contracts import (
    AnalysisConfig,
    LiteraturePack,
    LiteraturePlan,
    RunConfig,
    RunSummary,
    TopicConfig,
)
from bio_workflow.hashing import atomic_write_json, atomic_write_text
from bio_workflow.literature import (
    CROSSREF,
    EUTILS,
    IDCONV,
    OPENALEX,
    LiteratureClient,
    NetworkError,
    NotFound,
    OfflineTransport,
    recheck_record,
    render_bibtex,
    run_plan,
    write_literature,
)
from bio_workflow.reporting import (
    ReportVerifier,
    build_evidence_pack,
    build_header,
    numbers_in,
    parse_draft,
    write_evidence_pack,
)
from bio_workflow.scaffold import init_project

H64 = "b" * 64
DOI = "10.5555/test.0001"
PMID = "90000001"
PMCID = "PMC9000001"
TITLE = "Synthetic test record on chromatin accessibility"
ABSTRACT = "We profiled 20 tumours and found accessibility changes in 12 of 20 tumours."


# ---------------------------------------------------------------------------
# Fake transport
# ---------------------------------------------------------------------------


class FakeTransport:
    """Routes URLs to handlers; records every call; never touches the network."""

    def __init__(self, routes: dict[str, Callable[[dict], Any]]):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, params: Optional[dict] = None) -> bytes:
        params = dict(params or {})
        self.calls.append((url, params))
        for prefix, fn in self.routes.items():
            if url.startswith(prefix):
                out = fn({"url": url, **params})
                if isinstance(out, Exception):
                    raise out
                return out if isinstance(out, bytes) else json.dumps(out).encode()
        raise NotFound(url)


def _esummary(title=TITLE, pubtype=("Journal Article",), pmcid=PMCID):
    ids = [{"idtype": "doi", "value": DOI}, {"idtype": "pubmed", "value": PMID}]
    if pmcid:
        ids.append({"idtype": "pmc", "value": pmcid})
    return {"result": {"uids": [PMID], PMID: {
        "title": title + ".", "fulljournalname": "Journal of Test Data", "pubdate": "2021 Mar",
        "authors": [{"name": "Doe J"}, {"name": "Roe R"}], "articleids": ids, "pubtype": list(pubtype)}}}


def _crossref(title=TITLE, updated_by=()):
    return {"message": {"DOI": DOI, "title": [title], "container-title": ["Journal of Test Data"],
                        "issued": {"date-parts": [[2021, 3]]}, "author": [{"given": "J", "family": "Doe"}],
                        "type": "journal-article", "URL": f"https://doi.org/{DOI}",
                        "updated-by": [{"type": t} for t in updated_by]}}


def _openalex(title=TITLE):
    return {"title": title, "publication_year": 2021, "doi": f"https://doi.org/{DOI}",
            "ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{PMID}", "pmcid": PMCID},
            "primary_location": {"source": {"display_name": "Journal of Test Data"}}, "is_retracted": False,
            "cited_by_count": 3, "concepts": []}


EFETCH = (
    f"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>{PMID}</PMID><Article><Abstract>"
    f"<AbstractText>{ABSTRACT}</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
).encode()


def online_routes(**over) -> dict:
    r = {
        f"{EUTILS}/esearch.fcgi": lambda p: {"esearchresult": {"idlist": [PMID]}},
        f"{EUTILS}/esummary.fcgi": lambda p: _esummary(),
        f"{EUTILS}/efetch.fcgi": lambda p: EFETCH,
        CROSSREF: lambda p: _crossref(),
        OPENALEX: lambda p: _openalex(),
        IDCONV: lambda p: {"records": [{"pmcid": PMCID, "pmid": PMID, "doi": DOI}]},
    }
    r.update(over)
    return r


def _plan(**kw) -> LiteraturePlan:
    d = {"lit_id": "lit_2026-12-02_v1", "built_from": {"topic_sha256": H64},
         "queries": [{"id": "Q-atac", "source": "pubmed", "term": '"test topic" AND ATAC-seq'}],
         "filters": {"date_range": "2015-2026", "exclude_retracted": True}, "max_per_query": 5, "approved_by": "reviewer"}
    d.update(kw)
    return LiteraturePlan.model_validate(d)


def _client(routes) -> LiteratureClient:
    return LiteratureClient(FakeTransport(routes), api_key="", today=lambda: "2026-12-02")


# ---------------------------------------------------------------------------
# Literature client
# ---------------------------------------------------------------------------


def test_run_plan_verifies_record_from_live_sources():
    res = run_plan(_plan(), _client(online_routes()), plan_sha256=H64, resource_ids=["atac"])
    pk = res.pack
    assert pk.network_status == "ok" and pk.verified
    (r,) = pk.records
    assert r.id == "LIT-001" and r.status == "verified"
    assert r.title == TITLE and r.doi == DOI and r.pmid == PMID and r.pmcid == PMCID
    assert r.authors == "Doe J, Roe R"  # verbatim from PubMed, never typed
    assert r.year == "2021" and r.journal == "Journal of Test Data"
    assert all(v == "verified" for k, v in r.field_status.items())
    assert r.resources == ["atac"] and r.query_ids == ["Q-atac"]
    assert r.evidence_snippets[0].text == ABSTRACT
    assert r.relevance_by is None  # L3 relevance is a human step


def test_offline_never_fabricates():
    plan = _plan()
    client = LiteratureClient(OfflineTransport(), today=lambda: "2026-12-02")
    pk = run_plan(plan, client, plan_sha256=H64).pack
    assert pk.records == []
    assert pk.network_status == "unreachable" and not pk.verified
    assert pk.unresolved_queries == ['Q-atac: [UNVERIFIED / REQUIRES LIVE LOOKUP: "test topic" AND ATAC-seq]']


def test_placeholder_queries_are_not_sent():
    t = FakeTransport(online_routes())
    plan = _plan(queries=[{"id": "Q-topic", "source": "pubmed", "term": '"[CUSTOMIZE: topic terms]"'}])
    pk = run_plan(plan, LiteratureClient(t, today=lambda: "2026-12-02"), plan_sha256=H64).pack
    assert t.calls == [] and pk.records == []
    assert pk.unresolved_queries == ["Q-topic: [MISSING: approved query term for Q-topic]"]
    pk = run_plan(_plan(max_per_query="[CUSTOMIZE]"), LiteratureClient(t), plan_sha256=H64).pack
    assert t.calls == [] and pk.records == []


def test_crossref_title_mismatch_leaves_doi_unverified():
    routes = online_routes(**{CROSSREF: lambda p: _crossref(title="A different paper entirely")})
    (r,) = run_plan(_plan(), _client(routes), plan_sha256=H64).pack.records
    assert r.field_status["doi"] == "unverified"
    assert r.doi == "[UNVERIFIED / REQUIRES LIVE LOOKUP: doi for PMID 90000001]"
    assert r.field_status["title"] == "verified"  # PubMed + OpenAlex agree
    assert r.status == "verified"  # title + PMID pass


def test_single_source_is_not_verified():
    routes = online_routes(**{CROSSREF: lambda p: NotFound(p["url"]), OPENALEX: lambda p: NotFound(p["url"])})
    (r,) = run_plan(_plan(), _client(routes), plan_sha256=H64).pack.records
    assert r.status == "unverified" and "title" in r.status_reason
    assert r.title.startswith("[UNVERIFIED / REQUIRES LIVE LOOKUP:")


def test_retracted_record_is_excluded_and_not_rendered():
    routes = online_routes(**{f"{EUTILS}/esummary.fcgi": lambda p: _esummary(pubtype=("Journal Article", "Retracted Publication"))})
    pk = run_plan(_plan(), _client(routes), plan_sha256=H64).pack
    (r,) = pk.records
    assert r.status == "excluded" and r.is_retracted and "retracted" in r.status_reason
    assert render_bibtex(pk) == ""


def test_network_failure_midway_is_partial():
    routes = online_routes(**{f"{EUTILS}/esearch.fcgi": lambda p: NetworkError("proxy refused")})
    plan = _plan(queries=[
        {"id": "Q-atac", "source": "pubmed", "term": "a"},
        {"id": "Q-cfdna", "source": "europepmc", "term": "b"},
    ])
    routes["https://www.ebi.ac.uk"] = lambda p: {"resultList": {"result": []}}
    pk = run_plan(plan, _client(routes), plan_sha256=H64).pack
    assert pk.network_status == "partial" and not pk.verified
    assert pk.unresolved_queries == ["Q-atac: [UNVERIFIED / REQUIRES LIVE LOOKUP: a]"]


def test_bibtex_and_outputs(tmp_path):
    client = _client(online_routes())
    res = run_plan(_plan(), client, plan_sha256=H64)
    bib = render_bibtex(res.pack)
    assert "@article{LIT-001," in bib and f"doi = {{{DOI}}}" in bib and "author = {Doe J and Roe R}" in bib
    paths = write_literature(tmp_path / "lit", res, client)
    assert (tmp_path / "lit" / "raw" / "0001.json").exists()  # raw responses kept with query + timestamp
    assert "LIT-001\ttitle\tverified" in paths["verification"].read_text(encoding="utf-8")


def test_recheck_record_states():
    rec = run_plan(_plan(), _client(online_routes()), plan_sha256=H64).pack.records[0]
    assert recheck_record(rec, _client(online_routes()))[0] == "same"
    changed = online_routes(**{CROSSREF: lambda p: _crossref(title="Renamed")})
    assert recheck_record(rec, _client(changed))[0] == "changed"
    retracted = online_routes(**{CROSSREF: lambda p: _crossref(updated_by=("retraction",))})
    assert recheck_record(rec, _client(retracted))[0] == "retracted"
    assert recheck_record(rec, LiteratureClient(OfflineTransport()))[0] == "unreachable"


# ---------------------------------------------------------------------------
# Evidence pack + verifier fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path):
    root = init_project(tmp_path / "proj").root
    topic = TopicConfig.model_validate({
        "research_topic": "test topic", "organism": {"taxon_id": 9606, "name": "Homo sapiens"}, "assembly": "hg38",
        "annotation": {"source": "GENCODE", "release": "test"},
        "sample_design": {"condition_field": "condition", "baseline_level": "ctrl",
                          "contrasts": [{"name": "c", "case": "case", "control": "ctrl"}], "pairing_field": None},
        "resources": [{"id": "atac", "class": "dna_chromatin", "material": "t", "enabled": True},
                      {"id": "mirna", "class": "rna_small", "material": "t", "enabled": True},
                      {"id": "cfdna", "class": "dna_cellfree", "material": "plasma", "enabled": False}],
        "literature_scope": {"keywords": "k", "date_range": "2015-2026", "languages": "en"},
    })
    rs = RunSummary.model_validate({
        "run_id": "20261202_abc1234_test", "topic_sha256": H64,
        "resources": {"enabled": ["atac", "mirna"], "not_available": ["cfdna"]},
        "pipeline": {"git_commit": "abc1234", "manager": "snakemake"},
        "configs": {"run.yaml": f"sha256:{H64}"},
        "tools": [{"name": "fastp", "version": "0.23.4", "env": "sha256:" + H64}],
        "samples": {"n_total": 4, "n_pass": 3, "n_fail": 1, "n_rebuild": 0, "n_excluded": 0},
        "outputs": [{"id": "OUT-001", "path": "analysis/x/concordance/c.json", "sha256": H64, "analysis_type": "concordance"},
                    {"id": "OUT-002", "path": "analysis/x/diff/atac/c.tsv", "sha256": H64, "analysis_type": "differential"}],
    })
    rs_path = atomic_write_json(root / "results" / rs.run_id / "run_summary.json", rs.model_dump(mode="json"))

    # Literature: LIT-001 verified and human-accepted; LIT-002 unverified.
    pk = run_plan(_plan(), _client(online_routes()), plan_sha256=H64, resource_ids=["atac"]).pack
    r1 = pk.records[0].model_copy(update={"relevance": "Background for ATAC changes.", "relevance_by": "human", "scope": "background"})
    r2 = pk.records[0].model_copy(update={"id": "LIT-002", "status": "unverified", "status_reason": "test",
                                          "title": "[UNVERIFIED / REQUIRES LIVE LOOKUP: t]",
                                          "field_status": {**pk.records[0].field_status, "title": "unverified"}})
    pk = pk.model_copy(update={"records": [r1, r2]})
    lit_path = atomic_write_json(root / "literature" / pk.lit_id / "literature_pack.json", pk.model_dump(mode="json"))
    pk = LiteraturePack.model_validate_json(lit_path.read_text(encoding="utf-8"))

    ev = build_evidence_pack(run_summary=rs, topic=topic, literature_pack=pk, literature_pack_path=lit_path,
                             report_version=1, run_summary_path=rs_path)
    ev_path = write_evidence_pack(root, ev)
    header = build_header(ev, evidence_pack_path=ev_path, literature_pack=pk, literature_pack_path=lit_path,
                          drafting_model="test-model")
    fid = {f.type: f.id for f in ev.facts}
    run_cfg = RunConfig.model_validate({"resources": {"atac": {"preprocess": {"tool": "none", "trim": False}}}})
    ana_cfg = AnalysisConfig.model_validate({"concordance": {"test": "fisher", "seed": 42},
                                             "differential": {"padj_method": "BH"}})
    return dict(root=root, ev=ev, ev_path=ev_path, pk=pk, lit_path=lit_path, header=header, fid=fid,
                run_cfg=run_cfg, ana_cfg=ana_cfg, rs_path=rs_path)


def _clean_body(fid: dict) -> str:
    return (
        "## Results\n\n"
        f"RUN FACT: The run included 4 samples [{fid['samples.n_total']}], of which 3 passed QC [{fid['samples.n_pass']}].\n"
        f"ATAC and miRNA effects were concordant [{fid['concordance']}].\n\n"
        "LITERATURE: A prior study reported accessibility changes in 12 of 20 tumours [LIT-001].\n\n"
        f"HYPOTHESIS / NEXT STEP: Hypothesis: the shared regions may reflect common regulators [{fid['concordance']}]. "
        f"Suggestion: confirm the regulator list. {TAG_SUGGESTED}\n"
        "Suggestion: add plasma data, which is not available [MISSING: cfDNA cohort].\n"
    )


def _verify(env, body: str, *, header: Optional[str] = None, recheck=lambda r: ("same", "test")):
    v = ReportVerifier(env["ev"], env["pk"], run_cfg=env["run_cfg"], analysis_cfg=env["ana_cfg"],
                       evidence_pack_path=env["ev_path"], literature_pack_path=env["lit_path"], recheck=recheck)
    return v.verify((env["header"] if header is None else header) + "\n" + body)


def _failed(res, gate):
    return [f for f in res.findings if f.gate == gate and f.verdict == "FAIL"]


# ---------------------------------------------------------------------------
# Evidence pack and header
# ---------------------------------------------------------------------------


def test_evidence_pack_contents(env):
    ev = env["ev"]
    assert ev.literature_pack.accepted_ids == ["LIT-001"]  # LIT-002 unverified, not accepted
    assert ev.not_available == ["cfdna"]
    conc = ev.fact(env["fid"]["concordance"])
    assert conc.output_id == "OUT-001"
    assert [f.id for f in ev.facts] == [f"F-{i:04d}" for i in range(1, len(ev.facts) + 1)]
    with pytest.raises(FileExistsError):
        write_evidence_pack(env["root"], ev)  # a report version is never overwritten


def test_header_layout(env):
    h = env["header"]
    assert "| Report | 20261202_abc1234_test / v1 |" in h
    assert "enabled: atac, mirna · not available: cfdna" in h
    assert "· VERIFIED |" in h
    assert "| Human reviewer | [MISSING: name] · YYYY-MM-DD |" in h


def test_numbers_extraction_ignores_ids_and_tags():
    assert numbers_in("In 12 of 20 [F-0001] [LIT-003] hg38 GSE295378 R.4 [MISSING: 5 days] OUT-001") == ["12", "20"]
    assert numbers_in("Run on 2026-12-02 with 1,200 reads and 3.5%") == ["2026-12-02", "1,200", "3.5%"]


def test_parse_draft_blocks():
    d = parse_draft("| Field | Value |\n|---|---|\n| Report | x |\n\n### RUN FACT\nA [F-0001]. B [F-0002].\n\n"
                    "**LITERATURE:** C [LIT-001].\n\nHYPOTHESIS / NEXT STEP: Hypothesis: D.\n")
    assert d.header["Report"] == "x"
    assert [(s.block.value, s.text) for s in d.sentences] == [
        ("RUN FACT", "A [F-0001]."), ("RUN FACT", "B [F-0002]."),
        ("LITERATURE", "C [LIT-001]."), ("HYPOTHESIS / NEXT STEP", "Hypothesis: D."),
    ]


# ---------------------------------------------------------------------------
# V1-V12
# ---------------------------------------------------------------------------


def test_clean_draft_passes_all_gates(env):
    res = _verify(env, _clean_body(env["fid"]))
    assert res.overall == "PASS", [(f.gate, f.reason, f.text) for f in res.findings]
    assert not res.draft_rejected and res.rejected_sentences == []
    assert res.header_line().startswith("V1–V12: PASS (")


def test_v1_unknown_fact_rejects_draft(env):
    res = _verify(env, "RUN FACT: Something happened [F-0999].\n")
    assert _failed(res, "V1") and res.draft_rejected


def test_v2_run_fact_numbers_must_match(env):
    fid = env["fid"]
    res = _verify(env, f"RUN FACT: The run included 5 samples [{fid['samples.n_total']}].\n")
    assert _failed(res, "V2")[0].reason.startswith("numbers ['5']")
    res = _verify(env, "RUN FACT: The run included 4 samples.\n")
    assert "without a fact ID" in _failed(res, "V2")[0].reason
    # Unlabelled prose is held to RUN FACT rules.
    res = _verify(env, "About 7 samples failed.\n")
    assert _failed(res, "V2")


def test_v3_no_new_numbers_in_hypothesis(env):
    res = _verify(env, "HYPOTHESIS / NEXT STEP: Hypothesis: about 30 regions are affected.\n")
    assert _failed(res, "V3")
    ok = _verify(env, "HYPOTHESIS / NEXT STEP: Hypothesis: the 12 of 20 pattern may recur [LIT-001].\n")
    assert not _failed(ok, "V3")


def test_v4_lit_ids_must_be_verified_and_accepted(env):
    res = _verify(env, "LITERATURE: Something [LIT-002].\n")
    assert "status is unverified" in _failed(res, "V4")[0].reason and res.draft_rejected
    res = _verify(env, "LITERATURE: Something [LIT-077].\n")
    assert "not in literature pack" in _failed(res, "V4")[0].reason


def test_v5_typed_bibliographic_data(env):
    for text in ("LITERATURE: As shown by Smith et al., 2019 [LIT-001].",
                 "LITERATURE: See (Smith, 2019) [LIT-001].",
                 "LITERATURE: See doi 10.1038/nature12345 [LIT-001].",
                 "LITERATURE: See PMID: 12345678 [LIT-001]."):
        assert _failed(_verify(env, text + "\n"), "V5"), text
    ok = _verify(env, "LITERATURE: A missing source [UNVERIFIED / REQUIRES LIVE LOOKUP: doi 10.1038/x Smith et al., 2019].\n")
    assert not _failed(ok, "V5")


def test_v6_literature_numbers_from_snippets(env):
    res = _verify(env, "LITERATURE: Changes were seen in 15 tumours [LIT-001].\n")
    assert "15" in _failed(res, "V6")[0].reason


def test_v7_stale_record_and_offline(env):
    body = _clean_body(env["fid"])
    res = _verify(env, body, recheck=lambda r: ("changed", "Crossref title differs"))
    assert _failed(res, "V7") and res.draft_rejected and res.stale_records == ["LIT-001"]
    res = _verify(env, body, recheck=None)
    assert res.gate_status["V7"] == "SKIPPED" and res.overall == "INCOMPLETE"


def test_v8_retraction_rejects_citing_sentences(env):
    res = _verify(env, _clean_body(env["fid"]), recheck=lambda r: ("retracted", "Crossref"))
    fails = _failed(res, "V8")
    assert fails and all("LIT-001" in f.text for f in fails)


def test_v9_agreement_needs_concordance_output(env):
    fid = env["fid"]
    res = _verify(env, f"RUN FACT: ATAC and miRNA signals were concordant [{fid['samples.n_total']}].\n")
    assert _failed(res, "V9")
    ok = _verify(env, "HYPOTHESIS / NEXT STEP: Hypothesis: ATAC and miRNA signals may be concordant.\n")
    assert not _failed(ok, "V9")


def test_v10_methods_match_config(env):
    res = _verify(env, "RUN FACT: ATAC reads were adapter-trimmed before mapping.\n")
    assert "trim=false" in _failed(res, "V10")[0].reason
    assert not _failed(_verify(env, "RUN FACT: ATAC reads were not trimmed.\n"), "V10")
    res = _verify(env, f"RUN FACT: The concordance test used seed 7 [{env['fid']['concordance']}].\n")
    assert any("seed 7" in f.reason for f in _failed(res, "V10"))
    res = _verify(env, "RUN FACT: P-values were adjusted with Bonferroni correction.\n")
    assert any("Bonferroni" in f.reason for f in _failed(res, "V10"))


def test_v11_tag_hygiene(env):
    for bad in ("[TBD]", "[SUGGESTED - VERIFY]", "[CUSTOMIZE: x]", "[MISSING]", "[UNVERIFIED]"):
        res = _verify(env, f"HYPOTHESIS / NEXT STEP: Suggestion: check this {bad}.\n")
        assert _failed(res, "V11"), bad
    ok = _verify(env, f"HYPOTHESIS / NEXT STEP: Suggestion: check this {TAG_SUGGESTED} [MISSING: owner] "
                      "[link](https://example.org).\n")
    assert not _failed(ok, "V11")


def test_v12_pack_hashes(env):
    bad_header = env["header"].replace(env["header"].split("Evidence pack | sha256:")[1][:64], "0" * 64)
    res = _verify(env, _clean_body(env["fid"]), header=bad_header)
    assert _failed(res, "V12") and res.draft_rejected
    res = _verify(env, _clean_body(env["fid"]), header="")
    assert len(_failed(res, "V12")) == 2


def test_verification_tsv_rows(env):
    res = _verify(env, "RUN FACT: The run included 5 samples [F-0004].\n")
    tsv = res.to_tsv().splitlines()
    assert tsv[0] == "gate\tverdict\tscope\tsentence_id\tblock\treason\tsentence"
    assert any(line.startswith("V2\tFAIL\tsentence\tS001\tRUN FACT\t") for line in tsv)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_verify_report_offline(env, tmp_path):
    draft = atomic_write_text(env["ev_path"].parent / "drafts" / "results.md", env["header"] + "\n" + _clean_body(env["fid"]))
    args = ["verify-report", "--draft", str(draft), "--evidence-pack", str(env["ev_path"]),
            "--literature-pack", str(env["lit_path"]), "--offline"]
    assert main(args) == 2  # INCOMPLETE: V7 cannot re-check offline
    tsv = (env["ev_path"].parent / "verification.tsv").read_text(encoding="utf-8")
    assert "V7\tSKIPPED\tsummary" in tsv
    bad = atomic_write_text(tmp_path / "bad.md", env["header"] + "\nRUN FACT: 99 samples [F-0004].\n")
    assert main(["verify-report", "--draft", str(bad), "--evidence-pack", str(env["ev_path"]),
                 "--literature-pack", str(env["lit_path"]), "--offline"]) == 1


def test_cli_lit_check_offline(tmp_path):
    root = init_project(tmp_path / "p").root
    plan = yaml.safe_load((root / "config/literature_plan.yaml").read_text(encoding="utf-8"))
    plan.update({"lit_id": "lit_2026-12-02_v1", "max_per_query": 5, "approved_by": None})
    plan["queries"] = [{"id": "Q-atac", "source": "pubmed", "term": "test topic AND ATAC-seq"}]
    (root / "config/literature_plan.yaml").write_text(yaml.safe_dump(plan), encoding="utf-8")
    assert main(["lit-check", "--project", str(root), "--offline"]) == 3  # plan not approved
    assert main(["lit-check", "--project", str(root), "--offline", "--allow-unapproved"]) == 2
    pk = json.loads((root / "literature/lit_2026-12-02_v1/literature_pack.json").read_text(encoding="utf-8"))
    assert pk["records"] == [] and pk["network_status"] == "unreachable"
    assert pk["unresolved_queries"] == ["Q-atac: [UNVERIFIED / REQUIRES LIVE LOOKUP: test topic AND ATAC-seq]"]
    # An existing pack is never overwritten.
    assert main(["lit-check", "--project", str(root), "--offline", "--allow-unapproved"]) == 3
