import React from "react";
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, fireEvent, cleanup, waitFor, within } from "@testing-library/react";
import type { ProjectAnalyzeResponse } from "@/types/analysis";

vi.mock("@monaco-editor/react", () => ({
  default: (props: { value: string; onChange?: (value: string) => void }) => (
    <textarea
      aria-label="Project Python file editor"
      value={props.value}
      onChange={(event) => props.onChange?.(event.target.value)}
    />
  ),
}));

vi.mock("@/components/ComplexityChart", () => ({ ComplexityChart: () => <div data-testid="module-chart" /> }));
vi.mock("@/components/StructureFlow", () => ({ StructureFlow: () => <div data-testid="module-structure" /> }));
vi.mock("@/components/CallGraphExplorer", () => ({ CallGraphExplorer: () => <div data-testid="module-call-graph" /> }));
vi.mock("@/components/metrics/MetricsOverview", () => ({ MetricsOverview: () => null }));
vi.mock("@/components/metrics/ScopeMetricsTable", () => ({ ScopeMetricsTable: () => null }));

vi.mock("@/lib/api", () => ({
  analyzeProject: vi.fn(),
  AuthenticationRequiredError: class AuthenticationRequiredError extends Error {
    constructor(message = "Sign in to analyze multi-file projects.") {
      super(message);
      this.name = "AuthenticationRequiredError";
    }
  },
}));

import { analyzeProject } from "@/lib/api";
import { MAX_PROJECT_FILES, MAX_PROJECT_TOTAL_BYTES } from "@/lib/projectWorkspace";
import { ProjectWorkspace } from "./ProjectWorkspace";

const mockedAnalyzeProject = vi.mocked(analyzeProject);

function buildSuccessResponse(): ProjectAnalyzeResponse {
  return {
    schema_version: "1.0.0",
    success: true,
    title: "Data Pipeline Package",
    file_count: 2,
    total_bytes: 180,
    total_ast_nodes: 42,
    time_complexity: "Unknown (contains unresolved operations; known lower bound: O(n))",
    space_complexity: "O(1)",
    confidence: "MEDIUM",
    analysis_status: "PARTIAL",
    circular_imports: [["a", "b"]],
    cross_module_edges: [
      {
        caller_module: "app",
        caller_id: "main@4",
        caller_qualified_name: "main",
        callee_module: "pkg.helpers",
        callee_id: "linear_scan@1",
        callee_name: "linear_scan",
        lineno: 5,
        col_offset: 11,
        is_resolved: true,
        resolution_kind: "cross_module",
        unresolved_reason: null,
      },
      {
        caller_module: "app",
        caller_id: "main@4",
        caller_qualified_name: "main",
        callee_module: "numpy",
        callee_id: null,
        callee_name: "np.sum",
        lineno: 6,
        col_offset: 11,
        is_resolved: false,
        resolution_kind: "external",
        unresolved_reason: "external_import",
      },
    ],
    unresolved_calls: [
      {
        module: "app",
        caller_id: "main@4",
        callee_name: "np.sum",
        line: 6,
        resolution_kind: "external",
        reason: "external_import",
      },
    ],
    limitations: ["Circular local imports detected: a -> b."],
    provenance: {
      provenance_schema_version: "1.0.0",
      analyzer_version: "1.0.0",
      backend_python_version: "3.13.1",
      backend_python_implementation: "CPython",
      target_python_syntax_version: "3.11",
      target_python_syntax_explicit: true,
      metrics_schema_version: "1.0.0",
      cost_model_revision: "1.0.0",
    },
    modules: [
      {
        path: "app.py",
        module_name: "app",
        is_package: false,
        imported_local_modules: ["pkg.helpers"],
        imported_external_modules: ["numpy"],
        unresolved_imports: [
          {
            module: "pkg.helpers",
            symbol: "*",
            line: 2,
            reason: "wildcard_import_ambiguous",
          },
        ],
        analysis: {
          success: true,
          time_complexity: "O(n)",
          space_complexity: "O(1)",
          confidence: "MEDIUM",
          complexity_reasoning: "Calls linear_scan across module boundary.",
          statistics: {
            function_count: 1,
            loop_count: 0,
            for_loop_count: 0,
            while_loop_count: 0,
            conditional_count: 0,
            max_nesting_depth: 0,
            recursion_detected: false,
            recursion_count: 0,
            operation_count: 2,
            comprehension_count: 0,
            imported_modules: ["pkg.helpers", "numpy"],
          },
          detected_patterns: ["cross_module_call"],
          optimization_suggestions: [],
          structure: { nodes: [], edges: [] },
          graph: { active_complexity: "O(n)", growth_points: [], disclaimer: "" },
          functions: [],
          loops: [],
          recursion: {},
          analysis_status: "PARTIAL",
        },
      },
      {
        path: "pkg/helpers.py",
        module_name: "pkg.helpers",
        is_package: false,
        imported_local_modules: [],
        imported_external_modules: [],
        unresolved_imports: [],
        analysis: {
          success: true,
          time_complexity: "O(n)",
          space_complexity: "O(1)",
          confidence: "HIGH",
          complexity_reasoning: "Single linear loop over items.",
          statistics: {
            function_count: 1,
            loop_count: 1,
            for_loop_count: 1,
            while_loop_count: 0,
            conditional_count: 0,
            max_nesting_depth: 1,
            recursion_detected: false,
            recursion_count: 0,
            operation_count: 3,
            comprehension_count: 0,
            imported_modules: [],
          },
          detected_patterns: ["single_loop"],
          optimization_suggestions: [],
          structure: { nodes: [], edges: [] },
          graph: { active_complexity: "O(n)", growth_points: [], disclaimer: "" },
          functions: [],
          loops: [],
          recursion: {},
          analysis_status: "COMPLETE",
        },
      },
    ],
  };
}

