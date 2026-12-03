"""Evidence pack builder (R1), report header (§4.7) and the R3 verifier (V1-V12, §4.6).

Draft format
------------
A draft is Markdown. Statement blocks are opened by a label line (or a label at
the start of a paragraph):

    RUN FACT: ...                 ### RUN FACT            **LITERATURE**
    HYPOTHESIS / NEXT STEP: ...

Text after a label belongs to that block until the next label. Prose that
appears before any label is checked as RUN FACT (the strictest rules). Markdown
tables (lines starting with ``|``) are not sentence-checked; the §4.7 header
table is read for V12.

Verdicts
--------
Each gate gets PASS, FAIL or SKIPPED (V7 when re-checking is impossible
offline). A draft is accepted only when every gate is PASS. "Reject draft"
gates fail the whole draft; "reject sentence" gates list the sentences to send
back to R2 with their reason.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import TAG_SUGGESTED
from .contracts import (
    AnalysisConfig,
    EvidencePack,
    Fact,
    LiteraturePack,
    LiteraturePackRef,
    RunConfig,
    RunSummary,
    StatementBlock,
    TopicConfig,
    is_placeholder,
)
from .hashing import atomic_write_json, atomic_write_text, sha256_file

# ---------------------------------------------------------------------------
# R1 Evidence pack
# ---------------------------------------------------------------------------


class FactBuilder:
    def __init__(self) -> None:
        self.facts: list[Fact] = []

    def add(self, type_: str, value: Any, source: str, *, output_id: Optional[str] = None, resource: Optional[str] = None) -> Fact:
        f = Fact(id=f"F-{len(self.facts) + 1:04d}", type=type_, value=value, source=source, output_id=output_id, resource=resource)
        self.facts.append(f)
        return f


def facts_from_run_summary(rs: RunSummary, run_summary_path: str = "run_summary.json") -> FactBuilder:
    """Deterministic facts from C3. Every value is copied from the run bundle."""
    fb = FactBuilder()
    src = f"results/{rs.run_id}/{run_summary_path}"
    fb.add("run_id", rs.run_id, src)
    fb.add("resources_enabled", list(rs.resources.enabled), f"{src}#resources.enabled")
    fb.add("resources_not_available", list(rs.resources.not_available), f"{src}#resources.not_available")
    for k, v in rs.samples.model_dump().items():
        fb.add(f"samples.{k}", v, f"{src}#samples.{k}")
    for t in rs.tools:
        fb.add("tool", {"name": t.name, "version": t.version, "env": t.env}, f"{src}#tools.{t.name}")
    for e in rs.external_resources:
        fb.add("external_resource", {"db": e.db, "release": e.release}, f"{src}#external_resources.{e.db}")
    for name, h in rs.configs.items():
        fb.add("config_hash", {"file": name, "sha256": h}, f"{src}#configs.{name}")
    for m in rs.analysis_methods:
        fb.add("analysis_method", m, f"{src}#analysis_methods")
    for o in rs.outputs:
        fb.add(o.analysis_type or "output", {"path": o.path, "sha256": o.sha256}, f"{src}#outputs.{o.id}", output_id=o.id)
    return fb


def accepted_literature(pack: LiteraturePack, ids: Optional[Iterable[str]] = None) -> list[str]:
    """L3/step 15: accepted IDs are verified records whose relevance a human accepted."""
    ok = {r.id for r in pack.records if r.status == "verified" and r.relevance_by == "human" and not r.is_retracted}
    if ids is None:
        return sorted(ok)
    req = list(ids)
    bad = [i for i in req if i not in ok]
    if bad:
        raise ValueError(f"cannot accept {bad}: not verified, retracted, or relevance not human-accepted")
    return req


def build_evidence_pack(
    *,
    run_summary: RunSummary,
    topic: TopicConfig,
    literature_pack: LiteraturePack,
    literature_pack_path: str | Path,
    report_version: int,
    extra_facts: Sequence[Mapping[str, Any]] = (),
    accepted_ids: Optional[Iterable[str]] = None,
    run_summary_path: Optional[str | Path] = None,
) -> EvidencePack:
    fb = facts_from_run_summary(run_summary)
    for f in extra_facts:
        fb.add(f["type"], f["value"], f["source"], output_id=f.get("output_id"), resource=f.get("resource"))
    ref = LiteraturePackRef(
        lit_id=literature_pack.lit_id,
        sha256=f"sha256:{sha256_file(literature_pack_path)}",
        accepted_ids=accepted_literature(literature_pack, accepted_ids),
        verified=literature_pack.verified,
        retrieved_on=literature_pack.retrieved_on,
    )
    return EvidencePack(
        run_id=run_summary.run_id,
        report_version=report_version,
        topic=str(topic.research_topic),
        facts=fb.facts,
        literature_pack=ref,
        not_available=list(run_summary.resources.not_available),
        enabled=list(run_summary.resources.enabled),
        run_summary_sha256=f"sha256:{sha256_file(run_summary_path)}" if run_summary_path else None,
    )


def write_evidence_pack(project: str | Path, pack: EvidencePack) -> Path:
    out = Path(project) / "reports" / pack.run_id / f"v{pack.report_version}" / "evidence_pack.json"
    if out.exists():
        raise FileExistsError(f"{out} exists; bump the report version")
    return atomic_write_json(out, pack.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# §4.7 header
# ---------------------------------------------------------------------------


def build_header(
    pack: EvidencePack,
    *,
    evidence_pack_path: str | Path,
    literature_pack: LiteraturePack,
    literature_pack_path: str | Path,
    verification_line: str = "V1–V12: [MISSING: run verify-report]",
    drafting_model: str = "[MISSING: drafting model]",
    reviewer: str = "[MISSING: name]",
    review_date: str = "YYYY-MM-DD",
) -> str:
    lit_state = "VERIFIED" if literature_pack.verified else "NOT VERIFIED"
    rows = [
        ("Report", f"{pack.run_id} / v{pack.report_version}"),
        ("Topic", pack.topic),
        ("Resources", f"enabled: {', '.join(pack.enabled) or 'none'} · not available: {', '.join(pack.not_available) or 'none'}"),
        ("Evidence pack", f"sha256:{sha256_file(evidence_pack_path)}"),
        ("Literature pack", f"{literature_pack.lit_id} · sha256:{sha256_file(literature_pack_path)} · retrieved {literature_pack.retrieved_on} · {lit_state}"),
        ("Verification", verification_line),
        ("Drafting model", drafting_model),
        ("Human reviewer", f"{reviewer} · {review_date}"),
    ]
    return "| Field | Value |\n|---|---|\n" + "".join(f"| {k} | {v} |\n" for k, v in rows)


# ---------------------------------------------------------------------------
# Draft parsing
# ---------------------------------------------------------------------------

_LABEL_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*(RUN FACT|LITERATURE|HYPOTHESIS\s*/\s*NEXT STEP)\s*(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?\s*(.*)$"
)
_BLOCKS = {
    "RUN FACT": StatementBlock.run_fact,
    "LITERATURE": StatementBlock.literature,
    "HYPOTHESIS / NEXT STEP": StatementBlock.hypothesis,
}
FACT_REF_RE = re.compile(r"F-\d{4}")
LIT_REF_RE = re.compile(r"LIT-\d{3,}")
_CITE_BRACKET_RE = re.compile(r"\[(?:\s*(?:F-\d{4}|LIT-\d{3,})\s*[,;]?)+\]")
_ALLOWED_TAG_RES = (
    re.compile(r"^\[MISSING: [^\]]+\]$"),
    re.compile(r"^\[UNVERIFIED / REQUIRES LIVE LOOKUP: [^\]]+\]$"),
    re.compile(r"^\[(?:\s*(?:F-\d{4}|LIT-\d{3,})\s*[,;]?)+\]$"),
)
_ANY_BRACKET_RE = re.compile(r"\[[^\[\]\n]*\](?!\()")
_TAG_STRIP_RE = re.compile(r"\[(?:MISSING|UNVERIFIED / REQUIRES LIVE LOOKUP)[^\]]*\]")
_LIST_MARK_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_DATE_RE = re.compile(r"(?<![\w-])\d{4}-\d{2}-\d{2}(?![\w-])")
_NUM_RE = re.compile(r"(?<![\w.\-/:])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?%?(?![\w])")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\[(*\"'])")


@dataclass
class Sentence:
    sid: str
    block: StatementBlock
    text: str
    line: int
    labelled: bool = True

    @property
    def fact_ids(self) -> list[str]:
        return FACT_REF_RE.findall(self.text)

    @property
    def lit_ids(self) -> list[str]:
        return LIT_REF_RE.findall(self.text)


@dataclass
class ParsedDraft:
    sentences: list[Sentence]
    header: dict[str, str]
    raw: str


def _strip_md(s: str) -> str:
    s = _LIST_MARK_RE.sub("", s)
    return s.strip()


def parse_draft(text: str) -> ParsedDraft:
    header: dict[str, str] = {}
    sentences: list[Sentence] = []
    block: Optional[StatementBlock] = None
    para: list[tuple[int, str]] = []
    n = 0

    def flush() -> None:
        nonlocal n, para
        if not para:
            return
        joined = " ".join(t for _, t in para).strip()
        line0 = para[0][0]
        para = []
        if not joined:
            return
        for s in _SENT_SPLIT_RE.split(joined):
            s = s.strip()
            if not s or not re.search(r"[A-Za-z0-9]", s):
                continue
            n += 1
            sentences.append(Sentence(f"S{n:03d}", block or StatementBlock.run_fact, s, line0, labelled=block is not None))

    in_code = False
    for i, line in enumerate(text.splitlines(), start=1):
        if line.strip().startswith("```"):
            in_code = not in_code
            flush()
            continue
        if in_code:
            continue
        st = line.strip()
        if st.startswith("|"):
            flush()
            cells = [c.strip() for c in st.strip("|").split("|")]
            if len(cells) >= 2 and not set(cells[0]) <= set("-: "):
                header[cells[0]] = cells[1]
            continue
        m = _LABEL_RE.match(line)
        if m:
            flush()
            label = re.sub(r"\s*/\s*", " / ", m.group(1))
            block = _BLOCKS[label]
            rest = m.group(2).strip()
            if rest:
                para.append((i, _strip_md(rest)))
            continue
        if not st:
            flush()
            continue
        if st.startswith("#"):
            flush()
            continue
        if _LIST_MARK_RE.match(line):
            flush()
        para.append((i, _strip_md(line)))
    flush()
    return ParsedDraft(sentences=sentences, header=header, raw=text)


def numbers_in(text: str) -> list[str]:
    """Numerals as written, excluding citation IDs, allowed tags, identifiers and list markers."""
    t = _CITE_BRACKET_RE.sub(" ", text)
    t = _TAG_STRIP_RE.sub(" ", t)
    t = re.sub(r"(?:F-\d{4}|LIT-\d{3,}|OUT-\d{3,}|LK-\d{5,})", " ", t)
    dates = _DATE_RE.findall(t)
    t = _DATE_RE.sub(" ", t)
    return dates + _NUM_RE.findall(t)


def _canon(num: str) -> Optional[float]:
    s = num.replace(",", "").rstrip("%")
    try:
        return float(s)
    except ValueError:
        return None


def _value_numbers(v: Any) -> set[str]:
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    out = set()
    for raw in numbers_in(text):
        out.add(raw)
        c = _canon(raw)
        if c is not None:
            out.add(repr(c))
    return out


def _num_in(raw: str, allowed: set[str]) -> bool:
    if raw in allowed:
        return True
    c = _canon(raw)
    return c is not None and repr(c) in allowed


# ---------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------

GATES = ("V1", "V2", "V3", "V4", "V5", "V6", "V7", "V8", "V9", "V10", "V11", "V12")
DRAFT_LEVEL = {"V1", "V4", "V7", "V11", "V12"}

AGREEMENT_RE = re.compile(
    r"\b(match(?:es|ed|ing)?|concordan(?:t|ce)|correlat(?:es|ed|ion|ing)|agree(?:s|d|ment)?|consistent with|in line with|mirror(?:s|ed)?|recapitulat\w*|coincid\w*)\b",
    re.I,
)
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\]\)]+", re.I)
PMID_RE = re.compile(r"\bPMID\s*:?\s*\d+|\bPMC\d{4,}\b", re.I)
AUTHOR_YEAR_RES = (
    re.compile(r"\b[A-Z][\w'\-]+\s+et\s+al\.?,?\s*\(?\s*(?:19|20)\d{2}"),
    re.compile(r"\(\s*[A-Z][\w'\-]+(?:\s+et\s+al\.?|\s+(?:and|&)\s+[A-Z][\w'\-]+)?,\s*(?:19|20)\d{2}[a-z]?\s*\)"),
    re.compile(r"\b[A-Z][a-z][\w'\-]+(?:\s+(?:and|&)\s+[A-Z][\w'\-]+)?\s+\((?:19|20)\d{2}[a-z]?\)"),
)
TRIM_POS_RE = re.compile(r"\b(trimm(?:ed|ing)|adapter[- ]trimm\w*|quality[- ]trimm\w*)\b", re.I)
TRIM_NEG_RE = re.compile(r"\b(untrimmed|not\s+(?:adapter[- ]|quality[- ])?trimmed|without\s+(?:adapter[- ]|quality[- ])?trimming|no\s+(?:adapter[- ]|quality[- ])?trimming)\b", re.I)
SEED_RE = re.compile(r"\bseed\s*(?:=|of|:)?\s*(\d+)", re.I)
PADJ_RES = (
    (re.compile(r"\bBenjamini[- ]Hochberg\b|\bBH\b"), "BH"),
    (re.compile(r"\bBonferroni\b"), "Bonferroni"),
    (re.compile(r"\bBenjamini[- ]Yekutieli\b|\bBY\b"), "BY"),
)


@dataclass
class Finding:
    gate: str
    verdict: str  # FAIL | SKIPPED | PASS
    scope: str  # draft | sentence
    reason: str
    sentence_id: str = ""
    block: str = ""
    text: str = ""


@dataclass
class VerificationResult:
    findings: list[Finding] = field(default_factory=list)
    gate_status: dict[str, str] = field(default_factory=dict)
    n_sentences: int = 0
    stale_records: list[str] = field(default_factory=list)

    @property
    def draft_rejected(self) -> bool:
        return any(f.verdict == "FAIL" and f.scope == "draft" for f in self.findings)

    @property
    def rejected_sentences(self) -> list[str]:
        return sorted({f.sentence_id for f in self.findings if f.verdict == "FAIL" and f.sentence_id})

    @property
    def passed(self) -> bool:
        return all(v == "PASS" for v in self.gate_status.values())

    @property
    def overall(self) -> str:
        if any(v == "FAIL" for v in self.gate_status.values()):
            return "FAIL"
        if any(v == "SKIPPED" for v in self.gate_status.values()):
            return "INCOMPLETE"
        return "PASS"

    def header_line(self, n_fixed: int = 0) -> str:
        return f"V1–V12: {self.overall} ({self.n_sentences} sentences checked, {n_fixed} fixed)"

    def to_tsv(self) -> str:
        lines = ["gate\tverdict\tscope\tsentence_id\tblock\treason\tsentence"]
        for g in GATES:
            lines.append(f"{g}\t{self.gate_status.get(g, 'PASS')}\tsummary\t\t\t\t")
        for f in self.findings:
            txt = f.text.replace("\t", " ").replace("\n", " ")
            lines.append(f"{f.gate}\t{f.verdict}\t{f.scope}\t{f.sentence_id}\t{f.block}\t{f.reason}\t{txt}")
        return "\n".join(lines) + "\n"


class ReportVerifier:
    """R3: run V1-V12 over a draft against the evidence pack, literature pack and configs."""

    def __init__(
        self,
        evidence: EvidencePack,
        literature: LiteraturePack,
        *,
        run_cfg: Optional[RunConfig] = None,
        analysis_cfg: Optional[AnalysisConfig] = None,
        evidence_pack_path: Optional[str | Path] = None,
        literature_pack_path: Optional[str | Path] = None,
        recheck: Optional[Any] = None,  # callable(record) -> (state, note); None = offline (V7 SKIPPED)
    ) -> None:
        self.ev = evidence
        self.lit = literature
        self.run_cfg = run_cfg
        self.analysis_cfg = analysis_cfg
        self.ev_path = evidence_pack_path
        self.lit_path = literature_pack_path
        self.recheck = recheck

    # -- helpers ---------------------------------------------------------
    def _fact_numbers(self, ids: Iterable[str]) -> set[str]:
        out: set[str] = set()
        for fid in ids:
            f = self.ev.fact(fid)
            if f is not None:
                out |= _value_numbers(f.value)
        return out

    def _snippet_texts(self, ids: Iterable[str]) -> list[str]:
        out = []
        for lid in ids:
            r = self.lit.get(lid)
            if r is not None:
                out.extend(s.text for s in r.evidence_snippets)
        return out

    # -- main --------------------------------------------------------------
    def verify(self, draft_text: str) -> VerificationResult:
        d = parse_draft(draft_text)
        res = VerificationResult(n_sentences=len(d.sentences))
        add = res.findings.append

        def fail(gate: str, reason: str, s: Optional[Sentence] = None, scope: Optional[str] = None) -> None:
            add(Finding(gate, "FAIL", scope or ("draft" if gate in DRAFT_LEVEL else "sentence"), reason,
                        s.sid if s else "", s.block.value if s else "", s.text if s else ""))

        accepted = set(self.ev.literature_pack.accepted_ids)
        cited_lits: set[str] = set()

        for s in d.sentences:
            blk = s.block
            nums = numbers_in(s.text)
            # V1 fact IDs exist
            for fid in s.fact_ids:
                if self.ev.fact(fid) is None:
                    fail("V1", f"fact {fid} not in evidence pack", s)
            # V4 LIT IDs exist, verified and accepted
            for lid in s.lit_ids:
                cited_lits.add(lid)
                r = self.lit.get(lid)
                if r is None:
                    fail("V4", f"{lid} not in literature pack", s)
                elif r.status != "verified":
                    fail("V4", f"{lid} status is {r.status}", s)
                elif lid not in accepted:
                    fail("V4", f"{lid} not in evidence pack accepted_ids", s)
                if r is not None and r.is_retracted:
                    fail("V8", f"{lid} is retracted", s)
            # V2 RUN FACT numbers match cited facts
            if blk is StatementBlock.run_fact and nums:
                if not s.fact_ids:
                    fail("V2", f"numbers {nums} without a fact ID" + ("" if s.labelled else " (unlabelled prose is checked as RUN FACT)"), s)
                else:
                    allowed = self._fact_numbers(s.fact_ids)
                    bad = [x for x in nums if not _num_in(x, allowed)]
                    if bad:
                        fail("V2", f"numbers {bad} not in cited facts {s.fact_ids}", s)
            # V3 no new numbers in HYPOTHESIS
            if blk is StatementBlock.hypothesis and nums:
                allowed = self._fact_numbers(s.fact_ids)
                snips = self._snippet_texts(s.lit_ids)
                bad = [x for x in nums if not _num_in(x, allowed) and not any(x in t for t in snips)]
                if bad:
                    fail("V3", f"new numbers in hypothesis: {bad}", s)
            # V5 typed bibliographic data
            stripped = _TAG_STRIP_RE.sub(" ", s.text)
            if DOI_RE.search(stripped) or PMID_RE.search(stripped):
                fail("V5", "typed DOI/PMID/PMCID outside rendered citation", s)
            elif any(rx.search(stripped) for rx in AUTHOR_YEAR_RES):
                fail("V5", "typed 'Author et al., Year' citation", s)
            # V6 LITERATURE numbers verbatim in snippets
            if blk is StatementBlock.literature and nums:
                snips = self._snippet_texts(s.lit_ids)
                if not s.lit_ids:
                    fail("V6", f"numbers {nums} without a LIT citation", s)
                else:
                    bad = [x for x in nums if not any(x in t for t in snips)]
                    if bad:
                        fail("V6", f"numbers {bad} not verbatim in cited snippets", s)
            # V9 agreement claims need a concordance/correlation output
            if blk is not StatementBlock.hypothesis and blk is not StatementBlock.literature and AGREEMENT_RE.search(s.text):
                backed = any(
                    (f := self.ev.fact(fid)) is not None and f.output_id and f.type in ("concordance", "correlation")
                    for fid in s.fact_ids
                )
                if not backed:
                    fail("V9", "agreement claim without a concordance/correlation output fact; move to HYPOTHESIS", s)
            # V10 methods <-> config
            if blk is not StatementBlock.hypothesis:
                for reason in self._config_conflicts(s.text):
                    fail("V10", reason, s)

        # V7 / V8 re-check cited records at report time
        if cited_lits:
            if self.recheck is None:
                add(Finding("V7", "SKIPPED", "draft", "offline: cited records not re-checked against live sources"))
            else:
                for lid in sorted(cited_lits):
                    r = self.lit.get(lid)
                    if r is None:
                        continue
                    state, note = self.recheck(r)
                    if state == "same":
                        continue
                    if state == "retracted":
                        res.stale_records.append(lid)
                        for s in d.sentences:
                            if lid in s.lit_ids:
                                fail("V8", f"{lid} retracted at report time: {note}", s)
                    elif state == "unreachable":
                        add(Finding("V7", "SKIPPED", "draft", f"{lid}: could not re-check ({note})"))
                    else:
                        res.stale_records.append(lid)
                        fail("V7", f"{lid} stale: {note}")

        # V11 tag hygiene (whole draft, including header)
        for m in _ANY_BRACKET_RE.finditer(d.raw):
            tok = m.group(0)
            if tok in ("[ ]", "[x]", "[X]") or tok == TAG_SUGGESTED:
                continue
            if any(rx.match(tok) for rx in _ALLOWED_TAG_RES):
                continue
            line = d.raw.count("\n", 0, m.start()) + 1
            fail("V11", f"disallowed tag {tok!r} at line {line}")

        # V12 pack hashes match header
        self._check_hashes(d.header, fail)

        for g in GATES:
            fs = [f for f in res.findings if f.gate == g]
            if any(f.verdict == "FAIL" for f in fs):
                res.gate_status[g] = "FAIL"
            elif any(f.verdict == "SKIPPED" for f in fs):
                res.gate_status[g] = "SKIPPED"
            else:
                res.gate_status[g] = "PASS"
        return res

    def _config_conflicts(self, text: str) -> list[str]:
        out: list[str] = []
        if self.run_cfg is not None:
            neg = TRIM_NEG_RE.search(text)
            pos = TRIM_POS_RE.search(text) if not neg else None
            if neg or pos:
                claim = not bool(neg)
                rids = [r for r in self.run_cfg.resources if re.search(rf"\b{re.escape(r)}\b", text, re.I)]
                rids = rids or list(self.run_cfg.resources)
                checked = False
                for rid in rids:
                    pre = (self.run_cfg.resources.get(rid) or {}).get("preprocess") or {}
                    if "trim" not in pre:
                        continue
                    checked = True
                    t = pre.get("trim")
                    if not isinstance(t, bool):
                        out.append(f"trimming claimed for '{rid}' but run.yaml trim is unset ({t!r})")
                    elif t != claim:
                        out.append(f"text says {'trimmed' if claim else 'not trimmed'} but run.yaml {rid}.preprocess.trim={str(t).lower()}")
                if not checked:
                    out.append("trimming claimed but no resource records 'trim' in run.yaml")
        if self.analysis_cfg is not None:
            seeds = set()
            for blk in self.analysis_cfg.model_dump().values():
                if isinstance(blk, dict) and isinstance(blk.get("seed"), int) and not isinstance(blk.get("seed"), bool):
                    seeds.add(blk["seed"])
            for m in SEED_RE.finditer(text):
                if int(m.group(1)) not in seeds:
                    out.append(f"seed {m.group(1)} not in analysis.yaml seeds {sorted(seeds) or '(none set)'}")
            pm = self.analysis_cfg.differential.get("padj_method")
            for rx, name in PADJ_RES:
                if rx.search(text):
                    if not isinstance(pm, str) or is_placeholder(pm):
                        out.append(f"{name} correction claimed but analysis.yaml padj_method is unset")
                    elif pm.strip().lower() != name.lower():
                        out.append(f"{name} correction claimed but analysis.yaml padj_method={pm}")
        return out

    def _check_hashes(self, header: Mapping[str, str], fail) -> None:
        if self.ev_path is None or self.lit_path is None:
            fail("V12", "pack paths not supplied; cannot check header hashes")
            return
        ev_h = sha256_file(self.ev_path)
        lit_h = sha256_file(self.lit_path)
        ev_cell = header.get("Evidence pack", "")
        lit_cell = header.get("Literature pack", "")
        if not ev_cell:
            fail("V12", "header has no 'Evidence pack' row")
        elif f"sha256:{ev_h}" not in ev_cell:
            fail("V12", "evidence pack sha256 in header does not match file")
        if not lit_cell:
            fail("V12", "header has no 'Literature pack' row")
        elif f"sha256:{lit_h}" not in lit_cell:
            fail("V12", "literature pack sha256 in header does not match file")
        ref = self.ev.literature_pack.sha256.removeprefix("sha256:")
        if ref != lit_h:
            fail("V12", "evidence pack references a different literature pack hash")


def write_verification(path: str | Path, result: VerificationResult) -> Path:
    return atomic_write_text(path, result.to_tsv())
