"""Classify the Phase 1B.2 metrics stored with a historical analysis record.

Classification only reads what was saved. It never runs the analyzer, and it never
repairs, fills in or rewrites a stored payload.
"""

from typing import Any, FrozenSet, List, NamedTuple, Optional

from pydantic import TypeAdapter, ValidationError

from app.schemas.metrics import METRICS_SCHEMA_VERSION, ProjectMetricsSummary, UnifiedScopeMetrics
from app.schemas.project import StoredMetricsStatus

# Metrics schema versions whose stored payloads this server can interpret.
SUPPORTED_METRICS_SCHEMA_VERSIONS: FrozenSet[str] = frozenset({METRICS_SCHEMA_VERSION})

_SCOPE_METRICS = TypeAdapter(List[UnifiedScopeMetrics])
_PROJECT_METRICS = TypeAdapter(ProjectMetricsSummary)


class StoredMetricsState(NamedTuple):
    """Whether a record's stored metrics can be trusted, and why not when they cannot."""

    status: StoredMetricsStatus
    schema_version: Optional[str]
    reason: Optional[str]


def _is_unchanged_by_schema(adapter: TypeAdapter, stored: Any) -> bool:
    """Return True if ``stored`` validates and serializes back to exactly itself.

    A payload that only validates after coercion, defaulting or dropping keys is not
    the payload the analyzer produced, so it must not be presented as such.
    """
    try:
        return adapter.dump_python(adapter.validate_python(stored), mode="json") == stored
    except ValidationError:
        return False


def classify_stored_metrics(comparison_snapshot: Any, provenance: Any) -> StoredMetricsState:
    """Classify the scope and project metrics saved in ``comparison_snapshot``.

    ``provenance`` is the raw stored value. It supplies the metrics schema version
    that was in force when the record was written.
    """
    if provenance is None:
        return StoredMetricsState(
            "UNAVAILABLE_LEGACY",
            None,
            "This record predates metrics schema versioning, so its metrics cannot be verified.",
        )

    version = provenance.get("metrics_schema_version") if isinstance(provenance, dict) else None
    if not isinstance(version, str) or not version:
        return StoredMetricsState(
            "MALFORMED", None, "The stored metrics schema version is missing or invalid."
        )

    if version not in SUPPORTED_METRICS_SCHEMA_VERSIONS:
        return StoredMetricsState(
            "UNSUPPORTED_VERSION",
            version,
            "The stored metrics use a schema version this server does not support.",
        )

    snapshot = comparison_snapshot if isinstance(comparison_snapshot, dict) else {}
    if not (
        _is_unchanged_by_schema(_SCOPE_METRICS, snapshot.get("scope_metrics"))
        and _is_unchanged_by_schema(_PROJECT_METRICS, snapshot.get("project_metrics"))
    ):
        return StoredMetricsState(
            "MALFORMED",
            version,
            "The stored metrics are missing or do not match their schema version.",
        )

    return StoredMetricsState("AVAILABLE", version, None)
