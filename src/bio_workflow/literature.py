"""Topic-driven literature client and record verification (spec v2.1 §4.2-4.4, F7).

Sources: PubMed (E-utilities), PubMed Central (ID Converter), Europe PMC,
Crossref and OpenAlex.

Hard rules
----------
* No record is ever created from model memory or from a guess. A record exists
  only if a live source returned it, and every field keeps the value a source
  returned. A field that does not pass §4.4 verification is replaced by
  ``[UNVERIFIED / REQUIRES LIVE LOOKUP: <query>]``.
* If the network is unreachable, the pack has no records for that query, the
  query is listed in ``unresolved_queries`` with its marker, and the pack's
  ``network_status`` is ``unreachable`` (header: ``Literature: NOT VERIFIED``).
* All HTTP goes through a ``Transport`` so tests run offline with a fake.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence

from . import __version__, unverified_tag
from .contracts import (
    BIB_FIELDS,
    PERSISTENT_IDS,
    EvidenceSnippet,
    LiteraturePack,
    LiteraturePlan,
    LiteratureRecord,
    is_placeholder,
)
from .hashing import atomic_write_json, atomic_write_text, sha256_file, sha256_json

# Base URLs are attributes so a mirror or a changed endpoint can be set without code edits.
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
IDCONV = "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/"
EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/works"

USER_AGENT = f"bio-workflow-engine/{__version__} (literature verification)"


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class NetworkError(RuntimeError):
    """Source unreachable (DNS, proxy refusal, timeout, 5xx)."""


class NotFound(RuntimeError):
    """Source reachable but the identifier does not resolve (404)."""


class Transport(Protocol):
    def get(self, url: str, params: Optional[Mapping[str, Any]] = None) -> bytes: ...


class UrllibTransport:
    """Standard-library HTTP transport (honours HTTPS_PROXY / system CA settings)."""

    def __init__(self, timeout: float = 20.0, min_interval: float = 0.34, retries: int = 2) -> None:
        self.timeout = timeout
        self.min_interval = min_interval  # NCBI asks for <= 3 requests/s without an API key
        self.retries = retries
        self._last = 0.0

    def get(self, url: str, params: Optional[Mapping[str, Any]] = None) -> bytes:
        if params:
            url = f"{url}?{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/xml"})
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - https only
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise NotFound(url) from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    last_exc = exc
                    continue
                raise NetworkError(f"HTTP {exc.code} for {url}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
        raise NetworkError(f"unreachable: {url} ({last_exc})")


class OfflineTransport:
    """Transport that always fails: used for ``--offline`` and as a safe default in tests."""

    def get(self, url: str, params: Optional[Mapping[str, Any]] = None) -> bytes:
        raise NetworkError(f"offline mode: {url}")


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def normalise_title(t: Optional[str]) -> str:
    """Normalised string comparison for titles/journals (§4.4)."""
    if not t:
        return ""
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"<[^>]+>", " ", t)  # strip inline markup (<i>, <sub>)
    t = t.lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def normalise_doi(d: Optional[str]) -> Optional[str]:
    if not d:
        return None
    d = d.strip()
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", d, flags=re.I)
    return d.lower() or None


def _year(v: Any) -> Optional[str]:
    if v is None:
        return None
    m = re.search(r"(1[89]\d{2}|20\d{2})", str(v))
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Source metadata
# ---------------------------------------------------------------------------


@dataclass
class SourceMeta:
    source: str
    title: Optional[str] = None
    authors: Optional[str] = None
    year: Optional[str] = None
    journal: Optional[str] = None
    doi: Optional[str] = None
    pmid: Optional[str] = None
    pmcid: Optional[str] = None
    url: Optional[str] = None
    abstract: Optional[str] = None
    is_retracted: bool = False
    is_retraction_notice: bool = False
    is_preprint: bool = False
    raw: Any = None


class LiteratureClient:
    def __init__(
        self,
        transport: Optional[Transport] = None,
        *,
        api_key: Optional[str] = None,
        today: Optional[Callable[[], str]] = None,
    ) -> None:
        self.t = transport or UrllibTransport()
        self.api_key = api_key if api_key is not None else os.environ.get("NCBI_API_KEY")
        self.today = today or (lambda: _dt.date.today().isoformat())
        self.raw_log: list[dict[str, Any]] = []  # D3/L1: raw responses with query + timestamp

    # -- low level --------------------------------------------------------
    def _get_json(self, url: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        body = self.t.get(url, params)
        self.raw_log.append({"url": url, "params": dict(params or {}), "retrieved_at": _dt.datetime.now(_dt.timezone.utc).isoformat(), "body": body.decode("utf-8", "replace")})
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise NetworkError(f"non-JSON response from {url}") from exc

    def _get_text(self, url: str, params: Optional[Mapping[str, Any]] = None) -> str:
        body = self.t.get(url, params)
        text = body.decode("utf-8", "replace")
        self.raw_log.append({"url": url, "params": dict(params or {}), "retrieved_at": _dt.datetime.now(_dt.timezone.utc).isoformat(), "body": text})
        return text

    def _ncbi(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.api_key:
            params["api_key"] = self.api_key
        return params

    # -- PubMed -----------------------------------------------------------
    def pubmed_search(self, term: str, retmax: int, mindate: Optional[str] = None, maxdate: Optional[str] = None) -> list[str]:
        p = self._ncbi({"db": "pubmed", "term": term, "retmode": "json", "retmax": retmax})
        if mindate and maxdate:
            p.update({"datetype": "pdat", "mindate": mindate, "maxdate": maxdate})
        data = self._get_json(f"{EUTILS}/esearch.fcgi", p)
        return list(data.get("esearchresult", {}).get("idlist", []))

    def pubmed_summary(self, pmids: Sequence[str]) -> dict[str, SourceMeta]:
        if not pmids:
            return {}
        data = self._get_json(f"{EUTILS}/esummary.fcgi", self._ncbi({"db": "pubmed", "id": ",".join(pmids), "retmode": "json"}))
        res = data.get("result", {})
        out: dict[str, SourceMeta] = {}
        for uid in res.get("uids", []):
            r = res.get(uid, {})
            ids = {a.get("idtype"): a.get("value") for a in r.get("articleids", [])}
            pubtypes = [p.lower() for p in r.get("pubtype", [])]
            authors = [a.get("name") for a in r.get("authors", []) if a.get("name")]
            pmcid = ids.get("pmc") or None
            if pmcid and not pmcid.upper().startswith("PMC"):
                pmcid = None
            out[uid] = SourceMeta(
                source="pubmed",
                title=(r.get("title") or "").rstrip(".") or None,
                authors=", ".join(authors) or None,
                year=_year(r.get("pubdate") or r.get("epubdate")),
                journal=r.get("fulljournalname") or r.get("source"),
                doi=normalise_doi(ids.get("doi")),
                pmid=uid,
                pmcid=pmcid,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{uid}/",
                is_retracted="retracted publication" in pubtypes,
                is_retraction_notice="retraction of publication" in pubtypes,
                is_preprint="preprint" in pubtypes,
                raw=r,
            )
        return out

    def pubmed_abstracts(self, pmids: Sequence[str]) -> dict[str, str]:
        if not pmids:
            return {}
        xml = self._get_text(f"{EUTILS}/efetch.fcgi", self._ncbi({"db": "pubmed", "id": ",".join(pmids), "rettype": "abstract", "retmode": "xml"}))
        out: dict[str, str] = {}
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return out
        for art in root.iter("PubmedArticle"):
            pmid_el = art.find(".//MedlineCitation/PMID")
            if pmid_el is None or not pmid_el.text:
                continue
            parts = ["".join(el.itertext()).strip() for el in art.findall(".//Abstract/AbstractText")]
            text = " ".join(p for p in parts if p)
            if text:
                out[pmid_el.text.strip()] = text
        return out

    # -- PMC ID converter -------------------------------------------------
    def pmc_idconv(self, ids: Sequence[str]) -> list[dict[str, str]]:
        if not ids:
            return []
        data = self._get_json(IDCONV, {"ids": ",".join(ids), "format": "json"})
        return [r for r in data.get("records", []) if "errmsg" not in r]

    # -- Europe PMC -------------------------------------------------------
    def europepmc_search(self, query: str, page_size: int) -> list[SourceMeta]:
        data = self._get_json(EUROPEPMC, {"query": query, "format": "json", "resultType": "core", "pageSize": page_size})
        out = []
        for r in data.get("resultList", {}).get("result", []):
            out.append(self._epmc_meta(r))
        return out

    def europepmc_by_id(self, *, doi: Optional[str] = None, pmid: Optional[str] = None) -> Optional[SourceMeta]:
        q = f'DOI:"{doi}"' if doi else f"EXT_ID:{pmid} AND SRC:MED"
        res = self.europepmc_search(q, 1)
        return res[0] if res else None

    @staticmethod
    def _epmc_meta(r: Mapping[str, Any]) -> SourceMeta:
        pubtypes = [p.lower() for p in (r.get("pubTypeList", {}) or {}).get("pubType", [])]
        journal = ((r.get("journalInfo") or {}).get("journal") or {}).get("title")
        return SourceMeta(
            source="europepmc",
            title=(r.get("title") or "").rstrip(".") or None,
            authors=r.get("authorString"),
            year=_year(r.get("pubYear")),
            journal=journal,
            doi=normalise_doi(r.get("doi")),
            pmid=r.get("pmid"),
            pmcid=r.get("pmcid"),
            abstract=re.sub(r"<[^>]+>", "", r.get("abstractText") or "") or None,
            is_retracted="retracted publication" in pubtypes,
            is_retraction_notice="retraction of publication" in pubtypes,
            is_preprint=r.get("source") == "PPR" or "preprint" in pubtypes,
            raw=r,
        )

    # -- Crossref ---------------------------------------------------------
    def crossref_work(self, doi: str) -> Optional[SourceMeta]:
        try:
            data = self._get_json(f"{CROSSREF}/{urllib.parse.quote(doi, safe='/')}")
        except NotFound:
            return None
        m = data.get("message", {})
        title = (m.get("title") or [None])[0]
        authors = []
        for a in m.get("author", []):
            name = " ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name")
            if name:
                authors.append(name)
        year = None
        for key in ("published-print", "published-online", "issued", "published"):
            dp = (m.get(key) or {}).get("date-parts") or []
            if dp and dp[0] and dp[0][0]:
                year = str(dp[0][0])
                break
        updates = [u.get("type", "").lower() for u in m.get("update-to", [])]
        updated_by = [u.get("type", "").lower() for u in m.get("updated-by", [])]
        rel = m.get("relation", {}) or {}
        return SourceMeta(
            source="crossref",
            title=title,
            authors=", ".join(authors) or None,
            year=year,
            journal=(m.get("container-title") or [None])[0],
            doi=normalise_doi(m.get("DOI")),
            url=m.get("URL"),
            is_retracted="retraction" in updated_by or bool(rel.get("is-retracted-by")),
            is_retraction_notice="retraction" in updates,
            is_preprint=m.get("type") == "posted-content" or m.get("subtype") == "preprint",
            raw=m,
        )

    # -- OpenAlex ---------------------------------------------------------
    def openalex_work(self, doi: str) -> Optional[SourceMeta]:
        try:
            m = self._get_json(f"{OPENALEX}/doi:{doi}")
        except NotFound:
            return None
        ids = m.get("ids", {}) or {}
        pmid = ids.get("pmid")
        if pmid:
            pmid = pmid.rstrip("/").rsplit("/", 1)[-1]
        pmcid = ids.get("pmcid")
        if pmcid:
            pmcid = pmcid.rstrip("/").rsplit("/", 1)[-1]
        src = ((m.get("primary_location") or {}).get("source") or {}).get("display_name")
        return SourceMeta(
            source="openalex",
            title=m.get("title") or m.get("display_name"),
            year=_year(m.get("publication_year")),
            journal=src,
            doi=normalise_doi(m.get("doi")),
            pmid=pmid,
            pmcid=pmcid,
            is_retracted=bool(m.get("is_retracted")),
            is_preprint=m.get("type") == "preprint",
            raw={"cited_by_count": m.get("cited_by_count"), "concepts": [c.get("display_name") for c in m.get("concepts", [])[:10]]},
        )


# ---------------------------------------------------------------------------
# §4.4 verification
# ---------------------------------------------------------------------------


@dataclass
class VerificationRow:
    lit_id: str
    field: str
    status: str
    sources: str
    note: str = ""


def _agree(values: Iterable[Optional[str]], norm: Callable[[Optional[str]], str] = normalise_title) -> Optional[str]:
    """Return a normalised value that at least two sources agree on, else None."""
    seen: dict[str, int] = {}
    for v in values:
        n = norm(v)
        if n:
            seen[n] = seen.get(n, 0) + 1
    best = [k for k, c in seen.items() if c >= 2]
    return best[0] if best else None


def verify_record(
    lit_id: str,
    metas: Sequence[SourceMeta],
    *,
    query_ids: Sequence[str],
    lookup_query: str,
    retrieved_on: str,
    resources: Sequence[str] = (),
    exclude_retracted: bool = True,
    idconv: Sequence[Mapping[str, str]] = (),
) -> tuple[LiteratureRecord, list[VerificationRow]]:
    """Combine source records into one LiteratureRecord following §4.4.

    ``metas`` are what live sources returned; nothing else is used.
    """
    by = {m.source: m for m in metas}
    primary = by.get("pubmed") or by.get("crossref") or by.get("europepmc") or by.get("openalex")
    if primary is None:
        raise ValueError("verify_record needs at least one source record")
    rows: list[VerificationRow] = []
    fs: dict[str, str] = {}
    values: dict[str, Optional[str]] = {}

    def mark(field_name: str, ok: bool, value: Optional[str], srcs: Sequence[str], note: str = "") -> None:
        fs[field_name] = "verified" if ok else "unverified"
        values[field_name] = value if ok else (unverified_tag(f"{field_name} for {lookup_query}") if value or field_name in ("title",) else None)
        rows.append(VerificationRow(lit_id, field_name, fs[field_name], ";".join(srcs), note))

    # Title: agree across >= 2 sources.
    title_n = _agree(m.title for m in metas)
    title_srcs = [m.source for m in metas if title_n and normalise_title(m.title) == title_n]
    mark("title", bool(title_n), primary.title, title_srcs, "" if title_n else "fewer than two sources agree")
    title_ref = normalise_title(primary.title)

    # DOI: resolves via Crossref and title matches.
    doi = next((m.doi for m in metas if m.doi), None)
    cr = by.get("crossref")
    doi_ok = bool(doi and cr and cr.doi == doi and normalise_title(cr.title) == title_ref and title_ref)
    if doi:
        mark("doi", doi_ok, doi, ["crossref"] if cr else [], "" if doi_ok else "Crossref did not resolve or title differs")

    # PMID: returned by E-utilities and title matches.
    pm = by.get("pubmed")
    pmid = (pm.pmid if pm else None) or next((m.pmid for m in metas if m.pmid), None)
    pmid_ok = bool(pm and pm.pmid and normalise_title(pm.title) == title_ref and title_ref)
    if pmid:
        mark("pmid", pmid_ok, pmid, ["pubmed"] if pm else [], "" if pmid_ok else "E-utilities did not return it with the same title")

    # PMCID: returned by E-utilities / ID Converter for this PMID or DOI, title matched via PubMed.
    pmcid = next((m.pmcid for m in metas if m.pmcid), None)
    if pmcid:
        conv_ok = any(
            r.get("pmcid") == pmcid and (r.get("pmid") == pmid or normalise_doi(r.get("doi")) == doi) for r in idconv
        )
        eutils_ok = bool(pm and pm.pmcid == pmcid)
        ok = pmid_ok and (conv_ok or eutils_ok)
        mark("pmcid", ok, pmcid, [s for s, f in (("idconv", conv_ok), ("pubmed", eutils_ok)) if f], "" if ok else "not confirmed by ID Converter")

    # Journal and year: agree across >= 2 sources.
    j_n = _agree(m.journal for m in metas)
    j_val = next((m.journal for m in metas if j_n and normalise_title(m.journal) == j_n), primary.journal)
    if any(m.journal for m in metas):
        mark("journal", bool(j_n), j_val, [m.source for m in metas if j_n and normalise_title(m.journal) == j_n])
    y_n = _agree((m.year for m in metas), norm=lambda v: v or "")
    if any(m.year for m in metas):
        mark("year", bool(y_n), y_n or primary.year, [m.source for m in metas if y_n and m.year == y_n])

    # Authors: verbatim from a source record (PubMed preferred, then Crossref, Europe PMC).
    a_src = next((m for m in (by.get("pubmed"), by.get("crossref"), by.get("europepmc")) if m and m.authors), None)
    if a_src:
        mark("authors", True, a_src.authors, [a_src.source], "verbatim from source")
    else:
        fs["authors"] = "unverified"
        values["authors"] = unverified_tag(f"authors for {lookup_query}")
        rows.append(VerificationRow(lit_id, "authors", "unverified", "", "no source returned authors"))

    url = next((m.url for m in metas if m.url), None)
    if url:
        values["url"] = url
        fs["url"] = "verified"

    retracted = any(m.is_retracted for m in metas)
    notice = any(m.is_retraction_notice for m in metas)
    preprint = any(m.is_preprint for m in metas)
    rows.append(VerificationRow(lit_id, "status", "retracted" if retracted else ("retraction_notice" if notice else "ok"), ";".join(m.source for m in metas)))

    has_id = any(fs.get(k) == "verified" for k in PERSISTENT_IDS)
    if retracted:
        status, reason = ("excluded", "retracted (publication type / Crossref update / OpenAlex)") if exclude_retracted else ("unverified", "retracted")
    elif notice:
        status, reason = "excluded", "record is a retraction notice"
    elif fs.get("title") == "verified" and has_id:
        status, reason = "verified", ""
    else:
        missing = []
        if fs.get("title") != "verified":
            missing.append("title")
        if not has_id:
            missing.append("persistent ID")
        status, reason = "unverified", f"not verified: {', '.join(missing)}"

    snippets: list[EvidenceSnippet] = []
    for m in (by.get("pubmed"), by.get("europepmc")):
        if m and m.abstract:
            snippets.append(EvidenceSnippet(text=m.abstract, source=f"{m.source}_abstract", retrieved_on=retrieved_on))
            break

    rec = LiteratureRecord(
        id=lit_id,
        query_ids=list(query_ids),
        title=values.get("title"),
        authors=values.get("authors"),
        year=values.get("year"),
        journal=values.get("journal"),
        doi=values.get("doi"),
        pmid=values.get("pmid"),
        pmcid=values.get("pmcid"),
        url=values.get("url"),
        field_status=fs,
        status=status,
        status_reason=reason,
        is_retracted=retracted,
        is_preprint=preprint,
        resources=list(resources),
        evidence_snippets=snippets,
        sources_seen=sorted(by),
    )
    return rec, rows


# ---------------------------------------------------------------------------
# L1-L2 plan execution
# ---------------------------------------------------------------------------


@dataclass
class LitRunResult:
    pack: LiteraturePack
    verification: list[VerificationRow] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


def _int_or_none(v: Any) -> Optional[int]:
    if v is None or is_placeholder(v) or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _date_range(v: Any) -> tuple[Optional[str], Optional[str]]:
    if not isinstance(v, str) or is_placeholder(v):
        return None, None
    m = re.match(r"^\s*(\d{4}(?:[/-]\d{2}(?:[/-]\d{2})?)?)\s*(?:-|:|to|\.\.)\s*(\d{4}(?:[/-]\d{2}(?:[/-]\d{2})?)?)\s*$", v)
    if not m:
        return None, None
    return m.group(1).replace("-", "/"), m.group(2).replace("-", "/")


def run_plan(
    plan: LiteraturePlan,
    client: LiteratureClient,
    *,
    plan_sha256: str,
    resource_ids: Iterable[str] = (),
    lit_id: Optional[str] = None,
) -> LitRunResult:
    """Execute L1 (retrieve) and L2 (verify) for every resolved query in the plan.

    Queries holding a placeholder, or with ``max_per_query`` unset, are not sent.
    """
    today = client.today()
    resources = set(resource_ids)
    maxn = _int_or_none(plan.max_per_query)
    exclude_retracted = bool((plan.filters or {}).get("exclude_retracted", True))
    mindate, maxdate = _date_range((plan.filters or {}).get("date_range"))
    pack_id = lit_id or (plan.lit_id if not is_placeholder(plan.lit_id) else f"lit_{today}_v1")

    unresolved: list[str] = []
    skipped: dict[str, str] = {}
    network_failures = 0
    attempted = 0
    candidates: dict[str, dict[str, Any]] = {}  # key -> {"metas": [...], "query_ids": [...], "lookup": str}

    def key_for(m: SourceMeta) -> str:
        return f"doi:{m.doi}" if m.doi else (f"pmid:{m.pmid}" if m.pmid else f"title:{normalise_title(m.title)}")

    for q in plan.queries:
        if is_placeholder(q.term):
            skipped[q.id] = "term holds a [CUSTOMIZE]/[MISSING] placeholder; not sent"
            unresolved.append(f"{q.id}: [MISSING: approved query term for {q.id}]")
            continue
        if maxn is None:
            skipped[q.id] = "max_per_query is unset [CUSTOMIZE]"
            unresolved.append(f"{q.id}: {unverified_tag(q.term)}")
            continue
        attempted += 1
        try:
            if q.source in ("pubmed", "pmc"):
                ids = client.pubmed_search(q.term, maxn, mindate, maxdate)
                summ = client.pubmed_summary(ids)
                for pmid in ids:
                    m = summ.get(pmid)
                    if m is None:
                        continue
                    k = key_for(m)
                    c = candidates.setdefault(k, {"metas": {}, "query_ids": [], "lookup": f"PMID {pmid}"})
                    c["metas"]["pubmed"] = m
                    if q.id not in c["query_ids"]:
                        c["query_ids"].append(q.id)
            elif q.source == "europepmc":
                for m in client.europepmc_search(q.term, maxn):
                    k = key_for(m)
                    c = candidates.setdefault(k, {"metas": {}, "query_ids": [], "lookup": f"Europe PMC {m.doi or m.pmid or m.title}"})
                    c["metas"]["europepmc"] = m
                    if q.id not in c["query_ids"]:
                        c["query_ids"].append(q.id)
            elif q.source == "crossref":
                data = client._get_json(CROSSREF, {"query.bibliographic": q.term, "rows": maxn})
                for item in data.get("message", {}).get("items", []):
                    d = normalise_doi(item.get("DOI"))
                    if d:
                        c = candidates.setdefault(f"doi:{d}", {"metas": {}, "query_ids": [], "lookup": f"DOI {d}"})
                        if q.id not in c["query_ids"]:
                            c["query_ids"].append(q.id)
                        c.setdefault("dois", set()).add(d)
            elif q.source == "openalex":
                data = client._get_json(OPENALEX, {"search": q.term, "per-page": maxn})
                for item in data.get("results", []):
                    d = normalise_doi(item.get("doi"))
                    if d:
                        c = candidates.setdefault(f"doi:{d}", {"metas": {}, "query_ids": [], "lookup": f"DOI {d}"})
                        if q.id not in c["query_ids"]:
                            c["query_ids"].append(q.id)
            else:
                skipped[q.id] = f"unknown source '{q.source}'"
                unresolved.append(f"{q.id}: {unverified_tag(q.term)}")
                attempted -= 1
        except NetworkError as exc:
            network_failures += 1
            skipped[q.id] = f"network: {exc}"
            unresolved.append(f"{q.id}: {unverified_tag(q.term)}")

    # Cross-check each candidate against the other sources.
    records: list[LiteratureRecord] = []
    vrows: list[VerificationRow] = []
    n = 0
    for k, c in candidates.items():
        metas: dict[str, SourceMeta] = c["metas"]
        try:
            base = next(iter(metas.values()), None)
            doi = (base.doi if base else None) or (k[4:] if k.startswith("doi:") else None)
            pmid = base.pmid if base else None
            if doi and "crossref" not in metas:
                cr = client.crossref_work(doi)
                if cr:
                    metas["crossref"] = cr
            if not pmid and "crossref" in metas and not metas.get("pubmed"):
                # Find the PubMed record for a DOI-only candidate.
                ids = client.pubmed_search(f"{doi}[doi]", 1) if doi else []
                if ids:
                    pmid = ids[0]
            if pmid and "pubmed" not in metas:
                pm = client.pubmed_summary([pmid]).get(pmid)
                if pm:
                    metas["pubmed"] = pm
            if "pubmed" in metas and not metas["pubmed"].abstract:
                ab = client.pubmed_abstracts([metas["pubmed"].pmid or ""]).get(metas["pubmed"].pmid or "")
                if ab:
                    metas["pubmed"].abstract = ab
            if doi and "openalex" not in metas:
                oa = client.openalex_work(doi)
                if oa:
                    metas["openalex"] = oa
            pmcid = next((m.pmcid for m in metas.values() if m.pmcid), None)
            conv = client.pmc_idconv([pmcid]) if pmcid else []
        except NetworkError as exc:
            network_failures += 1
            conv = []
            skipped[c["lookup"]] = f"network during cross-check: {exc}"
        if not metas:
            continue  # DOI-only hit whose cross-check failed: nothing returned, nothing recorded
        n += 1
        lid = f"LIT-{n:03d}"
        res = sorted({qid.split("-", 1)[1] for qid in c["query_ids"] if "-" in qid} & resources)
        rec, rows = verify_record(
            lid, list(metas.values()), query_ids=c["query_ids"], lookup_query=c["lookup"], retrieved_on=today,
            resources=res, exclude_retracted=exclude_retracted, idconv=conv,
        )
        records.append(rec)
        vrows.extend(rows)

    if attempted == 0:
        status = "unreachable" if network_failures else "partial"
    elif network_failures == 0:
        status = "ok"
    elif network_failures >= attempted and not records:
        status = "unreachable"
    else:
        status = "partial"
    pack = LiteraturePack(
        lit_id=pack_id,
        retrieved_on=today,
        plan_sha256=plan_sha256,
        records=records,
        network_status=status,
        unresolved_queries=unresolved,
    )
    return LitRunResult(pack=pack, verification=vrows, skipped=skipped)


def write_literature(out_dir: str | Path, result: LitRunResult, client: Optional[LiteratureClient] = None) -> dict[str, Path]:
    """Write ``literature/<lit_id>/{raw/, literature_pack.json, references.bib, verification.tsv}``."""
    out = Path(out_dir)
    paths: dict[str, Path] = {}
    if client is not None:
        for i, r in enumerate(client.raw_log, start=1):
            atomic_write_json(out / "raw" / f"{i:04d}.json", r)
    paths["pack"] = atomic_write_json(out / "literature_pack.json", result.pack.model_dump(mode="json"))
    paths["bib"] = atomic_write_text(out / "references.bib", render_bibtex(result.pack))
    lines = ["lit_id\tfield\tstatus\tsources\tnote"]
    for v in result.verification:
        lines.append(f"{v.lit_id}\t{v.field}\t{v.status}\t{v.sources}\t{v.note}")
    for qid, why in result.skipped.items():
        lines.append(f"{qid}\tquery\tnot_run\t\t{why}")
    paths["verification"] = atomic_write_text(out / "verification.tsv", "\n".join(lines) + "\n")
    return paths


def pack_sha256(path: str | Path) -> str:
    return sha256_file(path)


# ---------------------------------------------------------------------------
# L4 bibliography and V7 re-check
# ---------------------------------------------------------------------------


def _bib_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def render_bibtex(pack: LiteraturePack) -> str:
    """L4: render ``references.bib`` from verified fields of verified records only."""
    out = []
    for r in pack.records:
        if r.status != "verified":
            continue
        fs = r.field_status
        fields = []
        for name, bibname in (("title", "title"), ("authors", "author"), ("journal", "journal"), ("year", "year"), ("doi", "doi"), ("pmid", "pmid"), ("pmcid", "pmcid"), ("url", "url")):
            v = getattr(r, name)
            if v and fs.get(name) == "verified":
                if name == "authors":
                    v = " and ".join(a.strip() for a in v.split(","))
                fields.append(f"  {bibname} = {{{_bib_escape(v)}}}")
        out.append(f"@article{{{r.id},\n" + ",\n".join(fields) + "\n}\n")
    return "\n".join(out)


def recheck_record(rec: LiteratureRecord, client: LiteratureClient) -> tuple[str, str]:
    """V7: re-resolve a record's IDs and compare titles.

    Returns (state, note) with state in {"same", "changed", "retracted", "unresolvable", "unreachable"}.
    """
    title = normalise_title(rec.title)
    try:
        if rec.doi and rec.field_status.get("doi") == "verified":
            cr = client.crossref_work(rec.doi)
            if cr is None:
                return "unresolvable", f"DOI {rec.doi} no longer resolves"
            if cr.is_retracted:
                return "retracted", "Crossref reports a retraction"
            if normalise_title(cr.title) != title:
                return "changed", "Crossref title differs"
            return "same", "crossref"
        if rec.pmid and rec.field_status.get("pmid") == "verified":
            pm = client.pubmed_summary([rec.pmid]).get(rec.pmid)
            if pm is None:
                return "unresolvable", f"PMID {rec.pmid} no longer resolves"
            if pm.is_retracted:
                return "retracted", "PubMed publication type: Retracted Publication"
            if normalise_title(pm.title) != title:
                return "changed", "PubMed title differs"
            return "same", "pubmed"
    except NetworkError as exc:
        return "unreachable", str(exc)
    return "unresolvable", "no verified persistent ID to re-check"


def plan_file_sha256(path: str | Path) -> str:
    return sha256_file(path)


__all__ = [
    "LiteratureClient",
    "UrllibTransport",
    "OfflineTransport",
    "NetworkError",
    "NotFound",
    "SourceMeta",
    "verify_record",
    "run_plan",
    "write_literature",
    "render_bibtex",
    "recheck_record",
    "normalise_title",
    "normalise_doi",
    "sha256_json",
]
