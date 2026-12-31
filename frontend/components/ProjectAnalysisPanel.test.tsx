import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import ProjectAnalysisPanel from "./ProjectAnalysisPanel";

vi.mock("@/lib/api", () => ({
  analyzeProject: vi.fn(async () => ({
    schema_version: "1",
    title: "Project",
    success: true,
    file_count: 3,
    total_bytes: 100,
    total_ast_nodes: 20,
    time_complexity: "O(n)",
    space_complexity: "O(n)",
    confidence: "high",
    analysis_status: "PARTIAL",
    circular_imports: [["alpha", "beta"]],
    cross_module_edges: [
      { caller_module: "main", caller_id: "main", caller_qualified_name: "main", callee_module: "alpha", callee_id: "run", callee_name: "run", lineno: 5, col_offset: 4, is_resolved: true, resolution_kind: "import", unresolved_reason: null },
      { caller_module: "alpha", caller_id: "run", caller_qualified_name: "run", callee_module: "beta", callee_id: "helper", callee_name: "helper", lineno: 5, col_offset: 4, is_resolved: true, resolution_kind: "import", unresolved_reason: null },
    ],
    unresolved_calls: [{ module: "main", caller_id: "main", callee_name: "missing_helper", line: 6, resolution_kind: "unresolved", reason: "No matching function" }],
    modules: ["main", "alpha", "beta"].map((name) => ({
      path: `${name}.py`,
      module_name: name,
      is_package: false,
      imported_local_modules: [],
      imported_external_modules: [],
      unresolved_imports: [],
      analysis: { functions: [{ func_id: name === "main" ? "main" : name === "alpha" ? "run" : "helper", name: name === "main" ? "main" : name === "alpha" ? "run" : "helper", qualified_name: name === "main" ? "main" : name === "alpha" ? "run" : "helper", start_line: 4, end_line: 6, call_sites: [] }], call_graph: { nodes: [], edges: [] } },
    })),
    limitations: [],
    provenance: {},
    error: null,
  })),
}));

describe("ProjectAnalysisPanel", () => {
  it("submits project files and renders selection, filtering, unresolved calls and cycles", async () => {
    render(<ProjectAnalysisPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Analyze project" }));
    expect(await screen.findByRole("heading", { name: "Project call graph" })).toBeTruthy();
    expect(screen.getByText(/missing_helper/)).toBeTruthy();
    expect(screen.getByText("Circular imports")).toBeTruthy();
    expect(screen.getByText("alpha → beta")).toBeTruthy();
    expect(screen.getByText("Recursive call components")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /alpha::run/ }));
    expect(screen.getByText(/alpha.py/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/Search functions/), { target: { value: "beta::helper" } });
    expect(screen.getByRole("button", { name: /beta::helper/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /main::main/ })).toBeNull();
  });
});
