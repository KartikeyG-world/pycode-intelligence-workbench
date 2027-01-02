"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import Editor, { OnMount } from "@monaco-editor/react";
import {
  AlertTriangle,
  BookOpen,
  Check,
  Edit3,
  FileCode2,
  FolderPlus,
  Play,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";
import {
  getUtf8ByteLength,
  MAX_PROJECT_FILES,
  MAX_PROJECT_TOTAL_BYTES,
  normalizeRelativePathInput,
  PROJECT_PRESETS,
  ProjectPreset,
  ProjectValidationResult,
  ProjectWorkspaceFile,
  TARGET_PYTHON_VERSIONS,
  validateRelativePythonPath,
} from "@/lib/projectWorkspace";

interface ProjectFileWorkspaceProps {
  title: string;
  onTitleChange: (title: string) => void;
  files: ProjectWorkspaceFile[];
  activeFileId: string | null;
  onSelectFile: (fileId: string) => void;
  onAddFile: (path: string, code?: string) => boolean;
  onUpdateFileCode: (fileId: string, code: string) => void;
  onRenameFile: (fileId: string, newPath: string) => boolean;
  onRemoveFile: (fileId: string) => void;
  onClearFiles: () => void;
  onLoadPreset: (preset: ProjectPreset) => void;
  entrypoint: string;
  onEntrypointChange: (entrypoint: string) => void;
  targetPythonVersion: string;
  onTargetPythonVersionChange: (version: string) => void;
  validation: ProjectValidationResult;
  validationAlertRef?: React.RefObject<HTMLDivElement | null>;
  onAnalyze: () => void;
  isLoading: boolean;
}

export const ProjectFileWorkspace: React.FC<ProjectFileWorkspaceProps> = ({
  title,
  onTitleChange,
  files,
  activeFileId,
  onSelectFile,
  onAddFile,
  onUpdateFileCode,
  onRenameFile,
  onRemoveFile,
  onClearFiles,
  onLoadPreset,
  entrypoint,
  onEntrypointChange,
  targetPythonVersion,
  onTargetPythonVersionChange,
  validation,
  validationAlertRef,
  onAnalyze,
  isLoading,
}) => {
  const editorRef = useRef<Parameters<OnMount>[0] | null>(null);
  const [newFilePath, setNewFilePath] = useState("");
  const [addPathError, setAddPathError] = useState<string | null>(null);
  const [editingFileId, setEditingFileId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [renameError, setRenameError] = useState<string | null>(null);

  const titleInputId = useId();
  const entrypointSelectId = useId();
  const versionSelectId = useId();
  const presetSelectId = useId();
  const newFileInputId = useId();
  const newFileErrorId = useId();
  const renameInputId = useId();
  const renameErrorId = useId();

  const activeFile = files.find((f) => f.id === activeFileId) ?? files[0] ?? null;

  useEffect(() => {
    const id = window.requestAnimationFrame(() => {
      editorRef.current?.layout();
    });
    return () => window.cancelAnimationFrame(id);
  }, [activeFile?.id]);

  const handleEditorDidMount: OnMount = (editor, monaco) => {
    editorRef.current = editor;
    editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.Enter, () => {
      onAnalyze();
    });
  };

  const handleAddSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    if (isLoading) return;

    if (files.length >= MAX_PROJECT_FILES) {
      setAddPathError(
        `Maximum project file limit (${MAX_PROJECT_FILES} files) reached.`
      );
      return;
    }

    const cleaned = normalizeRelativePathInput(newFilePath);
    const pathCheck = validateRelativePythonPath(cleaned);
    if (!pathCheck.ok) {
      setAddPathError(pathCheck.error);
      return;
    }

    const duplicatePath = files.find(
      (f) => normalizeRelativePathInput(f.path) === pathCheck.normalizedPath
    );
    if (duplicatePath) {
      setAddPathError(
        `Duplicate file path '${pathCheck.normalizedPath}'. Rename or edit the existing file instead.`
      );
      return;
    }

    const moduleCollision = files.find((f) => {
      const existing = validation.resolvedModules[f.id];
      return existing && existing.moduleName === pathCheck.moduleName;
    });
    if (moduleCollision) {
      setAddPathError(
        `Module name '${pathCheck.moduleName}' collides with existing file '${moduleCollision.path}'.`
      );
      return;
    }

    const added = onAddFile(pathCheck.normalizedPath);
    if (added) {
      setNewFilePath("");
      setAddPathError(null);
    }
  };

  const startRename = (file: ProjectWorkspaceFile) => {
    setEditingFileId(file.id);
    setRenameDraft(file.path);
    setRenameError(null);
  };

  const cancelRename = () => {
    setEditingFileId(null);
    setRenameDraft("");
    setRenameError(null);
  };

  const commitRename = (fileId: string) => {
    const cleaned = normalizeRelativePathInput(renameDraft);
    const pathCheck = validateRelativePythonPath(cleaned);
    if (!pathCheck.ok) {
      setRenameError(pathCheck.error);
      return;
    }

    const duplicate = files.find(
      (f) => f.id !== fileId && normalizeRelativePathInput(f.path) === pathCheck.normalizedPath
    );
    if (duplicate) {
      setRenameError(`Duplicate file path '${pathCheck.normalizedPath}'.`);
      return;
    }

    const moduleCollision = files.find((f) => {
      if (f.id === fileId) return false;
      const existing = validation.resolvedModules[f.id];
      return existing && existing.moduleName === pathCheck.moduleName;
    });
    if (moduleCollision) {
      setRenameError(
        `Module name '${pathCheck.moduleName}' collides with '${moduleCollision.path}'.`
      );
      return;
    }

    const ok = onRenameFile(fileId, pathCheck.normalizedPath);
    if (ok) {
      cancelRename();
    }
  };

  const fileCountLimitReached = files.length >= MAX_PROJECT_FILES;
  const fileCountExceeded = files.length > MAX_PROJECT_FILES;
  const totalBytesExceeded = validation.totalBytes > MAX_PROJECT_TOTAL_BYTES;
  const validEntrypointOptions = files
    .map((f) => ({
      id: f.id,
      resolved: validation.resolvedModules[f.id],
    }))
    .filter(
      (item): item is { id: string; resolved: NonNullable<typeof item.resolved> } =>
        Boolean(item.resolved) && !validation.fileErrors[item.id]
    );

  const activeByteCount = activeFile ? getUtf8ByteLength(activeFile.code) : 0;
  const activeLineCount = activeFile ? activeFile.code.split("\n").length : 0;

  return (
    <div className="flex flex-col space-y-3">
      {/* Project Metadata & Configuration */}
      <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs font-semibold text-zinc-200 uppercase tracking-wider">
            <FileCode2 className="w-4 h-4 text-emerald-400" aria-hidden="true" />
            <span>Project Configuration</span>
          </div>

          <div className="relative inline-flex items-center">
            <BookOpen
              className="w-3.5 h-3.5 text-zinc-400 absolute left-2.5 pointer-events-none"
              aria-hidden="true"
            />
            <label htmlFor={presetSelectId} className="sr-only">
              Load multi-file project preset
            </label>
            <select
              id={presetSelectId}
              aria-label="Load multi-file project preset"
              defaultValue=""
              disabled={isLoading}
              onChange={(event) => {
                const preset = PROJECT_PRESETS.find((p) => p.id === event.target.value);
                if (preset) {
                  onLoadPreset(preset);
                  setAddPathError(null);
                  cancelRename();
                  event.target.value = "";
                }
              }}
              className="bg-zinc-800 text-zinc-200 text-xs rounded-lg pl-8 pr-3 py-1.5 border border-zinc-700 hover:border-zinc-600 focus:outline-none focus:ring-1 focus:ring-emerald-500 cursor-pointer disabled:opacity-50"
            >
              <option value="" disabled>
                Load Project Preset...
              </option>
              {PROJECT_PRESETS.map((preset) => (
                <option key={preset.id} value={preset.id}>
                  {preset.name}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
          <div className="flex flex-col gap-1">
            <label htmlFor={titleInputId} className="text-[11px] font-medium text-zinc-400">
              Project Title
            </label>
            <input
              id={titleInputId}
              type="text"
              value={title}
              onChange={(event) => onTitleChange(event.target.value)}
              disabled={isLoading}
              maxLength={255}
              placeholder="Untitled Project"
              className="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-100 focus:outline-none focus:ring-1 focus:ring-emerald-500 disabled:opacity-50"
            />
          </div>

          <div className="flex flex-col gap-1">
            <label htmlFor={entrypointSelectId} className="text-[11px] font-medium text-zinc-400">
              Entrypoint Module
            </label>
            <select
              id={entrypointSelectId}
              value={entrypoint}
              onChange={(event) => onEntrypointChange(event.target.value)}
              disabled={isLoading}
              className="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-100 focus:outline-none focus:ring-1 focus:ring-emerald-500 disabled:opacity-50"
            >
              <option value="">All modules (no fixed entrypoint)</option>
              {validEntrypointOptions.map(({ id, resolved }) => (
                <option key={id} value={resolved.normalizedPath}>
                  {resolved.normalizedPath} ({resolved.moduleName})
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label htmlFor={versionSelectId} className="text-[11px] font-medium text-zinc-400">
              Target Python Syntax
            </label>
            <select
              id={versionSelectId}
              value={targetPythonVersion}
              onChange={(event) => onTargetPythonVersionChange(event.target.value)}
              disabled={isLoading}
              className="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-100 focus:outline-none focus:ring-1 focus:ring-emerald-500 disabled:opacity-50"
            >
              <option value="">Default (Backend runtime)</option>
              {TARGET_PYTHON_VERSIONS.map((version) => (
                <option key={version} value={version}>
                  Python {version}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Bounded Resource Budget */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-zinc-800/80 text-[11px] font-mono">
          <span
            className={
              fileCountExceeded
                ? "text-rose-300 font-semibold"
                : fileCountLimitReached
                ? "text-amber-300"
                : "text-zinc-400"
            }
          >
            Files: {validation.fileCount} / {MAX_PROJECT_FILES}
          </span>
          <span
            className={
              totalBytesExceeded ? "text-rose-300 font-semibold" : "text-zinc-400"
            }
          >
            Total Size: {validation.totalBytes.toLocaleString("en-US")} /{" "}
            {MAX_PROJECT_TOTAL_BYTES.toLocaleString("en-US")} bytes
          </span>
        </div>
      </div>

      {/* File List & Add/Rename/Remove Controls */}
      <div className="rounded-xl border border-zinc-800 bg-zinc-900/60 p-3.5 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-xs font-semibold text-zinc-200 uppercase tracking-wider">
            Project Files
          </h2>
          {files.length > 0 && (
            <button
              type="button"
              onClick={() => {
                onClearFiles();
                cancelRename();
                setAddPathError(null);
              }}
              disabled={isLoading}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] text-zinc-400 hover:text-rose-300 hover:bg-zinc-800 border border-zinc-800 transition disabled:opacity-40"
            >
              <RotateCcw className="w-3 h-3" aria-hidden="true" />
              <span>Clear All</span>
            </button>
          )}
        </div>

        {/* Add File Form */}
        <form onSubmit={handleAddSubmit} className="space-y-1.5" noValidate>
          <label htmlFor={newFileInputId} className="block text-[11px] font-medium text-zinc-400">
            Add relative Python path (e.g. <code className="text-zinc-300">pkg/helpers.py</code>)
          </label>
          <div className="flex gap-2">
            <input
              id={newFileInputId}
              type="text"
              value={newFilePath}
              onChange={(event) => {
                setNewFilePath(event.target.value);
                if (addPathError) setAddPathError(null);
              }}
              disabled={isLoading}
              placeholder="pkg/helpers.py"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              aria-invalid={addPathError ? "true" : "false"}
              aria-describedby={addPathError ? newFileErrorId : undefined}
              className={`min-w-0 flex-1 rounded-lg border px-2.5 py-1.5 text-xs font-mono text-zinc-100 bg-zinc-950 focus:outline-none focus:ring-1 ${
                addPathError
                  ? "border-rose-500/70 focus:ring-rose-500"
                  : "border-zinc-700 focus:ring-emerald-500"
              }`}
            />
            <button
              type="submit"
              disabled={isLoading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 text-xs font-medium text-zinc-100 transition disabled:opacity-50 shrink-0"
            >
              <FolderPlus className="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
              <span>Add File</span>
            </button>
          </div>
          {addPathError && (
            <p id={newFileErrorId} role="alert" className="text-[11px] text-rose-300">
              {addPathError}
            </p>
          )}
        </form>

        {/* File List */}
        {files.length === 0 ? (
          <div className="rounded-lg border border-dashed border-zinc-800 bg-zinc-950/60 p-4 text-center text-xs text-zinc-400">
            No Python files in project. Add a relative <code>.py</code> file above or load a preset.
          </div>
        ) : (
          <ul
            aria-label="Project Python files"
            className="space-y-1.5 max-h-56 overflow-y-auto pr-1"
          >
            {files.map((file) => {
              const isSelected = activeFile?.id === file.id;
              const isEditing = editingFileId === file.id;
              const resolved = validation.resolvedModules[file.id];
              const fileError = validation.fileErrors[file.id];
              const isEntrypoint =
                Boolean(entrypoint) &&
                resolved?.normalizedPath === normalizeRelativePathInput(entrypoint);
              const bytes = getUtf8ByteLength(file.code);

              return (
                <li
                  key={file.id}
                  className={`rounded-lg border px-2.5 py-2 transition ${
                    fileError
                      ? "border-rose-500/50 bg-rose-950/20"
                      : isSelected
                      ? "border-emerald-500/50 bg-emerald-950/20"
                      : "border-zinc-800 bg-zinc-950/60 hover:border-zinc-700"
                  }`}
                >
                  {isEditing ? (
                    <div className="space-y-1.5">
                      <div className="flex items-center gap-1.5">
                        <label htmlFor={renameInputId} className="sr-only">
                          Rename file {file.path}
                        </label>
                        <input
                          id={renameInputId}
                          type="text"
                          value={renameDraft}
                          onChange={(event) => {
                            setRenameDraft(event.target.value);
                            if (renameError) setRenameError(null);
                          }}
                          onKeyDown={(event) => {
                            if (event.key === "Enter") {
                              event.preventDefault();
                              commitRename(file.id);
                            } else if (event.key === "Escape") {
                              event.preventDefault();
                              cancelRename();
                            }
                          }}
                          autoCorrect="off"
                          autoCapitalize="none"
                          spellCheck={false}
                          aria-invalid={renameError ? "true" : "false"}
                          aria-describedby={renameError ? renameErrorId : undefined}
                          className="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs font-mono text-zinc-100 focus:outline-none focus:ring-1 focus:ring-emerald-500"
                        />
                        <button
                          type="button"
                          onClick={() => commitRename(file.id)}
                          aria-label={`Save rename for ${file.path}`}
                          className="p-1.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white"
                        >
                          <Check className="w-3.5 h-3.5" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={cancelRename}
                          aria-label={`Cancel rename for ${file.path}`}
                          className="p-1.5 rounded bg-zinc-800 hover:bg-zinc-700 text-zinc-300"
                        >
                          <X className="w-3.5 h-3.5" aria-hidden="true" />
                        </button>
                      </div>
                      {renameError && (
                        <p id={renameErrorId} role="alert" className="text-[11px] text-rose-300">
                          {renameError}
                        </p>
                      )}
                    </div>
                  ) : (
                    <div className="flex items-center justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => onSelectFile(file.id)}
                        aria-current={isSelected ? "true" : undefined}
                        className="min-w-0 flex-1 text-left flex flex-wrap items-center gap-1.5 focus:outline-none"
                      >
                        <span
                          className={`text-xs font-mono truncate ${
                            isSelected ? "text-emerald-300 font-semibold" : "text-zinc-200"
                          }`}
                          title={file.path}
                        >
                          {file.path}
                        </span>
                        {resolved && (
                          <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-400">
                            {resolved.moduleName}
                          </span>
                        )}
                        {isEntrypoint && (
                          <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">
                            entrypoint
                          </span>
                        )}
                        <span className="text-[10px] font-mono text-zinc-500">
                          {bytes.toLocaleString()} B
                        </span>
                      </button>

                      <div className="flex items-center gap-1 shrink-0">
                        <button
                          type="button"
                          onClick={() => startRename(file)}
                          disabled={isLoading}
                          aria-label={`Rename ${file.path}`}
                          className="p-1.5 rounded text-zinc-400 hover:text-zinc-100 hover:bg-zinc-800 transition disabled:opacity-40"
                        >
                          <Edit3 className="w-3.5 h-3.5" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => onRemoveFile(file.id)}
                          disabled={isLoading}
                          aria-label={`Remove ${file.path}`}
                          className="p-1.5 rounded text-zinc-400 hover:text-rose-300 hover:bg-zinc-800 transition disabled:opacity-40"
                        >
                          <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                        </button>
                      </div>
                    </div>
                  )}

                  {fileError && !isEditing && (
                    <p role="alert" className="mt-1 text-[11px] text-rose-300">
                      {fileError}
                    </p>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* Validation Alert Summary */}
      {!validation.isValid && (
        <div
          ref={validationAlertRef}
          tabIndex={-1}
          role="alert"
          className="rounded-xl border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-200 flex items-start gap-2.5 focus:outline-none focus:ring-2 focus:ring-rose-400"
        >
          <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" aria-hidden="true" />
          <div className="space-y-1">
            <div className="font-semibold">Fix project validation issues before analyzing</div>
            <ul className="list-disc pl-4 space-y-0.5 text-[11px] text-rose-200/90">
              {validation.globalErrors.map((err, index) => (
                <li key={`g-${index}`}>{err}</li>
              ))}
              {Object.entries(validation.fileErrors)
                .filter(([, err]) => !validation.globalErrors.includes(err))
                .map(([fileId, err]) => (
                  <li key={`f-${fileId}`}>{err}</li>
                ))}
            </ul>
          </div>
        </div>
      )}

      {/* Active File Code Editor */}
      <div className="flex flex-col bg-[#18181b] border border-zinc-800 rounded-xl overflow-hidden shadow-2xl">
        <div className="flex flex-wrap items-center justify-between px-4 py-2.5 bg-zinc-900 border-b border-zinc-800 gap-2">
          <div className="min-w-0 flex items-center gap-2 text-xs">
            <span className="font-mono font-semibold text-zinc-200 truncate">
              {activeFile ? activeFile.path : "No file selected"}
            </span>
            {activeFile && validation.resolvedModules[activeFile.id] && (
              <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-400">
                {validation.resolvedModules[activeFile.id].isPackage ? "package" : "module"}:{" "}
                {validation.resolvedModules[activeFile.id].moduleName}
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={onAnalyze}
            disabled={isLoading}
            className="flex items-center gap-2 px-4 py-1.5 text-xs font-semibold text-white bg-emerald-600 hover:bg-emerald-500 active:scale-95 transition rounded-lg shadow-lg shadow-emerald-950/40 disabled:opacity-40 disabled:cursor-not-allowed disabled:active:scale-100"
          >
            {isLoading ? (
              <>
                <div className="w-3.5 h-3.5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                <span>Analyzing Project...</span>
              </>
            ) : (
              <>
                <Play className="w-3.5 h-3.5 fill-current" aria-hidden="true" />
                <span>Analyze Project</span>
                <span className="hidden sm:inline text-[10px] text-emerald-200/70 border border-emerald-400/30 px-1 rounded">
                  Ctrl+Enter
                </span>
              </>
            )}
          </button>
        </div>

        {activeFile ? (
          <div className="h-[320px] sm:h-[360px] relative">
            <Editor
              height="100%"
              path={activeFile.id}
              language="python"
              theme="vs-dark"
              value={activeFile.code}
              saveViewState={true}
              onChange={(val) => onUpdateFileCode(activeFile.id, val || "")}
              onMount={handleEditorDidMount}
              options={{
                minimap: { enabled: false },
                fontSize: 13.5,
                fontFamily: "JetBrains Mono, Menlo, Monaco, 'Courier New', monospace",
                lineNumbers: "on",
                scrollBeyondLastLine: false,
                automaticLayout: true,
                tabSize: 4,
                insertSpaces: true,
                padding: { top: 12, bottom: 12 },
                renderLineHighlight: "all",
                cursorBlinking: "smooth",
                smoothScrolling: true,
                wordWrap: "on",
              }}
            />
          </div>
        ) : (
          <div className="h-[240px] flex items-center justify-center p-6 text-xs text-zinc-400 text-center">
            Add a Python file above to edit its static source code.
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between px-4 py-1.5 bg-zinc-900/90 border-t border-zinc-800 text-[11px] text-zinc-400 font-mono gap-2">
          <span>Static AST Only • Zero Execution</span>
          <span>
            {activeFile
              ? `${activeLineCount} lines • ${activeByteCount.toLocaleString()} bytes`
              : "0 lines • 0 bytes"}
          </span>
        </div>
      </div>
    </div>
  );
};
