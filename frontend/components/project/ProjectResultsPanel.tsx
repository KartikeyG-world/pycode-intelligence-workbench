"use client";

import React, { useId, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  FolderGit2,
  GitFork,
  HardDrive,
  History,
  Info,
  Layers,
  Network,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  TrendingUp,
} from "lucide-react";
import { CallGraphExplorer } from "@/components/CallGraphExplorer";
import { ComplexityChart } from "@/components/ComplexityChart";
import { ComplexityOverview } from "@/components/ComplexityOverview";
import { ProvenanceDetails } from "@/components/ProvenanceDetails";
import { ReasoningPanel } from "@/components/ReasoningPanel";
import { StatisticsGrid } from "@/components/StatisticsGrid";
import { StructureFlow } from "@/components/StructureFlow";
import { UnsupportedAnalysis } from "@/components/UnsupportedAnalysis";
import { MetricsOverview } from "@/components/metrics/MetricsOverview";
import { ScopeMetricsTable } from "@/components/metrics/ScopeMetricsTable";
import type {
  ModuleAnalysisSummary,
  ProjectAnalyzeResponse,
  UnresolvedImportRecord,
} from "@/types/analysis";

interface ProjectResultsPanelProps {
  result: ProjectAnalyzeResponse | null;
  isLoading: boolean;
  errorMessage: string | null;
  isStale: boolean;
  onReanalyze: () => void;
}

function formatUnresolvedImport(item: UnresolvedImportRecord): string {
  const target = [item.module, item.symbol].filter(Boolean).join(".");
  const parts = [
    target || "unknown import",
    typeof item.level === "number" && item.level > 0 ? `level ${item.level}` : null,
    typeof item.line === "number" ? `line ${item.line}` : null,
    item.reason || null,
  ].filter(Boolean);
  return parts.join(" · ");
}

function statusBadgeClasses(status: ProjectAnalyzeResponse["analysis_status"]): string {
  switch (status) {
    case "COMPLETE":
      return "bg-emerald-500/15 text-emerald-300 border-emerald-500/30";
    case "PARTIAL":
      return "bg-amber-500/15 text-amber-300 border-amber-500/30";
    case "UNSUPPORTED":
      return "bg-rose-500/15 text-rose-300 border-rose-500/30";
    default:
      return "bg-zinc-800 text-zinc-300 border-zinc-700";
  }
}

