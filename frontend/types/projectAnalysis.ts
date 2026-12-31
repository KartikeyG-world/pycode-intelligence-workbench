import type { AnalyzeResponse } from "./analysis";

export interface ProjectFileInput {
  path: string;
  code: string;
}

export interface CrossModuleCallEdge {
  caller_module: string;
  caller_id: string;
  caller_qualified_name: string;
  callee_module: string | null;
  callee_id: string | null;
  callee_name: string;
  lineno: number;
  col_offset: number;
  is_resolved: boolean;
  resolution_kind: string;
  unresolved_reason: string | null;
}

export interface ModuleAnalysisSummary {
  path: string;
  module_name: string;
  is_package: boolean;
  imported_local_modules: string[];
  imported_external_modules: string[];
  unresolved_imports: Record<string, unknown>[];
  analysis: AnalyzeResponse;
}

export interface ProjectAnalyzeResponse {
  schema_version: string;
  title: string;
  success: boolean;
  file_count: number;
  total_bytes: number;
  total_ast_nodes: number;
  time_complexity: string;
  space_complexity: string;
  confidence: string;
  analysis_status: "COMPLETE" | "PARTIAL" | "UNSUPPORTED";
  circular_imports: string[][];
  cross_module_edges: CrossModuleCallEdge[];
  unresolved_calls: Record<string, unknown>[];
  modules: ModuleAnalysisSummary[];
  limitations: string[];
  provenance: Record<string, unknown>;
  error: { line: number; column: number; message: string; snippet?: string | null } | null;
}
