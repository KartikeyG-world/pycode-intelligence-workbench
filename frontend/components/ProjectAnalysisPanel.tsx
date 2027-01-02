"use client";

import { useState } from "react";
import { analyzeProject } from "@/lib/api";
import type { ProjectAnalyzeResponse, ProjectFileInput } from "@/types/projectAnalysis";
import ProjectCallGraphExplorer from "./ProjectCallGraphExplorer";

const SAMPLE_FILES: ProjectFileInput[] = [
  {
    path: "main.py",
    code: "from alpha import run\n\n\ndef main():\n    run()\n    missing_helper()\n",
  },
  {
    path: "alpha.py",
    code: "from beta import helper\n\n\ndef run():\n    helper()\n",
  },
  {
    path: "beta.py",
    code: "from alpha import run\n\n\ndef helper():\n    return run\n",
  },
];

export default function ProjectAnalysisPanel() {
  const [files, setFiles] = useState<ProjectFileInput[]>(SAMPLE_FILES);
  const [entrypoint, setEntrypoint] = useState("main.py");
  const [result, setResult] = useState<ProjectAnalyzeResponse | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  function updateFile(index: number, patch: Partial<ProjectFileInput>) {
    setFiles((current) => current.map((file, i) => (i === index ? { ...file, ...patch } : file)));
  }

  async function submit() {
    const cleaned = files.map((file) => ({ path: file.path.trim(), code: file.code }));
    if (cleaned.some((file) => !file.path.endsWith(".py") || !file.code.trim())) {
      setError("Every file needs a Python path and some code.");
      return;
    }
    if (new Set(cleaned.map((file) => file.path)).size !== cleaned.length) {
      setError("File paths must be unique.");
      return;
    }
    setLoading(true);
    setError("");
    try {
      setResult(await analyzeProject(cleaned, entrypoint));
    } catch (caught) {
      setResult(null);
      setError(caught instanceof Error ? caught.message : "Project analysis failed.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <section className="mx-auto w-full max-w-6xl px-4 py-10 text-[var(--text-primary)]">
      <h1 className="text-3xl font-bold">Project call graph</h1>
      <p className="mt-2 max-w-3xl text-sm text-[var(--text-secondary)]">
        Add the Python files in your project, choose an entrypoint, and run the analysis. The explorer below is built from the project response, including unresolved calls and circular imports.
      </p>
      <div className="mt-6 space-y-4">
        {files.map((file, index) => (
          <fieldset key={index} className="rounded-xl border border-[var(--border)] p-4">
            <div className="flex flex-wrap items-center gap-3">
              <label className="text-sm font-medium">
                File path{" "}
                <input aria-label={`File ${index + 1} path`} className="ml-2 rounded border border-[var(--border)] bg-transparent px-2 py-1" value={file.path} onChange={(event) => updateFile(index, { path: event.target.value })} />
              </label>
              {files.length > 1 && (
                <button type="button" className="text-sm underline" onClick={() => setFiles(files.filter((_, i) => i !== index))}>
                  Remove file
                </button>
              )}
            </div>
            <label className="mt-3 block text-sm font-medium">
              Code
              <textarea aria-label={`File ${index + 1} code`} className="mt-1 min-h-32 w-full rounded border border-[var(--border)] bg-transparent p-3 font-mono text-sm" spellCheck={false} value={file.code} onChange={(event) => updateFile(index, { code: event.target.value })} />
            </label>
          </fieldset>
        ))}
      </div>
      <div className="mt-5 flex flex-wrap items-center gap-4">
        <button type="button" className="rounded border border-[var(--border)] px-4 py-2" onClick={() => setFiles([...files, { path: `module${files.length + 1}.py`, code: "" }])}>
          Add file
        </button>
        <label className="text-sm font-medium">
          Entrypoint{" "}
          <select aria-label="Entrypoint" className="ml-2 rounded border border-[var(--border)] bg-transparent px-2 py-2" value={entrypoint} onChange={(event) => setEntrypoint(event.target.value)}>
            {files.map((file) => (
              <option key={file.path} value={file.path}>{file.path}</option>
            ))}
          </select>
        </label>
        <button type="button" disabled={loading} className="rounded bg-[var(--accent)] px-5 py-2 font-semibold text-white disabled:opacity-60" onClick={submit}>
          {loading ? "Analyzing project..." : "Analyze project"}
        </button>
      </div>
      {error && <p role="alert" className="mt-4 rounded border border-red-400 p-3 text-sm">{error}</p>}
      {result && (
        <div className="mt-8">
          <p className="mb-3 text-sm text-[var(--text-secondary)]">
            Analyzed {result.file_count} files across {result.modules.length} modules. Status: {result.analysis_status}.
          </p>
          <ProjectCallGraphExplorer data={result} />
        </div>
      )}
    </section>
  );
}
