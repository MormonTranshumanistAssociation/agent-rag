"""agent-rag: provenance-aware corpus tooling for historical RAG projects."""

from .sovereign import (
    IntegrityError,
    SovereignIntegrityError,
    build_sovereign_index,
    init_community_subject,
    search_sovereign_index,
    verify_index_integrity,
    verify_quotation,
)
from .subject_pack import build_subject_pack, validate_subject_pack

__all__ = [
    "IntegrityError",
    "SovereignIntegrityError",
    "build_sovereign_index",
    "build_subject_pack",
    "init_community_subject",
    "search_sovereign_index",
    "validate_subject_pack",
    "verify_index_integrity",
    "verify_quotation",
]
__version__ = "0.1.0"
