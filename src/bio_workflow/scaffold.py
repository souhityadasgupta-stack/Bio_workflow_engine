"""Create the §3.4 server/project directory tree.

``init`` creates the static folders, copies the config templates (which keep
every ``[CUSTOMIZE: ...]`` / ``[MISSING: ...]`` placeholder), writes empty C1
manifest headers and the JSON Schemas for C1-C7. Run-scoped folders such as
``work/<run_id>/`` are created later by the module runner, never here.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from importlib import resources as _res
from pathlib import Path
from typing import Optional

from .contracts import AccessionRow, ResourceRow, SampleRow, export_json_schemas, model_columns
from .hashing import atomic_write_text

# Static folders from §3.4 (no <run_id>/<date> placeholders: those are per run).
TREE_DIRS: tuple[str, ...] = (
    "config",
    "config/slurm",
    "manifests",
    "schemas",
    "envs/containers",
    "envs/conda",
    "workflow/modules",
    "workflow/scripts",
    "discovery",
    "raw",
    "ref",
    "resources",
    "quarantine",
    "work",
    "modalities",
    "integration",
    "analysis",
    "results",
    "literature",
    "qc",
    "logs",
    "reports",
)

# Config files the package ships (the user's layout) + the two §3.4 lists that
# are not in the package layout. Those two are written from the spec text.
CONFIG_TEMPLATES = (
    "topic.yaml",
    "run.yaml",
    "qc_thresholds.yaml",
    "integration.yaml",
    "analysis.yaml",
    "literature_plan.yaml",
)

SEARCH_PLAN_TEMPLATE = """\
# config/search_plan.yaml (spec v2.1 §3.2). Draft with [LLM], approve as a human (D1-D2).
resources:
  atac:  [{db: ena_read_run, query: 'tax_eq([CUSTOMIZE]) AND library_strategy="ATAC-seq"'}]
  mirna: [{db: ena_read_run, query: 'tax_eq([CUSTOMIZE]) AND library_strategy="miRNA-Seq"'}]
  tf:    [{db: encode, query: {assay_title: "TF ChIP-seq", target_label: "[CUSTOMIZE: TF]"}}]
  prot:  [{db: pride, keywords: "[CUSTOMIZE: topic terms]"}]
  metab: [{db: metabolights, keywords: "[CUSTOMIZE: topic terms]"}]
topic_terms: "[CUSTOMIZE]"
approved_by: "[MISSING: reviewer]"
approved_on: "[MISSING: date]"
"""

SLURM_PROFILE_TEMPLATE = """\
# config/slurm/profile.yaml (spec v2.1 §3.3). Set from a pilot run's sacct data.
account: "[MISSING: account]"
partition: "[MISSING: partition]"
concurrency_cap: "[CUSTOMIZE]"
max_attempts: "[CUSTOMIZE]"
scratch: "[MISSING: scratch path, purge policy]"
min_free_space_gb: null          # [CUSTOMIZE] pre-flight gate
default: {cpus_per_task: "[CUSTOMIZE]", mem: "[CUSTOMIZE]", time: "[CUSTOMIZE]"}
rules: {}                        # per-rule overrides: {<rule>: {cpus_per_task, mem, time, partition}}
"""

README_TEMPLATE = """\
# {name}

Project tree created by `bio-workflow init` (Multi-Resource Computational Biology
Workflow Specification v2.1, §3.4).

* Fill `config/topic.yaml` first, then the other config files.
* Every `[CUSTOMIZE: ...]` and `[MISSING: ...]` must be resolved before a real run;
  `bio-workflow validate --strict` lists what is left.
* `raw/`, `ref/` and `resources/` become read-only after verification.
* Frozen folders (`modalities/`, `integration/`, `analysis/`, `results/`) are never
  overwritten; a change is a new `run_id` = `<YYYYMMDD>_<git_short_hash>_<label>`.
* No personal names or spaces in paths.
"""

RESOURCES_TSV_COLUMNS = model_columns(ResourceRow)


@dataclass
class ScaffoldResult:
    root: Path
    created_dirs: list[str] = field(default_factory=list)
    written_files: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)


class ScaffoldError(ValueError):
    pass


def check_path_safe(path: Path) -> None:
    """§3.4: no spaces in paths (shell safety). Only the part we create is checked."""
    if re.search(r"\s", path.name):
        raise ScaffoldError(f"project folder name must not contain whitespace: {path.name!r}")


def template_dir() -> Path:
    """Locate the config templates: packaged copy first, then the source checkout."""
    try:
        packaged = _res.files("bio_workflow") / "_config_templates"
        if packaged.is_dir():
            return Path(str(packaged))
    except (ModuleNotFoundError, FileNotFoundError):  # pragma: no cover
        pass
    src = Path(__file__).resolve().parents[2] / "config"
    if src.is_dir():
        return src
    raise ScaffoldError("config templates not found (expected bio_workflow/_config_templates or ../../config)")


def _write(root: Path, rel: str, text: str, res: ScaffoldResult, force: bool) -> None:
    p = root / rel
    if p.exists() and not force:
        res.skipped_files.append(rel)
        return
    atomic_write_text(p, text)
    res.written_files.append(rel)


def init_project(root: str | Path, *, force: bool = False, templates: Optional[Path] = None) -> ScaffoldResult:
    """Create the §3.4 tree under ``root``. Existing files are kept unless ``force``."""
    root = Path(root).expanduser().resolve()
    check_path_safe(root)
    res = ScaffoldResult(root=root)
    root.mkdir(parents=True, exist_ok=True)
    for d in TREE_DIRS:
        p = root / d
        if not p.exists():
            p.mkdir(parents=True)
            res.created_dirs.append(d)

    tdir = templates or template_dir()
    for name in CONFIG_TEMPLATES:
        srcf = tdir / name
        if not srcf.exists():
            raise ScaffoldError(f"missing config template {srcf}")
        dst = root / "config" / name
        if dst.exists() and not force:
            res.skipped_files.append(f"config/{name}")
            continue
        shutil.copyfile(srcf, dst)
        res.written_files.append(f"config/{name}")

    _write(root, "config/search_plan.yaml", SEARCH_PLAN_TEMPLATE, res, force)
    _write(root, "config/slurm/profile.yaml", SLURM_PROFILE_TEMPLATE, res, force)
    _write(root, "README.md", README_TEMPLATE.format(name=root.name), res, force)
    _write(root, "envs/modules.txt", "# module name/version, one per line [CUSTOMIZE]\n", res, force)
    _write(root, "manifests/accessions.tsv", "\t".join(model_columns(AccessionRow)) + "\n", res, force)
    sample_cols = [c for c in model_columns(SampleRow) if c != "sample_accession"]
    _write(root, "manifests/samples.tsv", "\t".join(sample_cols) + "\n", res, force)
    _write(root, "manifests/resources.tsv", "\t".join(RESOURCES_TSV_COLUMNS) + "\n", res, force)

    for p in export_json_schemas(root / "schemas"):
        res.written_files.append(p.relative_to(root).as_posix())
    return res


def run_dirs(root: str | Path, run_id: str) -> dict[str, Path]:
    """Paths for one run (created on demand by the runner)."""
    root = Path(root)
    return {
        "qc": root / "qc" / run_id,
        "logs": root / "logs" / run_id,
        "integration": root / "integration" / run_id,
        "analysis": root / "analysis" / run_id,
        "results": root / "results" / run_id,
    }
