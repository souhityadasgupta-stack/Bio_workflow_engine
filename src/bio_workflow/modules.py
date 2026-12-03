"""Generic R-module runner (R.1-R.8) with pluggable tool/step adapters (spec v2.1 §2.4).

Every enabled resource runs the same eight stages; only the adapters change.
Adapters are chosen per stage in ``config/run.yaml``::

    resources:
      atac:
        preprocess: {tool: fastp, adapter: command, command: [fastp, -i, "{sample}.fq.gz", ...], metrics: ...}
        quantify:   {tool: processed_matrix, adapter: processed_matrix, matrix: raw/GEO/GSE.../matrix.tsv}

Rules enforced here:
* A disabled resource produces no files.
* A stage whose ``tool`` is still ``[CUSTOMIZE]`` refuses to run (no default tool).
* Commands run as argv lists (no shell), so they behave the same on Windows and Linux.
* Stage outputs are written to ``*.tmp`` and renamed on success.
* R.8 freezes ``modalities/<resource>/<run_id>/``; a frozen folder is never overwritten.

Register a custom adapter with ``@register_adapter("R.6", "my_tool")``.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .contracts import (
    RUN_ID_RE,
    AccessionRow,
    FeatureRow,
    QCRow,
    QCThresholds,
    RunConfig,
    SampleRow,
    TopicConfig,
    is_placeholder,
    load_config,
    read_tsv,
    validate_tsv,
    write_tsv,
)
from .gates import (
    GateResult,
    Status,
    gate_anchor_mapping,
    gate_feature_count,
    gate_integrity,
    gate_pre_analytics,
    gate_qc,
    gate_reconcile,
)
from .hashing import (
    FreezeError,
    atomic_write_json,
    atomic_write_text,
    freeze_dir,
    make_read_only,
    sha256_file,
)
from .integration import ids_to_bed

STAGES: tuple[str, ...] = ("R.1", "R.2", "R.3", "R.4", "R.5", "R.6", "R.7", "R.8")
STAGE_KEYS: dict[str, str] = {
    "R.1": "retrieve",
    "R.2": "integrity",
    "R.3": "reconcile",
    "R.4": "preprocess",
    "R.5": "map",
    "R.6": "quantify",
    "R.7": "anchor",
    "R.8": "freeze",
}
DEFAULT_ADAPTER: dict[str, str] = {
    "R.1": "local",
    "R.2": "builtin",
    "R.3": "builtin",
    "R.4": "command",
    "R.5": "command",
    "R.6": "command",
    "R.7": "builtin",
    "R.8": "builtin",
}


class ModuleError(RuntimeError):
    pass


@dataclass
class StageResult:
    stage: str
    status: str  # done | skipped | failed | dry_run
    message: str = ""
    gates: list[GateResult] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    excluded_samples: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("done", "skipped", "dry_run")

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "gates": [
                {"gate": g.gate, "status": g.status.value, "issues": [i.as_row() for i in g.issues], "details": g.details}
                for g in self.gates
            ],
            "outputs": self.outputs,
            "excluded_samples": self.excluded_samples,
        }


@dataclass
class StageContext:
    project: Path
    run_id: str
    resource: str
    topic: TopicConfig
    run_cfg: RunConfig
    qc: QCThresholds
    accessions: list[AccessionRow]
    samples: list[SampleRow]
    dry_run: bool = False
    excluded: set[str] = field(default_factory=set)
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run

    # -- paths (§3.4) -----------------------------------------------------
    @property
    def module_dir(self) -> Path:
        return self.project / "modalities" / self.resource / self.run_id

    @property
    def qc_dir(self) -> Path:
        return self.project / "qc" / self.run_id

    @property
    def log_dir(self) -> Path:
        return self.project / "logs" / self.run_id / self.resource

    def work_dir(self, sample: str, stage: str) -> Path:
        return self.project / "work" / self.run_id / self.resource / sample / stage

    def raw_dir(self, acc: AccessionRow) -> Path:
        return self.project / "raw" / acc.source_db / acc.file_unit_id

    @property
    def resource_cfg(self) -> dict[str, Any]:
        return dict(self.run_cfg.resources.get(self.resource) or {})

    def stage_cfg(self, stage: str) -> dict[str, Any]:
        v = self.resource_cfg.get(STAGE_KEYS[stage]) or {}
        return dict(v) if isinstance(v, dict) else {}

    @property
    def resource_accessions(self) -> list[AccessionRow]:
        return [a for a in self.accessions if a.resource == self.resource]

    @property
    def resource_samples(self) -> list[SampleRow]:
        return [s for s in self.samples if s.resource == self.resource and s.sample_id not in self.excluded]

    def subst(self, text: str, sample: str = "", out: Path | str = "") -> str:
        return text.format(
            sample=sample, out=str(out), run_id=self.run_id, resource=self.resource, project=str(self.project)
        )


Adapter = Callable[[StageContext, dict[str, Any]], StageResult]
_ADAPTERS: dict[tuple[str, str], Adapter] = {}


def register_adapter(stage: str, name: str) -> Callable[[Adapter], Adapter]:
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage}")

    def deco(fn: Adapter) -> Adapter:
        _ADAPTERS[(stage, name)] = fn
        return fn

    return deco


def get_adapter(stage: str, name: str) -> Adapter:
    try:
        return _ADAPTERS[(stage, name)]
    except KeyError as exc:
        known = sorted(n for s, n in _ADAPTERS if s == stage)
        raise ModuleError(f"no adapter '{name}' for {stage}; known: {known}") from exc


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# R.1 Retrieve
# ---------------------------------------------------------------------------


@register_adapter("R.1", "local")
def r1_local(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    """Files already delivered to raw/<source>/<accession>/ (download done by the
    user's tool of choice). Writes DOWNLOAD.json per accession if absent."""
    res = StageResult("R.1", "done")
    missing = []
    for acc in ctx.resource_accessions:
        if not acc.include:
            continue
        d = ctx.raw_dir(acc)
        files = [p for p in sorted(d.glob("*")) if p.is_file() and p.name != "DOWNLOAD.json"] if d.is_dir() else []
        if not files:
            missing.append(acc.file_unit_id)
            continue
        dl = d / "DOWNLOAD.json"
        if not dl.exists() and not ctx.dry_run:
            atomic_write_json(dl, {
                "file_unit_id": acc.file_unit_id,
                "source_db": acc.source_db,
                "study_accession": acc.study_accession,
                "files": [p.name for p in files],
                "registered_at": _now(),
                "retrieved_on": acc.retrieved_on,
                "adapter": "local",
            })
        res.outputs.append(d.relative_to(ctx.project).as_posix())
    if missing:
        res.status = "failed"
        res.message = f"no files in raw/ for: {', '.join(missing)} (F1 if non-essential, else re-fetch)"
    return res


# ---------------------------------------------------------------------------
# R.2 Integrity
# ---------------------------------------------------------------------------


@register_adapter("R.2", "builtin")
def r2_integrity(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    files = {}
    for acc in ctx.resource_accessions:
        d = ctx.raw_dir(acc)
        files[acc.file_unit_id] = [p for p in sorted(d.glob("*")) if p.is_file() and p.name != "DOWNLOAD.json"] if d.is_dir() else []
    gate, rows = gate_integrity(files, ctx.resource_accessions)
    res = StageResult("R.2", "done" if gate.passed else "failed", gates=[gate])
    out = ctx.qc_dir / f"R2_integrity_{ctx.resource}.tsv"
    if not ctx.dry_run:
        lines = ["file_unit_id\tpath\tsha256\tchecksum_expected\talgorithm\tmatch"]
        for r in rows:
            p = Path(r.path)
            rel = p.relative_to(ctx.project).as_posix() if p.is_absolute() and ctx.project in p.parents else r.path
            lines.append(f"{r.file_unit_id}\t{rel}\t{r.sha256}\t{r.checksum_expected}\t{r.algorithm}\t{r.match}")
        atomic_write_text(out, "\n".join(lines) + "\n")
        res.outputs.append(out.relative_to(ctx.project).as_posix())
        if gate.passed:
            # §3.4: raw/ read-only after verification.
            for acc in ctx.resource_accessions:
                if acc.include and ctx.raw_dir(acc).is_dir():
                    make_read_only(ctx.raw_dir(acc))
    if not gate.passed:
        res.message = "integrity gate failed (see F2/F3)"
    return res


# ---------------------------------------------------------------------------
# R.3 Metadata reconcile
# ---------------------------------------------------------------------------


@register_adapter("R.3", "builtin")
def r3_reconcile(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    baseline = ctx.topic.sample_design.baseline_level
    gates = [gate_reconcile(ctx.accessions, ctx.samples, ctx.resource, baseline if isinstance(baseline, str) else None)]
    decl = ctx.topic.resource(ctx.resource)
    if decl.class_ == "dna_cellfree":
        required = cfg.get("pre_analytics_fields") or []
        if is_placeholder(required):
            required = []
        g = gate_pre_analytics(ctx.samples, [ctx.resource], required)
        # §2.5: blank -> [MISSING], sample flagged (not a run stop).
        if g.status == Status.FAIL:
            g.status = Status.FLAG
        gates.append(g)
    ok = all(g.passed for g in gates)
    return StageResult("R.3", "done" if ok else "failed", gates=gates, message="" if ok else "metadata reconcile failed")


# ---------------------------------------------------------------------------
# Command adapter (R.4 / R.5 / R.6)
# ---------------------------------------------------------------------------


def _tool_ok(cfg: dict[str, Any], stage: str) -> Optional[str]:
    tool = cfg.get("tool")
    if tool is None or is_placeholder(tool):
        return f"{stage}: tool is unset in run.yaml [CUSTOMIZE]"
    return None


def _run_command(ctx: StageContext, stage: str, cfg: dict[str, Any]) -> StageResult:
    res = StageResult(stage, "done")
    err = _tool_ok(cfg, stage)
    if err:
        return StageResult(stage, "failed", err)
    cmd = cfg.get("command")
    if not isinstance(cmd, list) or not cmd or any(not isinstance(c, str) for c in cmd):
        return StageResult(stage, "failed", f"{stage}: 'command' must be a non-empty argv list in run.yaml")
    if any(is_placeholder(c) for c in cmd) or is_placeholder(cfg.get("params")):
        return StageResult(stage, "failed", f"{stage}: command/params still hold a [CUSTOMIZE] placeholder")
    per_sample = any("{sample}" in c for c in cmd)
    targets = [s.sample_id for s in ctx.resource_samples] if per_sample else ["_all"]
    for sample in targets:
        final = ctx.work_dir(sample, STAGE_KEYS[stage])
        tmp = final.with_name(final.name + ".tmp")
        argv = [ctx.subst(c, sample=sample, out=tmp) for c in cmd]
        if ctx.dry_run:
            res.outputs.append(" ".join(argv))
            continue
        if final.exists():
            res.outputs.append(final.relative_to(ctx.project).as_posix())
            continue  # resume: stage already completed for this sample
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        ctx.log_dir.mkdir(parents=True, exist_ok=True)
        log = ctx.log_dir / f"{STAGE_KEYS[stage]}_{sample}.log"
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(f"# {_now()} argv: {json.dumps(argv)}\n")
            fh.flush()
            try:
                proc = ctx.runner(argv, cwd=str(ctx.project), stdout=fh, stderr=subprocess.STDOUT, check=False)
            except FileNotFoundError as exc:
                return StageResult(stage, "failed", f"{stage}: executable not found: {exc}")
        if proc.returncode != 0:
            return StageResult(stage, "failed", f"{stage}: {argv[0]} exited {proc.returncode} for {sample}; see {log.relative_to(ctx.project).as_posix()}")
        os.replace(tmp, final)
        res.outputs.append(final.relative_to(ctx.project).as_posix())
    return res


@register_adapter("R.5", "skip")
def _skip(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    """Stage deliberately not run (e.g. no trimming); recorded in module_run.json."""
    return StageResult(str(cfg.get("_stage", "")), "skipped", "adapter: skip (recorded)")


def _qc_after(ctx: StageContext, cfg: dict[str, Any], res: StageResult) -> StageResult:
    """R.4 contract: metrics table vs qc_thresholds.yaml."""
    mpath = cfg.get("metrics") or "work/{run_id}/{resource}/R4_metrics.tsv"
    if is_placeholder(mpath):
        res.status, res.message = "failed", "R.4: metrics path unset [CUSTOMIZE]"
        return res
    p = ctx.project / ctx.subst(str(mpath))
    if ctx.dry_run:
        res.outputs.append(f"(QC gate reads {p.relative_to(ctx.project).as_posix()})")
        return res
    if not p.exists():
        res.status, res.message = "failed", f"R.4: metrics table not found: {p.relative_to(ctx.project).as_posix()}"
        return res
    metrics = read_tsv(p)
    gate, rows = gate_qc(metrics, ctx.qc, ctx.resource)
    out = ctx.qc_dir / f"R4_qc_{ctx.resource}.tsv"
    write_tsv(out, rows, QCRow)
    res.outputs.append(out.relative_to(ctx.project).as_posix())
    res.gates.append(gate)
    if gate.status == Status.UNCONFIGURED:
        res.status, res.message = "failed", "R.4: QC gate unconfigured (thresholds or action_on_fail still [CUSTOMIZE])"
    elif gate.status == Status.FAIL:
        failed = gate.details.get("failed_samples", [])
        if ctx.qc.action == "exclude":
            res.excluded_samples = failed
            ctx.excluded.update(failed)
            res.message = f"QC excluded {len(failed)} sample(s)"
        else:
            res.status, res.message = "failed", "R.4: QC failed with action_on_fail=stop_run"
    elif gate.status == Status.FLAG:
        res.message = "QC failures flagged (action_on_fail=flag_only)"
    return res


@register_adapter("R.4", "command")
def r4_command(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    trim = cfg.get("trim")
    if trim is not None and not isinstance(trim, bool):
        return StageResult("R.4", "failed", "R.4: 'trim' must be recorded as true or false (V10 checks reports against it)")
    res = _run_command(ctx, "R.4", cfg)
    if not res.ok:
        return res
    return _qc_after(ctx, cfg, res)


@register_adapter("R.4", "qc_only")
def r4_qc_only(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    """No pre-processing (e.g. processed-matrix route), QC gate still applied."""
    return _qc_after(ctx, cfg, StageResult("R.4", "done", "no pre-processing; QC gate applied"))


@register_adapter("R.5", "command")
def r5_command(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    return _run_command(ctx, "R.5", cfg)


@register_adapter("R.6", "command")
def r6_command(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    """The command must write feature_by_sample.tsv and feature_annotation.tsv into {out}."""
    res = _run_command(ctx, "R.6", cfg)
    if not res.ok or ctx.dry_run:
        return res
    src = ctx.work_dir("_all", "quantify")
    for name in ("feature_by_sample.tsv", "feature_annotation.tsv"):
        if not (src / name).exists():
            return StageResult("R.6", "failed", f"R.6: command did not produce {name}")
    _stage_into_module(ctx, src / "feature_by_sample.tsv", src / "feature_annotation.tsv", res)
    return res


@register_adapter("R.6", "processed_matrix")
def r6_processed_matrix(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    """Processed route: a study matrix is an *input*. Checksum it and record the source.

    ``matrix``: features x samples TSV, first column = feature ID.
    ``annotation`` (optional): feature annotation TSV. If absent and the IDs are
    ``chr:start-end``, they are converted to A1 intervals (F4) and unconvertible
    IDs are logged as unmatched.
    """
    mp = cfg.get("matrix")
    if not mp or is_placeholder(mp):
        return StageResult("R.6", "failed", "R.6: 'matrix' path unset in run.yaml [MISSING]")
    mpath = ctx.project / ctx.subst(str(mp))
    if not mpath.exists():
        return StageResult("R.6", "failed", f"R.6: matrix not found: {mp}")
    res = StageResult("R.6", "done")
    if ctx.dry_run:
        res.outputs.append(f"(stage {mp} into {ctx.module_dir.relative_to(ctx.project).as_posix()})")
        return res
    ap = cfg.get("annotation")
    ann: Optional[Path] = None
    if ap and not is_placeholder(ap):
        ann = ctx.project / ctx.subst(str(ap))
        if not ann.exists():
            return StageResult("R.6", "failed", f"R.6: annotation not found: {ap}")
    _stage_into_module(ctx, mpath, ann, res, source_note={"matrix": str(mp), "matrix_sha256": sha256_file(mpath)})
    return res


def _stage_into_module(ctx: StageContext, matrix: Path, annotation: Optional[Path], res: StageResult, source_note: Optional[dict] = None) -> None:
    md = ctx.module_dir
    if (md / "artifact_index.tsv").exists():
        raise FreezeError(f"{md} is frozen; a change needs a new run_id")
    md.mkdir(parents=True, exist_ok=True)
    tmp = md / "feature_by_sample.tsv.tmp"
    shutil.copyfile(matrix, tmp)
    os.replace(tmp, md / "feature_by_sample.tsv")
    if annotation is not None:
        tmp = md / "feature_annotation.tsv.tmp"
        shutil.copyfile(annotation, tmp)
        os.replace(tmp, md / "feature_annotation.tsv")
    else:
        rows = read_tsv(matrix)
        if not rows:
            raise ModuleError("matrix has no rows")
        idcol = next(iter(rows[0].keys()))
        ids = [r[idcol] for r in rows]
        ivs, log = ids_to_bed(ids)
        lines = ["feature_id\tchrom\tstart\tend"]
        for orig, iv in zip([o for o, _ in log.converted], ivs):
            lines.append(f"{orig}\t{iv.chrom}\t{iv.start}\t{iv.end}")
        atomic_write_text(md / "feature_annotation.tsv", "\n".join(lines) + "\n")
        atomic_write_text(md / "conversion_log.tsv", "original_id\tstatus\n" + "".join(f"{u}\tunmatched\n" for u in log.unmatched))
        res.message = f"F4: converted {len(ivs)} chr:start-end IDs, {log.n_unmatched} unmatched"
    if source_note:
        atomic_write_json(md / "SOURCE.json", source_note)
    res.outputs.append(md.relative_to(ctx.project).as_posix())
    expected = (ctx.resource_cfg.get("expected") or {}).get("feature_count")
    n = len(read_tsv(md / "feature_by_sample.tsv"))
    res.gates.append(gate_feature_count(n, expected, f"{ctx.resource} feature_count"))
    g = res.gates[-1]
    if g.status == Status.FAIL:
        res.status, res.message = "failed", f"R.6: feature count {n} != expected"


# ---------------------------------------------------------------------------
# R.7 Anchor mapping
# ---------------------------------------------------------------------------

_ANCHOR_COLS = ("chrom", "start", "end", "strand", "gene_id", "protein_id", "pathway_ids", "metabolite_id", "subject_id")


@register_adapter("R.7", "builtin")
def r7_anchor(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    md = ctx.module_dir
    ann = md / "feature_annotation.tsv"
    if ctx.dry_run:
        return StageResult("R.7", "dry_run", f"(read {ann.relative_to(ctx.project).as_posix()})")
    if not ann.exists():
        return StageResult("R.7", "failed", "R.7: feature_annotation.tsv missing (run R.6)")
    decl = ctx.topic.resource(ctx.resource)
    releases: dict[str, Any] = dict(cfg.get("releases") or {})
    idref = ctx.resource_cfg.get("id_reference")
    if isinstance(idref, dict) and idref.get("db"):
        releases.setdefault(str(idref["db"]), idref.get("release"))
    assembly = ctx.topic.assembly if not is_placeholder(ctx.topic.assembly) else None
    if assembly:
        releases.setdefault("assembly", assembly)
    feats: list[FeatureRow] = []
    unmapped: list[str] = []
    errors: list[str] = []
    for i, r in enumerate(read_tsv(ann), start=2):
        fid = (r.get("feature_id") or "").strip()
        if not fid:
            errors.append(f"line {i}: blank feature_id")
            continue
        full = fid if fid.startswith(f"{ctx.resource}:") else f"{ctx.resource}:{fid}"
        row = {k: r.get(k) for k in _ANCHOR_COLS if k in r}
        if not any((row.get(k) or "").strip() for k in ("chrom", "gene_id", "protein_id", "pathway_ids", "metabolite_id")):
            unmapped.append(full)
            continue
        try:
            feats.append(FeatureRow.model_validate({
                "feature_id": full,
                "resource": ctx.resource,
                "feature_type": r.get("feature_type") or cfg.get("feature_type") or decl.class_,
                "source": f"modalities/{ctx.resource}/{ctx.run_id}/feature_annotation.tsv#L{i}",
                "assembly": assembly if (row.get("chrom") or "").strip() else None,
                **row,
            }))
        except Exception as exc:  # noqa: BLE001 - report the row, do not drop it silently
            unmapped.append(full)
            errors.append(f"line {i}: {exc}")
    gate = gate_anchor_mapping(feats, unmapped, releases, ctx.resource)
    write_tsv(md / "feature_registry.tsv", feats, FeatureRow)
    atomic_write_text(md / "unmapped.tsv", "feature_id\trecovery\n" + "".join(f"{u}\tF4\n" for u in unmapped))
    atomic_write_json(md / "anchor_mapping.json", {"releases": releases, "n_mapped": len(feats), "n_unmapped": len(unmapped), "errors": errors})
    res = StageResult("R.7", "done", gates=[gate], outputs=[(md / "feature_registry.tsv").relative_to(ctx.project).as_posix()])
    # Release not recorded = hard fail; unmapped items = routed to F4, recorded, run continues.
    hard = [i for i in gate.issues if i.recovery != "F4"]
    if hard:
        res.status, res.message = "failed", "; ".join(f"{i.item}: {i.message}" for i in hard[:5])
    elif unmapped:
        res.message = f"{len(unmapped)} unmapped item(s) routed to F4 (see unmapped.tsv)"
    return res


# ---------------------------------------------------------------------------
# R.8 Freeze
# ---------------------------------------------------------------------------


@register_adapter("R.8", "builtin")
def r8_freeze(ctx: StageContext, cfg: dict[str, Any]) -> StageResult:
    md = ctx.module_dir
    if ctx.dry_run:
        return StageResult("R.8", "dry_run", f"(freeze {md.relative_to(ctx.project).as_posix()})")
    try:
        idx = freeze_dir(md, stage="R.8")
    except FreezeError as exc:
        return StageResult("R.8", "failed", str(exc))
    return StageResult("R.8", "done", outputs=[idx.relative_to(ctx.project).as_posix()])


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class ModuleRunner:
    def __init__(self, project: str | Path, run_id: str, resource: str, *, dry_run: bool = False,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self.project = Path(project).resolve()
        if not RUN_ID_RE.match(run_id):
            raise ModuleError(f"run_id {run_id!r} must match <YYYYMMDD>_<git_short_hash>_<label>")
        cdir = self.project / "config"
        topic: TopicConfig = load_config(cdir / "topic.yaml")
        if resource not in {r.id for r in topic.resources}:
            raise ModuleError(f"resource '{resource}' not declared in topic.yaml")
        if not topic.resource(resource).enabled:
            raise ModuleError(f"resource '{resource}' is disabled in topic.yaml (listed in not_available; no files produced)")
        acc, acc_err = validate_tsv(self.project / "manifests" / "accessions.tsv", AccessionRow)
        smp, smp_err = validate_tsv(self.project / "manifests" / "samples.tsv", SampleRow)
        if acc_err or smp_err:
            first = (acc_err + smp_err)[0]
            raise ModuleError(f"C1 manifests invalid: {Path(first.file).name}:{first.line}: {first.message}")
        self.ctx = StageContext(
            project=self.project, run_id=run_id, resource=resource, topic=topic,
            run_cfg=load_config(cdir / "run.yaml"), qc=load_config(cdir / "qc_thresholds.yaml"),
            accessions=acc, samples=smp, dry_run=dry_run, runner=runner,
        )

    def plan(self, stages: Optional[Sequence[str]] = None) -> list[tuple[str, str]]:
        out = []
        for st in stages or STAGES:
            cfg = self.ctx.stage_cfg(st)
            out.append((st, str(cfg.get("adapter") or DEFAULT_ADAPTER[st])))
        return out

    def run(self, stages: Optional[Sequence[str]] = None) -> list[StageResult]:
        sel = list(stages or STAGES)
        bad = [s for s in sel if s not in STAGES]
        if bad:
            raise ModuleError(f"unknown stage(s): {bad}")
        results: list[StageResult] = []
        for st, name in self.plan(sel):
            cfg = self.ctx.stage_cfg(st)
            cfg["_stage"] = st
            adapter = get_adapter(st, name)
            try:
                r = adapter(self.ctx, cfg)
            except (FreezeError, ModuleError) as exc:
                r = StageResult(st, "failed", str(exc))
            r.stage = st
            if self.ctx.dry_run and r.status == "done":
                r.status = "dry_run"
            results.append(r)
            if not r.ok:
                break
        if not self.ctx.dry_run:
            atomic_write_json(
                self.ctx.log_dir / "module_run.json",
                {"run_id": self.ctx.run_id, "resource": self.ctx.resource, "finished_at": _now(),
                 "excluded_samples": sorted(self.ctx.excluded), "stages": [r.as_dict() for r in results]},
            )
        return results
