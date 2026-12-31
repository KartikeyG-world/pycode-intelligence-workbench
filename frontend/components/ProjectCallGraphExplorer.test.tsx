import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import ProjectCallGraphExplorer from "./ProjectCallGraphExplorer";
import { buildProjectCallGraph, filterProjectGraph } from "@/lib/projectCallGraph";
import type { AnalyzeResponse } from "@/types/analysis";
import type { ProjectAnalyzeResponse } from "@/types/projectAnalysis";

function analysis(functions: object[], callSites: object[]): AnalyzeResponse {
  return { call_graph: { functions, call_sites: callSites } } as unknown as AnalyzeResponse;
}
const fn = (func_id: string, name: string, lineno: number) => ({
  func_id, name, qualified_name: name, lineno, end_lineno: lineno + 2,
  is_recursive: false, complexity: "O(1)", parameters: [], decorators: [],
});
const site = (caller_id: string, callee_id: string, lineno: number) => ({
  caller_id, callee_id, callee_name: callee_id, lineno, col_offset: 0, is_resolved: true,
  is_recursive_call: false, in_loop: false, loop_depth: 0,
});

const project: ProjectAnalyzeResponse = {
  schema_version: "1", title: "Project", success: true, file_count: 3, total_bytes: 100, total_ast_nodes: 20,
  time_complexity: "O(n)", space_complexity: "O(1)", confidence: "high",
  analysis_status: "PARTIAL", circular_imports: [["alpha", "beta", "alpha"]],
  cross_module_edges: [
    { caller_module: "alpha", caller_id: "run", caller_qualified_name: "run", callee_module: "beta", callee_id: "run", callee_name: "run", lineno: 8, col_offset: 0, is_resolved: true, resolution_kind: "import", unresolved_reason: null },
    { caller_module: "beta", caller_id: "run", caller_qualified_name: "run", callee_module: "alpha", callee_id: "run", callee_name: "run", lineno: 9, col_offset: 0, is_resolved: true, resolution_kind: "import", unresolved_reason: null },
    { caller_module: "alpha", caller_id: "run", caller_qualified_name: "run", callee_module: null, callee_id: null, callee_name: "helper", lineno: 10, col_offset: 0, is_resolved: false, resolution_kind: "unresolved", unresolved_reason: "Ambiguous: multiple candidates" },
  ],
  unresolved_calls: [{ module: "gamma", caller_id: "start", callee_name: "missing", line: 4, resolution_kind: "unresolved", reason: "No matching function" }],
  modules: [
    { path: "alpha.py", module_name: "alpha", is_package: false, imported_local_modules: ["beta"], imported_external_modules: [], unresolved_imports: [], analysis: analysis([fn("a1", "run", 3), fn("a2", "helper", 12)], [site("a1", "a2", 5)]) },
    { path: "beta.py", module_name: "beta", is_package: false, imported_local_modules: ["alpha"], imported_external_modules: [], unresolved_imports: [], analysis: analysis([fn("b1", "run", 2), fn("b2", "helper", 14)], []) },
    { path: "gamma.py", module_name: "gamma", is_package: false, imported_local_modules: [], imported_external_modules: [], unresolved_imports: [], analysis: analysis([fn("g1", "start", 1)], []) },
  ],
  limitations: [], provenance: {}, error: null,
};

describe("project call graph", () => {
  it("keeps duplicate names qualified and separates local and cross module calls", () => {
    const graph = buildProjectCallGraph(project);
    expect(graph.nodes.map((node) => node.id)).toContain("alpha::run");
    expect(graph.nodes.map((node) => node.id)).toContain("beta::run");
    expect(new Set(graph.nodes.map((node) => node.id)).size).toBe(graph.nodes.length);
    expect(graph.edges.filter((edge) => edge.kind === "local")).toHaveLength(1);
    expect(graph.edges.filter((edge) => edge.kind === "cross_module")).toHaveLength(2);
  });

  it("keeps circular imports apart from recursive call components", () => {
    const graph = buildProjectCallGraph(project);
    expect(graph.circularImports).toEqual([["alpha", "beta", "alpha"]]);
    expect(graph.recursiveComponents).toEqual([["alpha::run", "beta::run"]]);
  });

  it("never confirms an ambiguous or unresolved target", () => {
    const graph = buildProjectCallGraph(project);
    const ambiguous = graph.edges.find((edge) => edge.status === "ambiguous");
    const unresolved = graph.edges.find((edge) => edge.targetLabel === "missing");
    expect(ambiguous?.targetId).toBeNull();
    expect(unresolved?.targetId).toBeNull();
    expect(filterProjectGraph(graph, { status: "ambiguous" }).edges).toHaveLength(1);
    expect(filterProjectGraph(graph, { module: "beta", kind: "cross_module" }).edges).toHaveLength(2);
    expect(filterProjectGraph(graph, { query: "gamma::start" }).nodes.map((node) => node.id)).toEqual(["gamma::start"]);
  });

  it("renders filters, keyboard reachable functions and separate cycle panels", () => {
    render(<ProjectCallGraphExplorer data={project} />);
    expect(screen.getByLabelText("Search functions")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Circular imports" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Recursive call components" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /alpha::run/ }));
    expect(screen.getByText("alpha.py:3")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Resolution"), { target: { value: "ambiguous" } });
    expect(screen.getByText("Ambiguous: multiple candidates")).toBeTruthy();
  });
});
