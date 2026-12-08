"""Versioned persistence of Phase 1B.2 metrics on analysis history records.

New analysis results store the exact ``scope_metrics`` and ``project_metrics``
payloads produced by the live analysis, together with the metrics contract
version they were produced under. History retrieval reads those stored payloads
back without recomputing them, and reports explicitly when a record's metrics
are unavailable instead of synthesizing empty or zero values.
"""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Literal, Optional

from pydantic import TypeAdapter, ValidationError

from app.schemas.analysis import AnalyzeResponse
from app.schemas.metrics import ProjectMetricsSummary, UnifiedScopeMetrics

# Version of the persisted Phase 1B.2 metric contract (UnifiedScopeMetrics and
# ProjectMetricsSummary as defined in app/schemas/metrics.py). Bump it whenever a
# change to those schemas or to the analyzers would make an old stored payload
# mean something different, and add the new value to the supported set only
# once the reader can interpret it.
METRICS_CONTRACT_VERSION = "1.0.0"
SUPPORTED_METRICS_CONTRACT_VERSIONS: FrozenSet[str] = frozenset({METRICS_CONTRACT_VERSION})

MetricsPersistenceStatus = Literal[
    "AVAILABLE",
    "LEGACY_UNAVAILABLE",
    "UNSUPPORTED_CONTRACT_VERSION",
    "INVALID_PAYLOAD",
]

_SCOPE_METRICS_ADAPTER = TypeAdapter(List[UnifiedScopeMetrics])


@dataclass(frozen=True)
class SerializedMetrics:
    """Metric payloads ready to be written to an AnalysisResult row."""

    scope_metrics: List[Dict[str, Any]]
    project_metrics: Optional[Dict[str, Any]]
    metrics_contract_version: str


@dataclass(frozen=True)
class PersistedMetrics:
    """Metrics read back from an AnalysisResult row, with an explicit status."""

    status: MetricsPersistenceStatus
    contract_version: Optional[str]
    scope_metrics: Optional[List[UnifiedScopeMetrics]] = None
    project_metrics: Optional[ProjectMetricsSummary] = None
    reason: Optional[str] = None


def serialize_metrics(response: AnalyzeResponse) -> SerializedMetrics:
    """Serialize the live Phase 1B.2 metrics of an analysis response for storage."""
    return SerializedMetrics(
        scope_metrics=[scope.model_dump() for scope in response.scope_metrics],
        project_metrics=response.project_metrics.model_dump() if response.project_metrics else None,
        metrics_contract_version=METRICS_CONTRACT_VERSION,
    )


def load_persisted_metrics(
    contract_version: Optional[str],
    scope_metrics: Any,
    project_metrics: Any,
) -> PersistedMetrics:
    """Interpret stored metric columns without recomputing or reshaping them.

    - No contract version: the record predates versioned metric persistence, so
      its metrics are reported unavailable (never inferred from other columns).
    - Unknown contract version: the payload is not reinterpreted under the
      current contract.
    - Supported version: the payload must validate against the contract and
      serialize back to exactly the stored JSON; otherwise it is reported as
      invalid rather than silently altered.
    """
    if contract_version is None:
        return PersistedMetrics(
            status="LEGACY_UNAVAILABLE",
            contract_version=None,
            reason=(
                "This record was saved before Phase 1B.2 metrics were persisted. "
                "Its scope and project metrics are unavailable; re-running the analysis "
                "creates a new record under the current analyzer."
            ),
        )

    if contract_version not in SUPPORTED_METRICS_CONTRACT_VERSIONS:
        return PersistedMetrics(
            status="UNSUPPORTED_CONTRACT_VERSION",
            contract_version=contract_version,
            reason=(
                f"Stored metrics use contract version '{contract_version}', which this server "
                f"does not support (supported: {', '.join(sorted(SUPPORTED_METRICS_CONTRACT_VERSIONS))}). "
                "The payload is not reinterpreted."
            ),
        )

    if not isinstance(scope_metrics, list):
        return _invalid(contract_version, "stored scope_metrics is missing or is not a list")

    try:
        scopes = _SCOPE_METRICS_ADAPTER.validate_python(scope_metrics)
        project = (
            ProjectMetricsSummary.model_validate(project_metrics)
            if project_metrics is not None
            else None
        )
    except ValidationError as exc:
        return _invalid(contract_version, f"stored payload does not match the contract ({exc.error_count()} error(s))")

    # Validation may coerce types, fill defaults or drop unknown keys. Require an
    # exact round trip so the API never returns something other than what was stored.
    if [scope.model_dump() for scope in scopes] != scope_metrics or (
        (project.model_dump() if project is not None else None) != project_metrics
    ):
        return _invalid(contract_version, "stored payload does not round-trip unchanged under the contract")

    return PersistedMetrics(
        status="AVAILABLE",
        contract_version=contract_version,
        scope_metrics=scopes,
        project_metrics=project,
    )


def _invalid(contract_version: str, detail: str) -> PersistedMetrics:
    return PersistedMetrics(
        status="INVALID_PAYLOAD",
        contract_version=contract_version,
        reason=f"Stored Phase 1B.2 metrics could not be read: {detail}.",
    )


__all__ = [
    "METRICS_CONTRACT_VERSION",
    "SUPPORTED_METRICS_CONTRACT_VERSIONS",
    "MetricsPersistenceStatus",
    "SerializedMetrics",
    "PersistedMetrics",
    "serialize_metrics",
    "load_persisted_metrics",
]
