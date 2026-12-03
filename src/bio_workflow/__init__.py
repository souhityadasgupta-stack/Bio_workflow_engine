"""bio_workflow: implementation of the Multi-Resource Computational Biology
Workflow Specification v2.1 (contracts C1-C7, gates, R-module runner, anchor
integration, literature verification and the R3 report verifier).

Nothing in this package supplies a QC threshold, window size, path or citation.
Those come from the user's config files; unset values stay as
``[CUSTOMIZE: ...]`` / ``[MISSING: ...]`` and gates refuse to pass on them.
"""

__version__ = "0.1.0"
SPEC_VERSION = "2.1"

# Canonical tag strings (spec "Tag conventions"). The em dash is U+2014.
TAG_SUGGESTED = "[SUGGESTED — VERIFY]"
TAG_MISSING_PREFIX = "[MISSING:"
TAG_CUSTOMIZE_PREFIX = "[CUSTOMIZE"
TAG_UNVERIFIED_PREFIX = "[UNVERIFIED / REQUIRES LIVE LOOKUP:"


def unverified_tag(query: str) -> str:
    """Return the exact unverified-literature marker for ``query``."""
    return f"[UNVERIFIED / REQUIRES LIVE LOOKUP: {query}]"


__all__ = [
    "__version__",
    "SPEC_VERSION",
    "TAG_SUGGESTED",
    "TAG_MISSING_PREFIX",
    "TAG_CUSTOMIZE_PREFIX",
    "TAG_UNVERIFIED_PREFIX",
    "unverified_tag",
]
