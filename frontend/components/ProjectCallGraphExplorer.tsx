"use client";

import { useMemo, useState } from "react";
import {
  buildProjectCallGraph,
  filterProjectGraph,
  type ProjectEdgeKind,
  type ProjectEdgeStatus,
} from "@/lib/projectCallGraph";
import type { ProjectAnalyzeResponse } from "@/types/projectAnalysis";

const edgeLabel: Record<ProjectEdgeKind, string> = {
  local: "Local",
  cross_module: "Cross module",
  unresolved: "Unresolved",
};
const edgeClass: Record<ProjectEdgeKind, string> = {
  local: "stroke-sky-500",
  cross_module: "stroke-emerald-500",
  unresolved: "stroke-amber-500",
};

/** Project wide call graph with module grouping and an accessible edge list. */
export default function ProjectCallGraphExplorer({ data }: { data: ProjectAnalyzeResponse }) {
  const graph = useMemo(() => buildProjectCallGraph(data), [data]);
  const modules = useMemo(() => Array.from(new Set(graph.nodes.map((node) => node.module))).sort(), [graph]);
  const [query, setQuery] = useState("");
  const [module, setModule] = useState("all");
  const [kind, setKind] = useState<ProjectEdgeKind | "all">("all");
  const [status, setStatus] = useState<ProjectEdgeStatus | "all">("all");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const filtered = useMemo(
    () => filterProjectGraph(graph, { query, module, kind, status }),
    [graph, query, module, kind, status],
  );
  const selected = graph.nodes.find((node) => node.id === selectedId) ?? null;
  const incoming = selected ? graph.edges.filter((edge) => edge.targetId === selected.id) : [];
  const outgoing = selected ? graph.edges.filter((edge) => edge.sourceId === selected.id) : [];
  const positions = useMemo(() => {
    const byModule = new Map<string, typeof filtered.nodes>();
    for (const node of filtered.nodes) byModule.set(node.module, [...(byModule.get(node.module) ?? []), node]);
    const result = new Map<string, { x: number; y: number }>();
    Array.from(byModule.entries()).sort(([a], [b]) => a.localeCompare(b)).forEach(([, nodes], column) => {
      nodes.forEach((node, row) => result.set(node.id, { x: 130 + column * 260, y: 70 + row * 92 }));
    });
    return result;
  }, [filtered]);
  const width = Math.max(640, modules.length * 260 + 80);
  const height = Math.max(320, Math.max(0, ...Array.from(positions.values()).map((point) => point.y)) + 80);
  const inputClass = "min-w-0 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100";

  return (
    <section aria-label="Project call graph explorer" className="space-y-5 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-950 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold text-slate-950 dark:text-white">Project call graph</h2>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            {filtered.nodes.length} functions and {filtered.edges.length} calls shown. Names stay qualified by module.
          </p>
        </div>
        <ul aria-label="Edge legend" className="flex flex-wrap gap-3 text-xs text-slate-700 dark:text-slate-300">
          {(Object.keys(edgeLabel) as ProjectEdgeKind[]).map((item) => (
            <li key={item} className="flex items-center gap-2">
              <span aria-hidden="true" className={`inline-block h-0.5 w-7 ${item === "local" ? "bg-sky-500" : item === "cross_module" ? "bg-emerald-500" : "bg-amber-500"}`} />
              {edgeLabel[item]}
            </li>
          ))}
        </ul>
      </header>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <label className="grid gap-1 text-sm font-medium text-slate-700 dark:text-slate-300">Search functions<input className={inputClass} value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Module or function" /></label>
        <label className="grid gap-1 text-sm font-medium text-slate-700 dark:text-slate-300">Module<select className={inputClass} value={module} onChange={(event) => setModule(event.target.value)}><option value="all">All modules</option>{modules.map((item) => <option key={item} value={item}>{item}</option>)}</select></label>
        <label className="grid gap-1 text-sm font-medium text-slate-700 dark:text-slate-300">Call type<select className={inputClass} value={kind} onChange={(event) => setKind(event.target.value as ProjectEdgeKind | "all")}><option value="all">All call types</option><option value="local">Local</option><option value="cross_module">Cross module</option><option value="unresolved">Unresolved</option></select></label>
        <label className="grid gap-1 text-sm font-medium text-slate-700 dark:text-slate-300">Resolution<select className={inputClass} value={status} onChange={(event) => setStatus(event.target.value as ProjectEdgeStatus | "all")}><option value="all">All resolutions</option><option value="resolved">Resolved</option><option value="unresolved">Unresolved</option><option value="ambiguous">Ambiguous</option></select></label>
      </div>
      {filtered.nodes.length === 0 ? (
        <p className="rounded-lg bg-slate-50 p-4 text-sm text-slate-700 dark:bg-slate-900 dark:text-slate-300">No calls match these filters. Clear a filter to bring the wider graph back.</p>
      ) : (
        <div className="overflow-auto rounded-lg border border-slate-200 dark:border-slate-800">
          <svg role="img" aria-label="Grouped project call graph" viewBox={`0 0 ${width} ${height}`} className="block min-w-[640px] bg-slate-50 dark:bg-slate-900" style={{ width, height }}>
            <defs><marker id="project-call-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" className="fill-slate-500" /></marker></defs>
            {filtered.edges.map((edge) => {
              const from = positions.get(edge.sourceId);
              const to = edge.targetId ? positions.get(edge.targetId) : undefined;
              if (!from) return null;
              const end = to ?? { x: from.x + 150, y: from.y + 34 };
              return <line key={edge.id} x1={from.x + 72} y1={from.y} x2={end.x - 72} y2={end.y} strokeWidth="2" strokeDasharray={edge.status === "resolved" ? undefined : "6 5"} markerEnd="url(#project-call-arrow)" className={edgeClass[edge.kind]}><title>{`${edge.sourceId} calls ${edge.targetLabel} (${edge.status})`}</title></line>;
            })}
            {filtered.nodes.map((node) => {
              const point = positions.get(node.id)!;
              const active = node.id === selectedId;
              return (
                <g key={node.id} transform={`translate(${point.x - 72} ${point.y - 28})`}>
                  <rect width="144" height="56" rx="10" className={active ? "fill-sky-100 stroke-sky-600 dark:fill-sky-950" : "fill-white stroke-slate-300 dark:fill-slate-950 dark:stroke-slate-700"} strokeWidth="2" />
                  <text x="72" y="23" textAnchor="middle" className="fill-slate-950 text-[13px] font-semibold dark:fill-white">{node.name}</text>
                  <text x="72" y="41" textAnchor="middle" className="fill-slate-500 text-[11px]">{node.module}{node.isRecursive ? " · recursive" : ""}</text>
                </g>
              );
            })}
          </svg>
        </div>
      )}
      <div className="grid gap-5 lg:grid-cols-[minmax(0,2fr)_minmax(260px,1fr)]">
        <div className="min-w-0">
          <h3 className="font-semibold text-slate-950 dark:text-white">Functions</h3>
          <ul className="mt-3 flex flex-wrap gap-2">
            {filtered.nodes.map((node) => (
              <li key={node.id}><button type="button" onClick={() => setSelectedId(node.id)} aria-pressed={node.id === selectedId} className="rounded-full border border-slate-300 px-3 py-1.5 text-sm text-slate-800 hover:border-sky-500 focus:outline-none focus:ring-2 focus:ring-sky-500 dark:border-slate-700 dark:text-slate-200">{node.id}{node.isRecursive ? " · recursive" : ""}</button></li>
            ))}
          </ul>
          <div className="mt-5 overflow-x-auto">
            <table className="w-full min-w-[620px] text-left text-sm">
              <caption className="pb-2 text-left font-semibold text-slate-950 dark:text-white">Call edges</caption>
              <thead><tr className="border-b border-slate-200 text-slate-500 dark:border-slate-800"><th className="py-2 pr-3">Caller</th><th className="py-2 pr-3">Callee</th><th className="py-2 pr-3">Type</th><th className="py-2 pr-3">Status</th><th className="py-2">Line</th></tr></thead>
              <tbody>{filtered.edges.map((edge) => <tr key={edge.id} className="border-b border-slate-100 align-top dark:border-slate-900"><td className="py-2 pr-3 break-all">{edge.sourceId}</td><td className="py-2 pr-3 break-all">{edge.targetLabel}{edge.reason ? <span className="block text-xs text-amber-700 dark:text-amber-400">{edge.reason}</span> : null}</td><td className="py-2 pr-3">{edgeLabel[edge.kind]}</td><td className="py-2 pr-3 capitalize">{edge.status}</td><td className="py-2">{edge.line ?? "Unknown"}</td></tr>)}</tbody>
            </table>
          </div>
        </div>
        <aside aria-label="Selected function" className="space-y-5 rounded-lg bg-slate-50 p-4 dark:bg-slate-900">
          {selected ? <div><h3 className="break-all font-semibold text-slate-950 dark:text-white">{selected.id}</h3><dl className="mt-3 space-y-2 text-sm text-slate-700 dark:text-slate-300"><div><dt className="font-medium">File</dt><dd className="break-all">{selected.filename ?? "Not provided"}{selected.line ? `:${selected.line}` : ""}</dd></div><div><dt className="font-medium">Calls</dt><dd>{outgoing.length} outgoing and {incoming.length} incoming</dd></div><div><dt className="font-medium">Recursion</dt><dd>{selected.isRecursive ? "Part of a recursive component" : "No recursive component found"}</dd></div></dl></div> : <p className="text-sm text-slate-700 dark:text-slate-300">Choose a function to inspect its module, file and call counts.</p>}
          <div><h3 className="font-semibold text-slate-950 dark:text-white">Circular imports</h3>{graph.circularImports.length ? <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-slate-700 dark:text-slate-300">{graph.circularImports.map((cycle) => <li key={cycle.join(">")} className="break-all">{cycle.join(" → ")}</li>)}</ul> : <p className="mt-2 text-sm text-slate-600 dark:text-slate-400">None reported.</p>}</div>
          <div><h3 className="font-semibold text-slate-950 dark:text-white">Recursive call components</h3>{graph.recursiveComponents.length ? <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-slate-700 dark:text-slate-300">{graph.recursiveComponents.map((component) => <li key={component.join(",")} className="break-all">{component.join(", ")}</li>)}</ul> : <p className="mt-2 text-sm text-slate-600 dark:text-slate-400">None found in confirmed calls.</p>}</div>
        </aside>
      </div>
    </section>
  );
}
