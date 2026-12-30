import type { AnalyzeResponse } from "./analysis";

export interface CrossModuleCallEdge {
  caller_module: string;
  caller_name: string;
  callee_module: string | null;
  callee_name: string;
  line_number: number;
  is_resolved: boolean;
  resolution: string;
  unresolved_reason: string | null;
}

export interface ModuleAnalysisSummary {
  module_id: string;
  module_name: string;
  filename: string;
  is_entrypoint: boolean;
  analysis: AnalyzeResponse | null;
  limitations: string[];
}

export interface ProjectAnalyzeResponse {
  success: boolean;
  entrypoint: string | null;
  module_count: number;
  function_count: number;
  class_count: number;
  time_complexity: string;
  space_complexity: string;
  confidence: string;
  analysis_status: "COMPLETE" | "PARTIAL" | "UNSUPPORTED";
  circular_imports: string[][];
  cross_module_edges: CrossModuleCallEdge[];
  unresolved_calls: Record<string, unknown>[];
  modules: ModuleAnalysisSummary[];
  limitations: string[];
}
