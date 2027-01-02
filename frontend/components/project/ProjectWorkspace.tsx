"use client";

import React, { useMemo, useRef, useState } from "react";
import { analyzeProject } from "@/lib/api";
import {
  buildProjectAnalyzeRequest,
  normalizeRelativePathInput,
  PROJECT_PRESETS,
  ProjectPreset,
  ProjectWorkspaceFile,
  serializeProjectSnapshotKey,
  validateProjectWorkspace,
} from "@/lib/projectWorkspace";
import type { ProjectAnalyzeResponse } from "@/types/analysis";
import { ProjectFileWorkspace } from "./ProjectFileWorkspace";
import { ProjectResultsPanel } from "./ProjectResultsPanel";

function createInitialFiles(): ProjectWorkspaceFile[] {
  const initialPreset = PROJECT_PRESETS[0];
  return initialPreset.files.map((file, idx) => ({
    id: `file-${idx + 1}`,
    path: file.path,
    code: file.code,
  }));
}

interface ProjectWorkspaceProps {
  initialFiles?: ProjectWorkspaceFile[];
}

export const ProjectWorkspace: React.FC<ProjectWorkspaceProps> = ({
  initialFiles,
}) => {
  const startingFiles = initialFiles ?? createInitialFiles();
  const nextIdRef = useRef(startingFiles.length + 1);
  const validationAlertRef = useRef<HTMLDivElement | null>(null);
  const [title, setTitle] = useState(
    initialFiles ? "Custom Project" : PROJECT_PRESETS[0].title
  );
  const [files, setFiles] = useState<ProjectWorkspaceFile[]>(startingFiles);
  const [activeFileId, setActiveFileId] = useState<string | null>(
    () => startingFiles[startingFiles.length - 1]?.id ?? null
  );
  const [entrypoint, setEntrypoint] = useState<string>(
    initialFiles ? "" : (PROJECT_PRESETS[0].entrypoint ?? "")
  );
  const [targetPythonVersion, setTargetPythonVersion] = useState<string>("");

  const [isLoading, setIsLoading] = useState(false);
  const [result, setResult] = useState<ProjectAnalyzeResponse | null>(null);
  const [analyzedSnapshotKey, setAnalyzedSnapshotKey] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const validation = useMemo(
    () =>
      validateProjectWorkspace(files, {
        title,
        entrypoint: entrypoint || null,
        targetPythonVersion: targetPythonVersion || null,
      }),
    [files, title, entrypoint, targetPythonVersion]
  );

  const currentSnapshotKey = useMemo(
    () => serializeProjectSnapshotKey(files, title, entrypoint, targetPythonVersion),
    [files, title, entrypoint, targetPythonVersion]
  );

  const isStale =
    result !== null &&
    result.success &&
    analyzedSnapshotKey !== null &&
    analyzedSnapshotKey !== currentSnapshotKey;

  const handleAddFile = (path: string, code = ""): boolean => {
    const id = `file-${nextIdRef.current++}`;
    setFiles((prev) => [...prev, { id, path, code }]);
    setActiveFileId(id);
    setErrorMessage(null);
    return true;
  };

  const handleUpdateFileCode = (fileId: string, code: string) => {
    setFiles((prev) => prev.map((f) => (f.id === fileId ? { ...f, code } : f)));
  };

  const handleRenameFile = (fileId: string, newPath: string): boolean => {
    const current = files.find((f) => f.id === fileId);
    const oldNorm = current ? normalizeRelativePathInput(current.path) : "";
    setFiles((prev) => prev.map((f) => (f.id === fileId ? { ...f, path: newPath } : f)));
    if (entrypoint && oldNorm && normalizeRelativePathInput(entrypoint) === oldNorm) {
      setEntrypoint(newPath);
    }
    setErrorMessage(null);
    return true;
  };

  const handleRemoveFile = (fileId: string) => {
    const removed = files.find((f) => f.id === fileId);
    const remaining = files.filter((f) => f.id !== fileId);
    setFiles(remaining);
    if (activeFileId === fileId) {
      setActiveFileId(remaining[0]?.id ?? null);
    }
    if (
      removed &&
      entrypoint &&
      normalizeRelativePathInput(entrypoint) === normalizeRelativePathInput(removed.path)
    ) {
      setEntrypoint("");
    }
    setErrorMessage(null);
  };

  const handleClearFiles = () => {
    setFiles([]);
    setActiveFileId(null);
    setEntrypoint("");
    setErrorMessage(null);
  };

  const handleLoadPreset = (preset: ProjectPreset) => {
    const nextFiles = preset.files.map((file) => ({
      id: `file-${nextIdRef.current++}`,
      path: file.path,
      code: file.code,
    }));
    setTitle(preset.title);
    setFiles(nextFiles);
    const entryMatch = preset.entrypoint
      ? nextFiles.find((f) => f.path === preset.entrypoint)
      : undefined;
    setActiveFileId(entryMatch?.id ?? nextFiles[0]?.id ?? null);
    setEntrypoint(preset.entrypoint ?? "");
    setResult(null);
    setAnalyzedSnapshotKey(null);
    setErrorMessage(null);
  };

  const handleAnalyzeProject = async () => {
    if (isLoading) return;
    if (!validation.isValid) {
      setErrorMessage(null);
      validationAlertRef.current?.focus();
      return;
    }

    setIsLoading(true);
    setErrorMessage(null);

    try {
      const payload = buildProjectAnalyzeRequest(files, {
        title,
        entrypoint: entrypoint || null,
        targetPythonVersion: targetPythonVersion || null,
      });
      const res = await analyzeProject(payload);
      setResult(res);
      if (res.success) {
        setAnalyzedSnapshotKey(currentSnapshotKey);
      } else {
        setAnalyzedSnapshotKey(null);
        setErrorMessage(
          res.error
            ? `Syntax Error on Line ${res.error.line}, Column ${res.error.column}: ${res.error.message}`
            : res.limitations[0] ?? "Project static analysis could not complete."
        );
      }
    } catch (err: unknown) {
      const msg =
        err instanceof Error
          ? err.message
          : "Failed to connect to Python static analysis service.";
      setResult(null);
      setAnalyzedSnapshotKey(null);
      setErrorMessage(msg);
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 w-full">
      <section aria-label="Project file editor" className="lg:col-span-5 flex flex-col">
        <ProjectFileWorkspace
          title={title}
          onTitleChange={setTitle}
          files={files}
          activeFileId={activeFileId}
          onSelectFile={setActiveFileId}
          onAddFile={handleAddFile}
          onUpdateFileCode={handleUpdateFileCode}
          onRenameFile={handleRenameFile}
          onRemoveFile={handleRemoveFile}
          onClearFiles={handleClearFiles}
          onLoadPreset={handleLoadPreset}
          entrypoint={entrypoint}
          onEntrypointChange={setEntrypoint}
          targetPythonVersion={targetPythonVersion}
          onTargetPythonVersionChange={setTargetPythonVersion}
          validation={validation}
          validationAlertRef={validationAlertRef}
          onAnalyze={() => void handleAnalyzeProject()}
          isLoading={isLoading}
        />
      </section>

      <section aria-label="Project analysis results" className="lg:col-span-7 flex flex-col">
        <ProjectResultsPanel
          result={result}
          isLoading={isLoading}
          errorMessage={errorMessage}
          isStale={isStale}
          onReanalyze={() => void handleAnalyzeProject()}
        />
      </section>
    </div>
  );
};
