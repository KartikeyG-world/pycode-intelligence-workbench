import type { AnalyzeResponse, HistoryDetail } from "@/types/analysis";

/**
 * Builds the dashboard's AnalyzeResponse from a stored history record.
 *
 * Persisted Phase 1B.2 metrics are used only when the backend reports them as
 * AVAILABLE. In every other case `scope_metrics` and `project_metrics` stay
 * undefined, so the metric panels render their explicit "unavailable" notices
 * instead of empty or zero values.
 */
export function restoreAnalysisFromHistory(detail: HistoryDetail): AnalyzeResponse {
  const storedMetrics: Pick<AnalyzeResponse, "scope_metrics" | "project_metrics"> =
    detail.metrics_status === "AVAILABLE"
      ? {
          scope_metrics: detail.scope_metrics ?? undefined,
          project_metrics: detail.project_metrics ?? undefined,
        }
      : {};

  return {
    success: true,
    time_complexity: detail.time_complexity,
    space_complexity: detail.space_complexity,
    confidence: detail.confidence as AnalyzeResponse["confidence"],
    complexity_reasoning: detail.complexity_reasoning,
    statistics: detail.statistics,
    structure: detail.structure,
    graph: detail.graph_data,
    detected_patterns: detail.detected_patterns,
    optimization_suggestions: detail.optimization_suggestions,
    functions: [],
    loops: [],
    recursion: {},
    analysis_scope: "legacy_unknown",
    analysis_complete: null,
    analysis_status: "LEGACY_RECORD",
    submission_id: detail.submission_id,
    ...storedMetrics,
  };
}