export const ProjectResultsPanel: React.FC<ProjectResultsPanelProps> = ({
  result,
  isLoading,
  errorMessage,
  isStale,
  onReanalyze,
}) => {
  const [selectedModulePath, setSelectedModulePath] = useState<string | null>(null);
  const [moduleVisualTab, setModuleVisualTab] = useState<"chart" | "structure" | "call_graph">(
    "chart"
  );
  const [selectedScopeId, setSelectedScopeId] = useState<string | null>(null);

  const summaryHeadingId = useId();
  const modulesHeadingId = useId();
  const baseTabId = useId();

  const modules = useMemo(() => result?.modules ?? [], [result]);
  const selectedModule: ModuleAnalysisSummary | null = useMemo(() => {
    if (modules.length === 0) return null;
    if (selectedModulePath) {
      const match = modules.find((m) => m.path === selectedModulePath);
      if (match) return match;
    }
    return modules[0];
  }, [modules, selectedModulePath]);

  const handleModuleTabKeyDown = (
    event: React.KeyboardEvent<HTMLButtonElement>,
    index: number
  ) => {
    if (modules.length === 0) return;
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") {
      nextIndex = (index + 1) % modules.length;
    } else if (event.key === "ArrowLeft") {
      nextIndex = (index - 1 + modules.length) % modules.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = modules.length - 1;
    }
    if (nextIndex !== null) {
      event.preventDefault();
      const targetMod = modules[nextIndex];
      setSelectedModulePath(targetMod.path);
      setSelectedScopeId(null);
      const nextEl = document.getElementById(`${baseTabId}-tab-${nextIndex}`);
      nextEl?.focus();
    }
  };

  if (isLoading) {
    return (
      <div className="flex-1 min-h-[400px] flex flex-col items-center justify-center bg-zinc-900/40 border border-zinc-800 rounded-xl p-8 text-center">
        <div className="relative mb-4">
          <div className="w-12 h-12 rounded-full border-2 border-emerald-500/20 border-t-emerald-400 animate-spin" />
          <Sparkles
            className="w-5 h-5 text-emerald-400 absolute inset-0 m-auto animate-pulse"
            aria-hidden="true"
          />
        </div>
        <h2 className="text-sm font-semibold text-zinc-200 mb-1">
          Analyzing Multi-File Python Project
        </h2>
        <p className="text-xs text-zinc-400 max-w-sm">
          Parsing module ASTs safely without executing code, resolving local imports, detecting
          circular dependencies, and composing cross-module complexity bounds...
        </p>
      </div>
    );
  }

  return (
    <div className="flex flex-col space-y-5">
      {/* Error / Resource-Limit Banner */}
      {errorMessage && (
        <div
          role="alert"
          className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-200 text-xs flex items-start gap-3 shadow-lg"
        >
          <AlertTriangle className="w-5 h-5 text-rose-400 shrink-0 mt-0.5" aria-hidden="true" />
          <div className="space-y-1.5">
            <div className="font-semibold text-rose-100">
              {result?.error ? "Project Static Analysis Error" : "Project Analysis Request Failed"}
            </div>
            <p className="font-mono break-words">{errorMessage}</p>
            {result?.error?.snippet && (
              <div className="p-2 rounded bg-black/40 border border-rose-500/20 font-mono text-[11px] text-zinc-300">
                Line {result.error.line}: {result.error.snippet}
              </div>
            )}
            {result && !result.success && result.limitations.length > 0 && (
              <ul className="list-disc pl-4 space-y-0.5 text-rose-200/90">
                {result.limitations.map((lim, idx) => (
                  <li key={idx}>{lim}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}

      {/* Empty State */}
      {!result && !errorMessage && (
        <div className="flex-1 min-h-[460px] flex flex-col items-center justify-center bg-zinc-900/40 border border-zinc-800 rounded-xl p-8 text-center">
          <div className="w-14 h-14 rounded-2xl bg-zinc-800/80 border border-zinc-700/60 flex items-center justify-center text-zinc-400 mb-4 shadow-inner">
            <FolderGit2 className="w-7 h-7 text-emerald-400" aria-hidden="true" />
          </div>
          <h2 className="text-base font-semibold text-zinc-200 mb-1">
            Multi-File Static Project Workspace
          </h2>
          <p className="text-xs text-zinc-400 max-w-md leading-relaxed mb-6">
            Add or edit relative Python modules, optionally choose an entrypoint and target syntax
            version, then click <span className="text-emerald-400 font-medium">Analyze Project</span>{" "}
            to inspect project-level bounds, cross-module calls, and per-module summaries.
          </p>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 w-full max-w-lg text-left">
            <div className="p-3 rounded-lg bg-zinc-950/60 border border-zinc-800/80">
              <div className="text-[11px] font-semibold text-zinc-300">Zero Execution</div>
              <div className="text-[10px] text-zinc-500 mt-0.5">
                Submitted modules are never imported or executed
              </div>
            </div>
            <div className="p-3 rounded-lg bg-zinc-950/60 border border-zinc-800/80">
              <div className="text-[11px] font-semibold text-zinc-300">Bounded Payload</div>
              <div className="text-[10px] text-zinc-500 mt-0.5">
                Up to 50 files, 500 KB source, 50,000 AST nodes
              </div>
            </div>
            <div className="p-3 rounded-lg bg-zinc-950/60 border border-zinc-800/80">
              <div className="text-[11px] font-semibold text-zinc-300">Explicit Unresolved</div>
              <div className="text-[10px] text-zinc-500 mt-0.5">
                Circular imports & unresolved calls reported explicitly
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Stale Notice */}
      {result && isStale && (
        <div
          role="status"
          aria-live="polite"
          data-testid="project-stale-notice"
          className="sticky top-16 z-30 p-3.5 rounded-xl bg-zinc-950/95 backdrop-blur-md border border-amber-500/50 text-amber-200 text-xs flex flex-col sm:flex-row sm:items-center gap-3 shadow-lg shadow-black/40"
        >
          <div className="flex items-start gap-3 flex-1">
            <History className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" aria-hidden="true" />
            <div className="space-y-0.5">
              <div className="font-semibold text-amber-100">
                Project results are from a previous workspace state
              </div>
              <p className="text-amber-200/90">
                Files or project settings changed after this analysis ran. Re-run Project Analysis to
                refresh project and module summaries.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onReanalyze}
            className="shrink-0 inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-amber-500/15 border border-amber-500/40 text-amber-100 font-medium hover:bg-amber-500/25 transition"
          >
            <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Re-run Project Analysis</span>
          </button>
        </div>
      )}

      {/* Successful Project Analysis Results */}
      {result && result.success && (
        <div
          data-testid="project-analysis-dashboard"
          data-stale={isStale ? "true" : undefined}
          className={`space-y-5 transition-opacity ${isStale ? "opacity-65" : ""}`}
        >
          {/* Project-Level Summary */}
          <section
            aria-labelledby={summaryHeadingId}
            className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4 space-y-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 id={summaryHeadingId} className="text-sm font-semibold text-zinc-100">
                  Project-Level Summary: {result.title}
                </h2>
                <p className="text-[11px] text-zinc-400">
                  Static AST-only analysis (submitted code was not executed or imported).
                </p>
              </div>
              <div className="flex items-center gap-2">
                <span
                  className={`text-[11px] font-mono font-semibold px-2.5 py-0.5 rounded-full border ${statusBadgeClasses(
                    result.analysis_status
                  )}`}
                >
                  {result.analysis_status}
                </span>
                <span className="text-[11px] font-mono px-2.5 py-0.5 rounded-full border border-zinc-700 bg-zinc-800 text-zinc-200">
                  Confidence: {result.confidence}
                </span>
              </div>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div className="p-3.5 rounded-xl border border-zinc-800 bg-zinc-950/70 space-y-1">
                <div className="flex items-center gap-2 text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">
                  <Clock className="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
                  <span>Project Time Complexity</span>
                </div>
                <div className="text-lg font-mono font-bold text-white break-words">
                  {result.time_complexity}
                </div>
              </div>

              <div className="p-3.5 rounded-xl border border-zinc-800 bg-zinc-950/70 space-y-1">
                <div className="flex items-center gap-2 text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">
                  <HardDrive className="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
                  <span>Project Space Complexity</span>
                </div>
                <div className="text-lg font-mono font-bold text-white break-words">
                  {result.space_complexity}
                </div>
              </div>

              <div className="p-3.5 rounded-xl border border-zinc-800 bg-zinc-950/70 space-y-1">
                <div className="flex items-center gap-2 text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">
                  <ShieldCheck className="w-3.5 h-3.5 text-indigo-400" aria-hidden="true" />
                  <span>Static Scope & Totals</span>
                </div>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[11px] font-mono">
                  <div className="flex justify-between">
                    <dt className="text-zinc-400">Files:</dt>
                    <dd className="text-zinc-200">{result.file_count}</dd>
                  </div>
                  <div className="flex justify-between">
                    <dt className="text-zinc-400">Bytes:</dt>
                    <dd className="text-zinc-200">{result.total_bytes.toLocaleString()}</dd>
                  </div>
                  <div className="flex justify-between">
                    <dt className="text-zinc-400">AST Nodes:</dt>
                    <dd className="text-zinc-200">{result.total_ast_nodes.toLocaleString()}</dd>
                  </div>
                  <div className="flex justify-between">
                    <dt className="text-zinc-400">Edges:</dt>
                    <dd className="text-zinc-200">{result.cross_module_edges.length}</dd>
                  </div>
                </dl>
              </div>
            </div>

            {/* Circular Imports & Global Limitations */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 space-y-2">
                <div className="flex items-center justify-between text-xs font-semibold text-zinc-200">
                  <span>Circular Imports</span>
                  <span className="font-mono text-[11px] text-zinc-400">
                    {result.circular_imports.length}
                  </span>
                </div>
                {result.circular_imports.length === 0 ? (
                  <p className="text-xs text-zinc-400 flex items-center gap-1.5">
                    <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
                    <span>No circular local imports detected.</span>
                  </p>
                ) : (
                  <ul className="space-y-1 text-xs font-mono text-amber-200">
                    {result.circular_imports.map((cycle, idx) => (
                      <li
                        key={idx}
                        className="rounded bg-amber-500/10 border border-amber-500/30 px-2 py-1"
                      >
                        {[...cycle, cycle[0]].join(" → ")}
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 space-y-2">
                <div className="flex items-center justify-between text-xs font-semibold text-zinc-200">
                  <span>Global Project Limitations</span>
                  <span className="font-mono text-[11px] text-zinc-400">
                    {result.limitations.length}
                  </span>
                </div>
                {result.limitations.length === 0 ? (
                  <p className="text-xs text-zinc-400 flex items-center gap-1.5">
                    <Info className="w-3.5 h-3.5 text-zinc-400" aria-hidden="true" />
                    <span>No project-wide limitations reported.</span>
                  </p>
                ) : (
                  <ul className="list-disc pl-4 space-y-1 text-xs text-amber-200/90">
                    {result.limitations.map((lim, idx) => (
                      <li key={idx}>{lim}</li>
                    ))}
                  </ul>
                )}
              </div>
            </div>

            {/* Unresolved Project-Level Calls */}
            {result.unresolved_calls.length > 0 && (
              <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 space-y-2">
                <div className="text-xs font-semibold text-amber-200">
                  Unresolved Project Calls ({result.unresolved_calls.length})
                </div>
                <ul className="space-y-1 text-xs font-mono text-zinc-300">
                  {result.unresolved_calls.map((call, idx) => (
                    <li key={idx} className="flex flex-wrap items-center gap-2">
                      <span className="text-amber-300">
                        {call.module ? `${call.module}::` : ""}
                        {call.callee_name || "unknown"}
                      </span>
                      {typeof call.line === "number" && (
                        <span className="text-zinc-400">L{call.line}</span>
                      )}
                      {call.resolution_kind && (
                        <span className="px-1.5 py-0.5 rounded bg-zinc-800 text-[10px] text-zinc-300">
                          {call.resolution_kind}
                        </span>
                      )}
                      {call.reason && <span className="text-zinc-400">({call.reason})</span>}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {/* Cross-Module Call Edges Table */}
            <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <caption className="px-3 py-2 text-left text-xs font-semibold text-zinc-200 bg-zinc-900/70 border-b border-zinc-800">
                    Cross-Module Call Edges ({result.cross_module_edges.length})
                  </caption>
                  <thead className="bg-zinc-900/50 text-[11px] uppercase text-zinc-400 border-b border-zinc-800">
                    <tr>
                      <th scope="col" className="px-3 py-2">Caller</th>
                      <th scope="col" className="px-3 py-2">Callee</th>
                      <th scope="col" className="px-3 py-2">Line</th>
                      <th scope="col" className="px-3 py-2">Kind</th>
                      <th scope="col" className="px-3 py-2">Notes</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-800/70 font-mono text-[11px]">
                    {result.cross_module_edges.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="px-3 py-3 text-zinc-400 font-sans">
                          No cross-module call edges recorded.
                        </td>
                      </tr>
                    ) : (
                      result.cross_module_edges.map((edge, idx) => (
                        <tr key={idx} className="text-zinc-300">
                          <td className="px-3 py-2">
                            {edge.caller_module}::{edge.caller_qualified_name}
                          </td>
                          <td className="px-3 py-2">
                            {edge.callee_module ? `${edge.callee_module}::` : ""}
                            {edge.callee_name}
                          </td>
                          <td className="px-3 py-2">{edge.lineno}</td>
                          <td className="px-3 py-2">
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] ${
                                edge.is_resolved
                                  ? "bg-emerald-500/15 text-emerald-300"
                                  : "bg-amber-500/15 text-amber-300"
                              }`}
                            >
                              {edge.resolution_kind}
                            </span>
                          </td>
                          <td className="px-3 py-2 text-zinc-400">
                            {edge.unresolved_reason || (edge.is_resolved ? "resolved" : "-")}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </section>

          {/* Per-Module Analysis Results */}
          <section
            aria-labelledby={modulesHeadingId}
            className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4 space-y-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 id={modulesHeadingId} className="text-sm font-semibold text-zinc-100">
                  Per-Module Analysis Results ({modules.length})
                </h2>
                <p className="text-[11px] text-zinc-400">
                  Individual module complexity, imports, and AST metrics kept separate from
                  project-level totals.
                </p>
              </div>
            </div>

            {modules.length > 0 && selectedModule && (
              <>
                {/* Scrollable single-row ARIA tablist for modules */}
                <div
                  role="tablist"
                  aria-label="Analyzed project modules"
                  className="flex items-center gap-1 overflow-x-auto border-b border-zinc-800 pb-0.5"
                >
                  {modules.map((mod, idx) => {
                    const isActive = mod.path === selectedModule.path;
                    return (
                      <button
                        key={mod.path}
                        id={`${baseTabId}-tab-${idx}`}
                        type="button"
                        role="tab"
                        aria-selected={isActive}
                        tabIndex={isActive ? 0 : -1}
                        onClick={() => {
                          setSelectedModulePath(mod.path);
                          setSelectedScopeId(null);
                        }}
                        onKeyDown={(event) => handleModuleTabKeyDown(event, idx)}
                        className={`flex-none relative inline-flex items-center gap-2 px-3 py-2 text-xs font-mono border-b-2 transition whitespace-nowrap ${
                          isActive
                            ? "border-emerald-400 text-emerald-300 font-semibold"
                            : "border-transparent text-zinc-400 hover:text-zinc-200"
                        }`}
                      >
                        <span>{mod.path}</span>
                        <span className="text-[10px] px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-300">
                          {mod.analysis.time_complexity}
                        </span>
                        {mod.unresolved_imports.length > 0 && (
                          <span className="text-[10px] px-1.5 py-0.5 rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/30">
                            {mod.unresolved_imports.length} unresolved
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>

                {/* Selected Module Tab Panel */}
                <div
                  role="tabpanel"
                  aria-labelledby={`${baseTabId}-tab-${modules.findIndex(
                    (m) => m.path === selectedModule.path
                  )}`}
                  tabIndex={0}
                  className="space-y-4 pt-1"
                >
                  {/* Module Metadata & Imports */}
                  <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-xs font-mono font-semibold text-zinc-100">
                          {selectedModule.path}
                        </span>
                        <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-300">
                          module: {selectedModule.module_name}
                        </span>
                        <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-400">
                          {selectedModule.is_package ? "Package (__init__.py)" : "Module"}
                        </span>
                      </div>
                      <span className="text-[11px] font-mono text-zinc-400">
                        Status: {selectedModule.analysis.analysis_status ?? "COMPLETE"}
                      </span>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
                      <div>
                        <span className="text-[11px] text-zinc-400 font-medium">
                          Imported Local Modules:{" "}
                        </span>
                        <span className="font-mono text-zinc-200">
                          {selectedModule.imported_local_modules.length > 0
                            ? selectedModule.imported_local_modules.join(", ")
                            : "None"}
                        </span>
                      </div>
                      <div>
                        <span className="text-[11px] text-zinc-400 font-medium">
                          Imported External Modules:{" "}
                        </span>
                        <span className="font-mono text-zinc-200">
                          {selectedModule.imported_external_modules.length > 0
                            ? selectedModule.imported_external_modules.join(", ")
                            : "None"}
                        </span>
                      </div>
                    </div>

                    {/* Per-Module Unresolved Imports */}
                    {selectedModule.unresolved_imports.length > 0 && (
                      <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-2.5 space-y-1">
                        <div className="text-[11px] font-semibold text-amber-200">
                          Unresolved Imports ({selectedModule.unresolved_imports.length})
                        </div>
                        <ul className="list-disc pl-4 space-y-0.5 text-xs font-mono text-amber-100/90">
                          {selectedModule.unresolved_imports.map((imp, idx) => (
                            <li key={idx}>{formatUnresolvedImport(imp)}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>

                  {/* Per-Module AnalyzeResponse Rendering */}
                  {selectedModule.analysis.analysis_status === "UNSUPPORTED" &&
                  !selectedModule.analysis.error ? (
                    <UnsupportedAnalysis result={selectedModule.analysis} />
                  ) : !selectedModule.analysis.success && selectedModule.analysis.error ? (
                    <div
                      role="alert"
                      className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-200 text-xs"
                    >
                      Line {selectedModule.analysis.error.line}, Column{" "}
                      {selectedModule.analysis.error.column}:{" "}
                      {selectedModule.analysis.error.message}
                    </div>
                  ) : (
                    <div className="space-y-4">
                      <ComplexityOverview
                        timeComplexity={selectedModule.analysis.time_complexity}
                        tightBound={selectedModule.analysis.tight_bound}
                        spaceComplexity={selectedModule.analysis.space_complexity}
                        spaceBreakdown={selectedModule.analysis.space_breakdown}
                        confidence={selectedModule.analysis.confidence}
                        maxNesting={selectedModule.analysis.statistics?.max_nesting_depth ?? 0}
                        analysisScope={selectedModule.analysis.analysis_scope}
                        analysisTarget={selectedModule.analysis.analysis_target}
                        analysisComplete={selectedModule.analysis.analysis_complete}
                        analysisStatus={selectedModule.analysis.analysis_status}
                        knownTimeComplexity={selectedModule.analysis.known_time_complexity}
                        knownSpaceComplexity={selectedModule.analysis.known_space_complexity}
                      />

                      {selectedModule.analysis.statistics && (
                        <StatisticsGrid stats={selectedModule.analysis.statistics} />
                      )}

                      <MetricsOverview metrics={selectedModule.analysis.project_metrics} />
                      <ScopeMetricsTable
                        scopes={selectedModule.analysis.scope_metrics}
                        selectedScopeId={selectedScopeId}
                        onSelectScope={(scope) => setSelectedScopeId(scope?.scope_id ?? null)}
                      />

                      <div className="bg-zinc-900/40 border border-zinc-800 rounded-xl overflow-hidden">
                        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 bg-zinc-900/90 border-b border-zinc-800">
                          <div className="flex flex-wrap items-center gap-1">
                            <button
                              type="button"
                              onClick={() => setModuleVisualTab("chart")}
                              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                                moduleVisualTab === "chart"
                                  ? "bg-zinc-800 text-emerald-400 border border-zinc-700"
                                  : "text-zinc-400 hover:text-zinc-200"
                              }`}
                            >
                              <TrendingUp className="w-3.5 h-3.5" aria-hidden="true" />
                              <span>Growth Curve</span>
                            </button>
                            <button
                              type="button"
                              onClick={() => setModuleVisualTab("structure")}
                              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                                moduleVisualTab === "structure"
                                  ? "bg-zinc-800 text-emerald-400 border border-zinc-700"
                                  : "text-zinc-400 hover:text-zinc-200"
                              }`}
                            >
                              <Network className="w-3.5 h-3.5" aria-hidden="true" />
                              <span>Code Structure</span>
                            </button>
                            <button
                              type="button"
                              onClick={() => setModuleVisualTab("call_graph")}
                              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                                moduleVisualTab === "call_graph"
                                  ? "bg-zinc-800 text-emerald-400 border border-zinc-700"
                                  : "text-zinc-400 hover:text-zinc-200"
                              }`}
                            >
                              <GitFork className="w-3.5 h-3.5" aria-hidden="true" />
                              <span>Module Call Graph</span>
                            </button>
                          </div>
                          <span className="text-[10px] font-mono text-zinc-500 flex items-center gap-1">
                            <Layers className="w-3 h-3" aria-hidden="true" />
                            <span>{selectedModule.module_name}</span>
                          </span>
                        </div>

                        <div className="p-3">
                          {moduleVisualTab === "chart" ? (
                            <ComplexityChart graphData={selectedModule.analysis.graph} />
                          ) : moduleVisualTab === "structure" ? (
                            <StructureFlow structure={selectedModule.analysis.structure} />
                          ) : (
                            <CallGraphExplorer
                              rawCallGraph={selectedModule.analysis.call_graph}
                              analysisStatus={selectedModule.analysis.analysis_status}
                              functionAnalyses={selectedModule.analysis.function_analyses}
                              scopeMetrics={selectedModule.analysis.scope_metrics}
                              onInspectScope={(scopeId) => setSelectedScopeId(scopeId)}
                            />
                          )}
                        </div>
                      </div>

                      <ReasoningPanel
                        timeComplexity={selectedModule.analysis.time_complexity}
                        tightBound={selectedModule.analysis.tight_bound}
                        reasoning={selectedModule.analysis.complexity_reasoning}
                        detectedPatterns={selectedModule.analysis.detected_patterns ?? []}
                        optimizationSuggestions={
                          selectedModule.analysis.optimization_suggestions ?? []
                        }
                        recurrence={selectedModule.analysis.recurrence}
                        confidenceReasons={selectedModule.analysis.confidence_reasons}
                        limitations={selectedModule.analysis.limitations}
                        unresolvedCalls={selectedModule.analysis.unresolved_calls}
                        costEvidence={selectedModule.analysis.cost_evidence}
                        costEvidenceTruncated={selectedModule.analysis.cost_evidence_truncated}
                        costEvidenceSchemaVersion={
                          selectedModule.analysis.cost_evidence_schema_version
                        }
                      />
                    </div>
                  )}
                </div>
              </>
            )}
          </section>

          {/* Project Provenance */}
          <ProvenanceDetails
            provenance={result.provenance ?? null}
            title="Project Analyzer & Runtime Provenance"
          />
        </div>
      )}
    </div>
  );
};
