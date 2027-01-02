import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { AnalyzeResponse } from "@/types/analysis";
import { ReportModal } from "./ReportModal";

afterEach(cleanup);

const SOURCE = "def private_name(items):\n    return helper(items)";

const PARTIAL = {
  success: true,
  time_complexity: "Unknown",
  space_complexity: "O(1)",
  confidence: "LOW",
  complexity_reasoning: "One call is unresolved.",
  statistics: {
    function_count: 1, loop_count: 0, for_loop_count: 0, while_loop_count: 0, conditional_count: 0,
    max_nesting_depth: 0, recursion_detected: false, recursion_count: 0, operation_count: 1,
    comprehension_count: 0, imported_modules: [],
  },
  detected_patterns: [],
  optimization_suggestions: [],
  analysis_status: "PARTIAL",
  limitations: ["The cost of helper is unknown."],
} as unknown as AnalyzeResponse;

function renderModal(includeSource: boolean) {
  return render(
    <ReportModal
      isOpen
      onClose={() => {}}
      result={PARTIAL}
      code={SOURCE}
      includeSource={includeSource}
      generatedAt="2026-11-30T12:00:00.000Z"
      fieldPresence={[]}
    />,
  );
}

describe("ReportModal Markdown report", () => {
  it("shows why a partial result is partial", () => {
    renderModal(true);
    expect(screen.getByText(/\*\*Status:\*\* PARTIAL/)).toBeTruthy();
    expect(screen.getByText(/The cost of helper is unknown\./)).toBeTruthy();
    expect(screen.getByText(/def private_name/)).toBeTruthy();
  });

  it("copies a report without the source when source inclusion is off", () => {
    const writeText = vi.fn();
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    renderModal(false);
    fireEvent.click(screen.getByRole("button", { name: "Copy Markdown" }));
    expect(writeText).toHaveBeenCalledOnce();
    expect(writeText.mock.calls[0][0]).toContain("**Status:** PARTIAL");
    expect(writeText.mock.calls[0][0]).not.toContain("private_name");
    vi.unstubAllGlobals();
  });
});
