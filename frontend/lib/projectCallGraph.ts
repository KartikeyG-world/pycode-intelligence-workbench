import { normalizeCallGraph } from "./callGraphUtils";import type { ProjectAnalyzeResponse } from "@/types/projectAnalysis";

export type ProjectEdgeKind = "local" | "cross_module" | "unresolved";
export type ProjectEdgeStatus = "resolved" | "unresolved" | "ambiguous";

export interface ProjectGraphNode {
  id: string;
  module: string;
  name: string;
  qualifiedName: string;
  filename: string | null;
  line: number | null;
  isRecursive: boolean;
}

export interface ProjectGraphEdge {
  id: string;
  sourceId: string;
  targetId: string | null;
  targetLabel: string;
  kind: ProjectEdgeKind;
  status: ProjectEdgeStatus;
  line: number | null;
  reason: string | null;
  provenance: string;
}

export interface ProjectCallGraph {
  nodes: ProjectGraphNode[];
  edges: ProjectGraphEdge[];
  circularImports: string[][];
  recursiveComponents: string[][];
}

export interface ProjectGraphFilters {
  query?: string;
  module?: string;
  kind?: ProjectEdgeKind | "all";
  status?: ProjectEdgeStatus | "all";
}

const nodeId = (module: string, qualifiedName: string) => `${module}::${qualifiedName}`;
const shortName = (qualifiedName: string) => qualifiedName.split(".").at(-1) ?? qualifiedName;
const statusFor = (reason: string | null): ProjectEdgeStatus =>
  reason && /ambigu|multiple candidates/i.test(reason) ? "ambiguous" : "unresolved";

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}
function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Build one qualified graph from local call sites and project level edges. */
export function buildProjectCallGraph(data: ProjectAnalyzeResponse): ProjectCallGraph {
  const nodes = new Map<string, ProjectGraphNode>();
  const edges: ProjectGraphEdge[] = [];
  const ensureNode = (module: string, qualifiedName: string, filename: string | null = null, line: number | null = null) => {
    const id = nodeId(module, qualifiedName);
    const existing = nodes.get(id);
    if (existing) {
      existing.filename ??= filename;
      existing.line ??= line;
      return existing;
    }
    const node: ProjectGraphNode = { id, module, name: shortName(qualifiedName), qualifiedName, filename, line, isRecursive: false };
    nodes.set(id, node);
    return node;
  };

  for (const summary of data.modules ?? []) {
    const graph = normalizeCallGraph(summary.analysis?.call_graph);
    if (!graph) continue;
    const byFunctionId = new Map<string, ProjectGraphNode>();
    for (const fn of graph.functions ?? []) {
      const node = ensureNode(summary.module_name, fn.qualified_name || fn.name, summary.filename, fn.lineno ?? null);
      node.isRecursive = Boolean(fn.is_recursive);
      byFunctionId.set(fn.func_id, node);
    }
    for (const site of graph.call_sites ?? []) {
      if (!site.is_resolved || !site.callee_id) continue;
      const source = byFunctionId.get(site.caller_id);
      const target = byFunctionId.get(site.callee_id);
      if (!source || !target) continue;
      edges.push({
        id: `local:${source.id}->${target.id}:${site.lineno}`,
        sourceId: source.id,
        targetId: target.id,
        targetLabel: target.id,
        kind: "local",
        status: "resolved",
        line: site.lineno,
        reason: null,
        provenance: "Module call site",
      });
    }
  }

  for (const edge of data.cross_module_edges ?? []) {
    const source = ensureNode(edge.caller_module, edge.caller_name);
    const targetLabel = edge.callee_module ? nodeId(edge.callee_module, edge.callee_name) : edge.callee_name;
    const target = edge.is_resolved && edge.callee_module ? ensureNode(edge.callee_module, edge.callee_name) : null;
    edges.push({
      id: `cross:${source.id}->${targetLabel}:${edge.line_number}`,
      sourceId: source.id,
      targetId: target?.id ?? null,
      targetLabel,
      kind: edge.is_resolved ? "cross_module" : "unresolved",
      status: edge.is_resolved ? "resolved" : statusFor(edge.unresolved_reason),
      line: edge.line_number,
      reason: edge.unresolved_reason,
      provenance: edge.resolution || "Project cross module edge",
    });
  }

  const seenUnresolved = new Set(edges.filter((e) => e.status !== "resolved").map((e) => `${e.sourceId}|${e.targetLabel}|${e.line ?? ""}`));
  for (const call of data.unresolved_calls ?? []) {
    const callerModule = text(call.caller_module) ?? text(call.module) ?? "unknown";
    const callerName = text(call.caller_name) ?? text(call.caller) ?? "unknown";
    const calleeName = text(call.callee_name) ?? text(call.callee) ?? "unknown";
    const calleeModule = text(call.callee_module);
    const line = number(call.line_number) ?? number(call.lineno) ?? number(call.line);
    const source = ensureNode(callerModule, callerName);
    const targetLabel = calleeModule ? nodeId(calleeModule, calleeName) : calleeName;
    const key = `${source.id}|${targetLabel}|${line ?? ""}`;
    if (seenUnresolved.has(key)) continue;
    const reason = text(call.unresolved_reason) ?? text(call.reason);
    edges.push({
      id: `unresolved:${key}`,
      sourceId: source.id,
      targetId: null,
      targetLabel,
      kind: "unresolved",
      status: statusFor(reason),
      line,
      reason,
      provenance: "Project unresolved call",
    });
  }

  const recursiveComponents = findRecursiveComponents(Array.from(nodes.keys()), edges);
  const recursiveIds = new Set(recursiveComponents.flat());
  for (const node of nodes.values()) node.isRecursive ||= recursiveIds.has(node.id);
  return {
    nodes: Array.from(nodes.values()).sort((a, b) => a.id.localeCompare(b.id)),
    edges,
    circularImports: data.circular_imports ?? [],
    recursiveComponents,
  };
}

