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
  is_resolved: boolean;
  resolution_kind: string;
  unresolved_reason: string | null;
}

export interface ModuleAnalysisSummary {
  module_id: string;
  module_name: string;
  path: string;
  is_package: boolean;
  is_entrypoint: boolean;
  imports: string[];
  analysis: AnalyzeResponse | null;
  limitations: string[];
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
  error: string | null;
}
