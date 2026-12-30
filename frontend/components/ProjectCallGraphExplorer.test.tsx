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
  caller_id, callee_id, callee_name: callee_id, lineno, is_resolved: true,
  is_recursive_call: false, in_loop: false, loop_depth: 0,
});

const project: ProjectAnalyzeResponse = {
  success: true, entrypoint: "main.py", module_count: 3, function_count: 4, class_count: 0,
  time_complexity: "O(n)", space_complexity: "O(1)", confidence: "high",
  analysis_status: "PARTIAL", circular_imports: [["alpha", "beta", "alpha"]],
  cross_module_edges: [
    { caller_module: "alpha", caller_name: "run", callee_module: "beta", callee_name: "run", line_number: 8, is_resolved: true, resolution: "import", unresolved_reason: null },
    { caller_module: "beta", caller_name: "run", callee_module: "alpha", callee_name: "run", line_number: 9, is_resolved: true, resolution: "import", unresolved_reason: null },
    { caller_module: "alpha", caller_name: "run", callee_module: null, callee_name: "helper", line_number: 10, is_resolved: false, resolution: "unresolved", unresolved_reason: "Ambiguous: multiple candidates" },
  ],
  unresolved_calls: [{ caller_module: "gamma", caller_name: "start", callee_name: "missing", line_number: 4, reason: "No matching function" }],
  modules: [
    { module_id: "alpha", module_name: "alpha", filename: "alpha.py", is_entrypoint: true, limitations: [], analysis: analysis([fn("a1", "run", 3), fn("a2", "helper", 12)], [site("a1", "a2", 5)]) },
    { module_id: "beta", module_name: "beta", filename: "beta.py", is_entrypoint: false, limitations: [], analysis: analysis([fn("b1", "run", 2), fn("b2", "helper", 14)], []) },
    { module_id: "gamma", module_name: "gamma", filename: "gamma.py", is_entrypoint: false, limitations: [], analysis: analysis([fn("g1", "start", 1)], []) },
  ],
  limitations: [],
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
