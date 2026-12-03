"""Command-line entrypoints: init, validate, run, lit-check, verify-report.

Exit codes: 0 = pass, 1 = gate/verification failure, 2 = incomplete (e.g. V7
skipped offline, or a gate UNCONFIGURED), 3 = usage/config error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import SPEC_VERSION, __version__
from .contracts import (
    AnalysisConfig,
    EvidencePack,
    LiteraturePack,
    RunConfig,
    find_unset,
    is_placeholder,
    load_config,
    load_json_model,
)
from .gates import Status, gate_configs, gate_manifests, gate_preflight
from .hashing import sha256_file


def _p(msg: str = "") -> None:
    print(msg, flush=True)


def _project(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    if not (p / "config").is_dir():
        raise SystemExit(f"error: {p} is not a project root (no config/); run `bio-workflow init {path}` first")
    return p


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def cmd_init(a: argparse.Namespace) -> int:
    from .scaffold import ScaffoldError, init_project

    try:
        res = init_project(a.project, force=a.force)
    except ScaffoldError as exc:
        _p(f"error: {exc}")
        return 3
    _p(f"Project tree (spec v{SPEC_VERSION} §3.4) at {res.root}")
    _p(f"  created {len(res.created_dirs)} folder(s), wrote {len(res.written_files)} file(s), kept {len(res.skipped_files)} existing file(s)")
    for s in res.skipped_files:
        _p(f"  kept: {s}")
    _p("Next: fill config/topic.yaml, then run `bio-workflow validate --project <root> --strict`.")
    return 0


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


def cmd_validate(a: argparse.Namespace) -> int:
    root = _project(a.project)
    results = [gate_configs(root / "config", strict=a.strict)]
    topic = None
    try:
        topic = load_config(root / "config" / "topic.yaml")
    except Exception:  # reported by gate_configs
        pass
    mdir = root / "manifests"
    if (mdir / "accessions.tsv").exists() and (mdir / "samples.tsv").exists():
        results.append(gate_manifests(mdir, topic))
    if a.preflight:
        prof = root / "config" / "slurm" / "profile.yaml"
        need = None
        if prof.exists():
            import yaml

            need = (yaml.safe_load(prof.read_text(encoding="utf-8")) or {}).get("min_free_space_gb")
        results.append(gate_preflight(root, min_free_gb=need))
    unset = results[0].details.get("unset", {})
    if a.json:
        _p(json.dumps({
            "results": [{"gate": r.gate, "status": r.status.value, "issues": [i.as_row() for i in r.issues]} for r in results],
            "unset": unset,
        }, indent=2))
    else:
        for r in results:
            _p(r.summary())
        if unset and not a.strict:
            total = sum(len(v) for v in unset.values())
            _p(f"\n{total} unresolved [CUSTOMIZE]/[MISSING]/null value(s) (allowed for templates; `--strict` fails on them):")
            for f, paths in unset.items():
                _p(f"  {f}: {', '.join(paths[:8])}{' …' if len(paths) > 8 else ''}")
    if any(r.status == Status.FAIL for r in results):
        return 1
    if any(r.status == Status.UNCONFIGURED for r in results):
        return 2
    return 0


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def cmd_run(a: argparse.Namespace) -> int:
    from .modules import STAGES, ModuleError, ModuleRunner

    root = _project(a.project)
    stages: Optional[list[str]] = None
    if a.stages:
        stages = [s.strip() for s in a.stages.split(",") if s.strip()]
        if len(stages) == 1 and ":" in stages[0]:
            lo, hi = stages[0].split(":")
            stages = list(STAGES[STAGES.index(lo): STAGES.index(hi) + 1])
    if a.preflight:
        g = gate_preflight(root, min_free_gb=a.min_free_gb)
        _p(g.summary())
        if not g.passed:
            return 1 if g.status == Status.FAIL else 2
    try:
        runner = ModuleRunner(root, a.run_id, a.resource, dry_run=a.dry_run)
    except (ModuleError, ValueError) as exc:
        _p(f"error: {exc}")
        return 3
    if a.dry_run:
        _p("Plan (dry run):")
        for st, ad in runner.plan(stages):
            _p(f"  {st} -> adapter '{ad}'")
    try:
        results = runner.run(stages)
    except ModuleError as exc:
        _p(f"error: {exc}")
        return 3
    for r in results:
        _p(f"{r.stage} [{r.status}] {r.message}")
        for g in r.gates:
            _p("  " + g.summary().replace("\n", "\n  "))
        for o in r.outputs[:20]:
            _p(f"    -> {o}")
    return 0 if all(r.ok for r in results) else 1


# ---------------------------------------------------------------------------
# lit-check
# ---------------------------------------------------------------------------


def cmd_lit_check(a: argparse.Namespace) -> int:
    from .literature import LiteratureClient, OfflineTransport, UrllibTransport, run_plan, write_literature

    root = _project(a.project)
    plan_path = Path(a.plan) if a.plan else root / "config" / "literature_plan.yaml"
    plan = load_config(plan_path)
    topic = load_config(root / "config" / "topic.yaml")
    if (plan.approved_by is None or is_placeholder(plan.approved_by)) and not a.allow_unapproved:
        _p("error: literature_plan.yaml is not approved (approved_by is unset). L0 needs human approval;"
           " pass --allow-unapproved for a trial run.")
        return 3
    topic_sha = sha256_file(root / "config" / "topic.yaml")
    recorded = (plan.built_from or {}).get("topic_sha256")
    if recorded and not is_placeholder(recorded) and recorded.removeprefix("sha256:") != topic_sha:
        _p("warning: topic.yaml changed since the plan was built (built_from.topic_sha256 differs); re-approve the plan")
    client = LiteratureClient(OfflineTransport() if a.offline else UrllibTransport(timeout=a.timeout))
    result = run_plan(plan, client, plan_sha256=sha256_file(plan_path), resource_ids=topic.enabled, lit_id=a.lit_id)
    out = root / "literature" / result.pack.lit_id
    if (out / "literature_pack.json").exists():
        _p(f"error: {out} already has a literature pack; use a new lit_id (e.g. _v2)")
        return 3
    paths = write_literature(out, result, client)
    pk = result.pack
    n_ver = sum(1 for r in pk.records if r.status == "verified")
    _p(f"Literature pack {pk.lit_id}: {len(pk.records)} record(s), {n_ver} verified; network: {pk.network_status}")
    _p(f"Literature: {'VERIFIED' if pk.verified else 'NOT VERIFIED'}")
    for q in pk.unresolved_queries:
        _p(f"  unresolved {q}")
    for k, p in paths.items():
        _p(f"  {k}: {p.relative_to(root).as_posix()}")
    return 0 if pk.verified else 2


# ---------------------------------------------------------------------------
# verify-report
# ---------------------------------------------------------------------------


def cmd_verify_report(a: argparse.Namespace) -> int:
    from .literature import LiteratureClient, UrllibTransport, recheck_record
    from .reporting import ReportVerifier, write_verification

    draft = Path(a.draft)
    ev = load_json_model(a.evidence_pack, EvidencePack)
    lit = load_json_model(a.literature_pack, LiteraturePack)
    run_cfg: Optional[RunConfig] = None
    ana_cfg: Optional[AnalysisConfig] = None
    if a.project:
        root = _project(a.project)
        run_cfg = load_config(root / "config" / "run.yaml")
        ana_cfg = load_config(root / "config" / "analysis.yaml")
    recheck = None
    if not a.offline:
        client = LiteratureClient(UrllibTransport(timeout=a.timeout))
        recheck = lambda rec: recheck_record(rec, client)  # noqa: E731
    v = ReportVerifier(ev, lit, run_cfg=run_cfg, analysis_cfg=ana_cfg,
                       evidence_pack_path=a.evidence_pack, literature_pack_path=a.literature_pack, recheck=recheck)
    res = v.verify(draft.read_text(encoding="utf-8"))
    if a.out:
        out = Path(a.out)
    elif draft.parent.name == "drafts":
        out = draft.parent.parent / "verification.tsv"
    else:
        out = draft.with_name("verification.tsv")
    write_verification(out, res)
    for g, st in res.gate_status.items():
        _p(f"{g}: {st}")
    for f in res.findings:
        if f.verdict != "PASS":
            where = f" {f.sentence_id}" if f.sentence_id else ""
            _p(f"  {f.gate} {f.verdict}{where}: {f.reason}")
    _p(f"\n{res.header_line()}")
    _p(f"Draft {'REJECTED' if res.draft_rejected else 'not rejected'}; sentences to return to R2: {', '.join(res.rejected_sentences) or 'none'}")
    _p(f"verification.tsv: {out}")
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[res.overall]


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bio-workflow", description=f"Multi-resource workflow engine (spec v{SPEC_VERSION})")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__} (spec v{SPEC_VERSION})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create the §3.4 project tree with config templates")
    p.add_argument("project")
    p.add_argument("--force", action="store_true", help="overwrite existing template files")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("validate", help="validate configs (C2) and manifests (C1)")
    p.add_argument("--project", required=True)
    p.add_argument("--strict", action="store_true", help="fail on any unresolved [CUSTOMIZE]/[MISSING]/null")
    p.add_argument("--preflight", action="store_true", help="also run the §3.3 pre-flight gate")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("run", help="run R-module stages R.1-R.8 for one resource")
    p.add_argument("--project", required=True)
    p.add_argument("--resource", required=True)
    p.add_argument("--run-id", required=True, help="<YYYYMMDD>_<git_short_hash>_<label>")
    p.add_argument("--stages", help="comma list (R.1,R.2) or range (R.1:R.4); default all")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--preflight", action="store_true", help="run the pre-flight gate first")
    p.add_argument("--min-free-gb", default=None, help="pre-flight free-space requirement [CUSTOMIZE]")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("lit-check", help="L1-L2: retrieve and verify literature from the approved plan")
    p.add_argument("--project", required=True)
    p.add_argument("--plan")
    p.add_argument("--lit-id")
    p.add_argument("--offline", action="store_true", help="no network: every query becomes UNVERIFIED")
    p.add_argument("--allow-unapproved", action="store_true")
    p.add_argument("--timeout", type=float, default=20.0)
    p.set_defaults(fn=cmd_lit_check)

    p = sub.add_parser("verify-report", help="R3: run V1-V12 on a draft")
    p.add_argument("--draft", required=True)
    p.add_argument("--evidence-pack", required=True)
    p.add_argument("--literature-pack", required=True)
    p.add_argument("--project", help="project root, for V10 config checks")
    p.add_argument("--offline", action="store_true", help="skip V7 live re-check (result INCOMPLETE)")
    p.add_argument("--out")
    p.add_argument("--timeout", type=float, default=20.0)
    p.set_defaults(fn=cmd_verify_report)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except SystemExit as exc:
        if isinstance(exc.code, str):
            _p(exc.code)
            return 3
        raise
    except FileNotFoundError as exc:
        _p(f"error: {exc}")
        return 3


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
