"use client";

import React, { useState } from "react";
import { AnalyzeResponse } from "@/types/analysis";
import { serializeAnalysisSnapshot, serializeMarkdownReport, serializeScopeMetricsCsv } from "@/lib/exportReport";
import { FileText, X, Copy, Check, Download } from "lucide-react";

interface ReportModalProps {
  isOpen: boolean;
  onClose: () => void;
  result: AnalyzeResponse;
  code: string;
  includeSource: boolean;
  generatedAt: string;
  fieldPresence: string[];
}

export const ReportModal: React.FC<ReportModalProps> = ({
  isOpen,
  onClose,
  result,
  code,
  includeSource,
  generatedAt,
  fieldPresence,
}) => {
  const [copied, setCopied] = useState(false);

  if (!isOpen) return null;

  const reportText = serializeMarkdownReport({
    source: code,
    includeSource,
    analysis: result,
    generatedAt,
  });

  const handleCopy = () => {
    navigator.clipboard.writeText(reportText);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const handleDownload = () => {
    const blob = new Blob([reportText], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `complexity_report_${Date.now()}.md`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const handleDownloadJson = () => {
    const json = serializeAnalysisSnapshot({
      source: code,
      includeSource,
      analysis: result,
      generatedAt,
      fieldPresence,
    });
    const blob = new Blob([json], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `complexity_report_${Date.now()}.json`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const handleDownloadCsv = () => {
    const csv = serializeScopeMetricsCsv(result);
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `scope_metrics_${Date.now()}.csv`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-xs p-4">
      <div className="w-full max-w-2xl bg-zinc-900 border border-zinc-800 rounded-xl shadow-2xl flex flex-col max-h-[85vh]">
        {/* Modal Header */}
        <div className="flex items-center justify-between px-5 py-3 border-b border-zinc-800">
          <div className="flex items-center gap-2 text-zinc-100 font-semibold text-sm">
            <FileText className="w-4 h-4 text-emerald-400" />
            <span>Asymptotic Complexity Report</span>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={handleCopy}
              className="flex items-center gap-1 px-2.5 py-1 text-xs bg-zinc-800 hover:bg-zinc-700 text-zinc-200 rounded-lg border border-zinc-700 transition"
            >
              {copied ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
              <span>{copied ? "Copied" : "Copy Markdown"}</span>
            </button>
            <button
              onClick={handleDownload}
              className="flex items-center gap-1 px-2.5 py-1 text-xs bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg transition"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Download .md</span>
            </button>
            <button
              onClick={handleDownloadJson}
              className="flex items-center gap-1 px-2.5 py-1 text-xs bg-sky-600 hover:bg-sky-500 text-white rounded-lg transition"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Download JSON</span>
            </button>
            <button
              onClick={handleDownloadCsv}
              className="flex items-center gap-1 px-2.5 py-1 text-xs bg-indigo-600 hover:bg-indigo-500 text-white rounded-lg transition"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Download CSV</span>
            </button>
            <button
              onClick={onClose}
              className="p-1 text-zinc-400 hover:text-zinc-200 transition ml-1"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Modal Body */}
        <div className="flex-1 overflow-y-auto p-5 font-mono text-xs text-zinc-300 bg-zinc-950/80 leading-relaxed whitespace-pre-wrap select-all">
          {reportText}
        </div>
      </div>
    </div>
  );
};