describe("ProjectWorkspace", () => {
  beforeEach(() => {
    mockedAnalyzeProject.mockReset();
  });

  afterEach(cleanup);

  it("supports adding, editing, renaming, and removing files and submitting exact ProjectAnalyzeRequest", async () => {
    mockedAnalyzeProject.mockResolvedValueOnce(buildSuccessResponse());

    render(<ProjectWorkspace />);

    // Add a new file
    const pathInput = screen.getByLabelText(/Add relative Python path/i);
    fireEvent.change(pathInput, { target: { value: "pkg/extra.py" } });
    fireEvent.click(screen.getByRole("button", { name: "Add File" }));

    expect(screen.getByRole("button", { name: /Rename pkg\/extra\.py/i })).toBeTruthy();

    // Edit newly added file's source
    fireEvent.change(screen.getByLabelText("Project Python file editor"), {
      target: { value: "def helper(n):\n    return n\n" },
    });

    // Rename pkg/extra.py -> pkg/utils.py
    fireEvent.click(screen.getByRole("button", { name: /Rename pkg\/extra\.py/i }));
    const renameInput = screen.getByLabelText(/Rename file pkg\/extra\.py/i);
    fireEvent.change(renameInput, { target: { value: "pkg/utils.py" } });
    fireEvent.click(screen.getByRole("button", { name: /Save rename for pkg\/extra\.py/i }));

    expect(screen.getByRole("button", { name: /Rename pkg\/utils\.py/i })).toBeTruthy();

    // Remove pkg/utils.py
    fireEvent.click(screen.getByRole("button", { name: /Remove pkg\/utils\.py/i }));
    expect(screen.queryByRole("button", { name: /Rename pkg\/utils\.py/i })).toBeNull();

    // Select entrypoint and target syntax version
    fireEvent.change(screen.getByLabelText("Project Title"), {
      target: { value: "Custom Workbench Project" },
    });
    fireEvent.change(screen.getByLabelText("Entrypoint Module"), {
      target: { value: "app.py" },
    });
    fireEvent.change(screen.getByLabelText("Target Python Syntax"), {
      target: { value: "3.11" },
    });

    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));

    await waitFor(() => expect(mockedAnalyzeProject).toHaveBeenCalledTimes(1));
    const sentPayload = mockedAnalyzeProject.mock.calls[0][0];
    expect(sentPayload.schema_version).toBe("1.0.0");
    expect(sentPayload.title).toBe("Custom Workbench Project");
    expect(sentPayload.entrypoint).toBe("app.py");
    expect(sentPayload.target_python_version).toBe("3.11");
    expect(sentPayload.files.map((f) => f.path)).toEqual([
      "pkg/__init__.py",
      "pkg/helpers.py",
      "app.py",
    ]);

    // Renders project-level results, circular imports, limitations, edges, and per-module summaries
    const dashboard = await screen.findByTestId("project-analysis-dashboard");
    expect(dashboard.textContent).toContain("Project-Level Summary: Data Pipeline Package");
    expect(dashboard.textContent).toContain("not executed or imported");
    expect(dashboard.textContent).toContain("a → b → a");
    expect(dashboard.textContent).toContain("Circular local imports detected: a -> b.");
    expect(dashboard.textContent).toContain("wildcard_import_ambiguous");
    expect(dashboard.textContent).toContain("Per-Module Analysis Results (2)");

    // Switch module tab via keyboard navigation (accessible tablist)
    const tablist = screen.getByRole("tablist", { name: "Analyzed project modules" });
    const tabs = within(tablist).getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(tabs[0], { key: "ArrowRight" });
    expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tabpanel").textContent).toContain("Single linear loop over items.");
  });

  it("rejects invalid, traversal, duplicate, and colliding paths with accessible error states", () => {
    render(<ProjectWorkspace />);

    const pathInput = screen.getByLabelText(/Add relative Python path/i);
    const addBtn = screen.getByRole("button", { name: "Add File" });

    // Path traversal
    fireEvent.change(pathInput, { target: { value: "../escape.py" } });
    fireEvent.click(addBtn);
    expect(pathInput.getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByText(/Unsafe or non-canonical relative path/i)).toBeTruthy();

    // Duplicate path
    fireEvent.change(pathInput, { target: { value: "app.py" } });
    fireEvent.click(addBtn);
    expect(screen.getByText(/Duplicate file path 'app\.py'/i)).toBeTruthy();

    // Module collision (pkg.py collides with pkg/__init__.py)
    fireEvent.change(pathInput, { target: { value: "pkg.py" } });
    fireEvent.click(addBtn);
    expect(screen.getByText(/Module name 'pkg' collides with existing file 'pkg\/__init__\.py'/i)).toBeTruthy();

    expect(mockedAnalyzeProject).not.toHaveBeenCalled();
  });

  it("prevents submitting an empty project and enforces file/byte limits", async () => {
    render(<ProjectWorkspace />);

    // Clear all files -> empty project
    fireEvent.click(screen.getByRole("button", { name: "Clear All" }));
    expect(screen.getByText(/Add at least one Python file before running project analysis/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));
    expect(mockedAnalyzeProject).not.toHaveBeenCalled();
    const alerts = screen.getAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(document.activeElement).toBe(alerts[0]);

    // Add a file exceeding MAX_PROJECT_TOTAL_BYTES
    const pathInput = screen.getByLabelText(/Add relative Python path/i);
    fireEvent.change(pathInput, { target: { value: "huge.py" } });
    fireEvent.click(screen.getByRole("button", { name: "Add File" }));
    fireEvent.change(screen.getByLabelText("Project Python file editor"), {
      target: { value: "x".repeat(MAX_PROJECT_TOTAL_BYTES + 10) },
    });

    expect(screen.getByText(/exceeds maximum allowed limit/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));
    expect(mockedAnalyzeProject).not.toHaveBeenCalled();
    const byteAlerts = screen.getAllByRole("alert");
    expect(byteAlerts).toHaveLength(1);
    expect(document.activeElement).toBe(byteAlerts[0]);
  });

  it("blocks adding a 51st file when MAX_PROJECT_FILES is reached", () => {
    const fiftyFiles = Array.from({ length: MAX_PROJECT_FILES }, (_, i) => ({
      id: `f-${i}`,
      path: `mod_${i}.py`,
      code: "x = 1\n",
    }));
    render(<ProjectWorkspace initialFiles={fiftyFiles} />);

    const pathInput = screen.getByLabelText(/Add relative Python path/i);
    fireEvent.change(pathInput, { target: { value: "mod_extra.py" } });
    fireEvent.click(screen.getByRole("button", { name: "Add File" }));
    expect(screen.getByText(/Maximum project file limit \(50 files\) reached/i)).toBeTruthy();
  });

  it("displays API failures and backend resource-limit errors clearly and tracks stale state", async () => {
    // 1. API error (e.g. backend 422 or 413)
    mockedAnalyzeProject.mockRejectedValueOnce(
      new Error("Total project source size exceeds maximum allowed limit (500000 bytes).")
    );

    render(<ProjectWorkspace />);
    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("500000 bytes");

    // 2. Backend success: false (e.g. AST node limit exceeded)
    mockedAnalyzeProject.mockResolvedValueOnce({
      schema_version: "1.0.0",
      success: false,
      title: "Data Pipeline Package",
      file_count: 3,
      total_bytes: 100,
      total_ast_nodes: 50001,
      time_complexity: "N/A",
      space_complexity: "N/A",
      confidence: "LOW",
      analysis_status: "UNSUPPORTED",
      circular_imports: [],
      cross_module_edges: [],
      unresolved_calls: [],
      modules: [],
      limitations: ["Total project AST node count (50001) exceeded limit (50000)."],
      error: {
        line: 1,
        column: 1,
        message: "Total project AST node count exceeded limit (50000 nodes).",
      },
    });

    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));
    const astAlert = await screen.findByRole("alert");
    expect(astAlert.textContent).toContain("50000 nodes");

    // 3. Success followed by edit marks project results stale
    mockedAnalyzeProject.mockResolvedValueOnce(buildSuccessResponse());
    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));
    await screen.findByTestId("project-analysis-dashboard");

    fireEvent.change(screen.getByLabelText("Project Python file editor"), {
      target: { value: "# changed after analysis\n" },
    });
    expect(screen.getByTestId("project-stale-notice")).toBeTruthy();
    expect(screen.getByTestId("project-analysis-dashboard").getAttribute("data-stale")).toBe("true");
  });

  it("exposes accessible table semantics and form labels", async () => {
    mockedAnalyzeProject.mockResolvedValueOnce(buildSuccessResponse());

    render(<ProjectWorkspace />);
    fireEvent.click(screen.getByRole("button", { name: /Analyze Project/i }));

    await screen.findByTestId("project-analysis-dashboard");

    const edgesTable = screen.getByRole("table", { name: /Cross-Module Call Edges/i });
    expect(edgesTable).toBeTruthy();
    const headers = within(edgesTable).getAllByRole("columnheader");
    expect(headers.map((h) => h.textContent)).toEqual([
      "Caller",
      "Callee",
      "Line",
      "Kind",
      "Notes",
    ]);
  });
});
