import { test } from "node:test";
import assert from "node:assert/strict";
import { restoreAnalysisFromHistory } from "./historyRestore.ts";
import type {
  HistoryDetail,
  HistoryMetricsStatus,
  ProjectMetricsSummary,
  UnifiedScopeMetrics,
} from "@/types/analysis";

const SCOPES = [
  { scope_id: "<module>", name: "<module>", scope_type: "module" },
] as unknown as UnifiedScopeMetrics[];

const PROJECT = { total_scopes: 1, procedural_scopes: 0 } as unknown as ProjectMetricsSummary;

function detail(overrides: Partial<HistoryDetail> = {}): HistoryDetail {
  return {
    id: "result-1",
    submission_id: "submission-1",
    title: "Stored",
    code_snippet: "x = 1",
    code: "x = 1\n",
    time_complexity: "O(1)",
    space_complexity: "O(1)",
    confidence: "HIGH",
    created_at: "2026-12-08T10:00:00Z",
    complexity_reasoning: "Constant time",
    statistics: {} as HistoryDetail["statistics"],
    structure: {} as HistoryDetail["structure"],
    graph_data: {} as HistoryDetail["graph_data"],
    detected_patterns: [],
    optimization_suggestions: [],
    ...overrides,
  };
}

test("restores persisted metrics unchanged when metrics_status is AVAILABLE", () => {
  const restored = restoreAnalysisFromHistory(
    detail({
      metrics_status: "AVAILABLE",
      metrics_contract_version: "1.0.0",
      scope_metrics: SCOPES,
      project_metrics: PROJECT,
    })
  );
  assert.strictEqual(restored.scope_metrics, SCOPES);
  assert.strictEqual(restored.project_metrics, PROJECT);
  assert.equal(restored.submission_id, "submission-1");
  assert.equal(restored.analysis_status, "LEGACY_RECORD");
});

for (const status of [
  "LEGACY_UNAVAILABLE",
  "UNSUPPORTED_CONTRACT_VERSION",
  "INVALID_PAYLOAD",
] as HistoryMetricsStatus[]) {
  test(`leaves metrics undefined when metrics_status is ${status}`, () => {
    const restored = restoreAnalysisFromHistory(
      // Even if a payload is present, it is not shown for a non-AVAILABLE status.
      detail({ metrics_status: status, scope_metrics: SCOPES, project_metrics: PROJECT })
    );
    assert.equal(restored.scope_metrics, undefined);
    assert.equal(restored.project_metrics, undefined);
  });
}

test("leaves metrics undefined for responses from backends without metric persistence", () => {
  const restored = restoreAnalysisFromHistory(detail());
  assert.equal(restored.scope_metrics, undefined);
  assert.equal(restored.project_metrics, undefined);
  assert.equal("scope_metrics" in restored, false);
});

test("does not synthesize empty metrics when AVAILABLE metrics are null", () => {
  const restored = restoreAnalysisFromHistory(
    detail({ metrics_status: "AVAILABLE", scope_metrics: [], project_metrics: null })
  );
  assert.deepEqual(restored.scope_metrics, []);
  assert.equal(restored.project_metrics, undefined);
});