/** Tarjan SCC over confirmed edges only, so guesses never create recursion. */
export function findRecursiveComponents(nodeIds: string[], edges: ProjectGraphEdge[]): string[][] {
  const adjacency = new Map(nodeIds.map((id) => [id, [] as string[]]));
  const selfLoops = new Set<string>();
  for (const edge of edges) {
    if (!edge.targetId || edge.status !== "resolved") continue;
    adjacency.get(edge.sourceId)?.push(edge.targetId);
    if (edge.sourceId === edge.targetId) selfLoops.add(edge.sourceId);
  }
  let index = 0;
  const indices = new Map<string, number>();
  const low = new Map<string, number>();
  const stack: string[] = [];
  const onStack = new Set<string>();
  const components: string[][] = [];
  const visit = (id: string) => {
    indices.set(id, index);
    low.set(id, index);
    index += 1;
    stack.push(id);
    onStack.add(id);
    for (const next of adjacency.get(id) ?? []) {
      if (!indices.has(next)) {
        visit(next);
        low.set(id, Math.min(low.get(id)!, low.get(next)!));
      } else if (onStack.has(next)) {
        low.set(id, Math.min(low.get(id)!, indices.get(next)!));
      }
    }
    if (low.get(id) !== indices.get(id)) return;
    const component: string[] = [];
    let member = "";
    do {
      member = stack.pop()!;
      onStack.delete(member);
      component.push(member);
    } while (member !== id);
    if (component.length > 1 || selfLoops.has(id)) components.push(component.sort());
  };
  for (const id of nodeIds) if (!indices.has(id)) visit(id);
  return components.sort((a, b) => a.join().localeCompare(b.join()));
}

export function filterProjectGraph(graph: ProjectCallGraph, filters: ProjectGraphFilters): ProjectCallGraph {
  const query = filters.query?.trim().toLowerCase() ?? "";
  const nodeById = new Map(graph.nodes.map((node) => [node.id, node]));
  const matchesNode = (node: ProjectGraphNode | undefined) =>
    Boolean(node) &&
    (!filters.module || filters.module === "all" || node!.module === filters.module) &&
    (!query || `${node!.id} ${node!.filename ?? ""}`.toLowerCase().includes(query));
  const edges = graph.edges.filter((edge) => {
    if (filters.kind && filters.kind !== "all" && edge.kind !== filters.kind) return false;
    if (filters.status && filters.status !== "all" && edge.status !== filters.status) return false;
    if (filters.module && filters.module !== "all") {
      const source = nodeById.get(edge.sourceId);
      const target = edge.targetId ? nodeById.get(edge.targetId) : undefined;
      if (source?.module !== filters.module && target?.module !== filters.module) return false;
    }
    if (query && !`${edge.sourceId} ${edge.targetLabel} ${edge.reason ?? ""}`.toLowerCase().includes(query)) return false;
    return true;
  });
  const visible = new Set<string>();
  for (const edge of edges) {
    visible.add(edge.sourceId);
    if (edge.targetId) visible.add(edge.targetId);
  }
  const nodes = graph.nodes.filter((node) => visible.has(node.id) || (!edges.length && matchesNode(node)));
  return { ...graph, nodes, edges };
}
