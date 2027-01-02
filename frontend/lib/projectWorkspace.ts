import type { ProjectAnalyzeRequest } from "@/types/analysis";

export const PROJECT_ANALYSIS_SCHEMA_VERSION = "1.0.0";
export const MAX_PROJECT_FILES = 50;
export const MAX_PROJECT_TOTAL_BYTES = 500_000;
export const MAX_PROJECT_AST_NODES = 50_000;
export const MAX_PROJECT_GRAPH_EDGES = 5_000;
export const MAX_PROJECT_PATH_LENGTH = 255;

export const TARGET_PYTHON_VERSIONS = [
  "3.7",
  "3.8",
  "3.9",
  "3.10",
  "3.11",
  "3.12",
  "3.13",
  "3.14",
] as const;

export interface ProjectWorkspaceFile {
  id: string;
  path: string;
  code: string;
}

export type PathValidationResult =
  | {
      ok: true;
      normalizedPath: string;
      moduleName: string;
      isPackage: boolean;
    }
  | {
      ok: false;
      error: string;
    };

export interface ProjectValidationResult {
  isValid: boolean;
  fileCount: number;
  totalBytes: number;
  fileErrors: Record<string, string>;
  globalErrors: string[];
  resolvedModules: Record<string, { moduleName: string; isPackage: boolean; normalizedPath: string }>;
}

const DRIVE_PREFIX_RE = /^[A-Za-z]:/;
const PYTHON_IDENTIFIER_RE = /^[\p{L}_][\p{L}\p{N}_]*$/u;
const TARGET_PYTHON_VERSION_RE = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;
const utf8Encoder = new TextEncoder();

export function normalizeRelativePathInput(rawPath: string): string {
  return rawPath.trim();
}

export function getUtf8ByteLength(text: string): number {
  return utf8Encoder.encode(text).length;
}

function hasControlCharacters(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    if (value.charCodeAt(i) < 32) {
      return true;
    }
  }
  return false;
}

/**
 * Mirrors `backend/app/schemas/multi_module.py::normalize_and_validate_relative_path`
 * and `path_to_module_name` without silently dropping or renaming colliding paths.
 */
export function validateRelativePythonPath(rawPath: string): PathValidationResult {
  if (typeof rawPath !== "string") {
    return { ok: false, error: "File path must be a string." };
  }

  const cleaned = normalizeRelativePathInput(rawPath);
  if (!cleaned) {
    return { ok: false, error: "File path cannot be empty." };
  }
  if (cleaned.length > MAX_PROJECT_PATH_LENGTH) {
    return {
      ok: false,
      error: `File path must be ${MAX_PROJECT_PATH_LENGTH} characters or fewer.`,
    };
  }
  if (cleaned.includes("\x00") || hasControlCharacters(cleaned)) {
    return { ok: false, error: "File path contains invalid control characters." };
  }
  if (cleaned.includes("\\")) {
    return {
      ok: false,
      error: "File path must use forward slashes ('/') and be relative.",
    };
  }
  if (cleaned.startsWith("/") || DRIVE_PREFIX_RE.test(cleaned)) {
    return { ok: false, error: `Absolute paths are not allowed: '${rawPath}'.` };
  }

  const parts = cleaned.split("/");
  if (parts.some((part) => part === "" || part === "." || part === "..")) {
    return {
      ok: false,
      error: `Unsafe or non-canonical relative path: '${rawPath}'.`,
    };
  }

  if (!cleaned.endsWith(".py")) {
    return {
      ok: false,
      error: `Only Python (.py) source files are supported: '${rawPath}'.`,
    };
  }

  const packageDirs = parts.slice(0, -1);
  for (const pkgDir of packageDirs) {
    if (!PYTHON_IDENTIFIER_RE.test(pkgDir)) {
      return {
        ok: false,
        error: `Invalid Python package directory name '${pkgDir}' in '${rawPath}'.`,
      };
    }
  }

  const filename = parts[parts.length - 1];
  const stem = filename.slice(0, -3);
  if (stem === "__init__") {
    if (packageDirs.length === 0) {
      return {
        ok: false,
        error: "Root '__init__.py' without a package directory is not a valid module layout.",
      };
    }
    return {
      ok: true,
      normalizedPath: cleaned,
      moduleName: packageDirs.join("."),
      isPackage: true,
    };
  }

  if (!PYTHON_IDENTIFIER_RE.test(stem)) {
    return {
      ok: false,
      error: `Invalid Python module filename '${filename}' in '${rawPath}'.`,
    };
  }

  return {
    ok: true,
    normalizedPath: cleaned,
    moduleName: [...packageDirs, stem].join("."),
    isPackage: false,
  };
}

export function validateProjectWorkspace(
  files: ProjectWorkspaceFile[],
  options: {
    title?: string;
    entrypoint?: string | null;
    targetPythonVersion?: string | null;
  } = {}
): ProjectValidationResult {
  const fileErrors: Record<string, string> = {};
  const globalErrors: string[] = [];
  const resolvedModules: Record<
    string,
    { moduleName: string; isPackage: boolean; normalizedPath: string }
  > = {};

  let totalBytes = 0;
  for (const file of files) {
    totalBytes += getUtf8ByteLength(file.code);
  }

  if (files.length === 0) {
    globalErrors.push("Add at least one Python file before running project analysis.");
  }
  if (files.length > MAX_PROJECT_FILES) {
    globalErrors.push(
      `Project file count (${files.length}) exceeds maximum allowed limit (${MAX_PROJECT_FILES} files).`
    );
  }
  if (totalBytes > MAX_PROJECT_TOTAL_BYTES) {
    globalErrors.push(
      `Total project source size (${totalBytes.toLocaleString("en-US")} bytes) exceeds maximum allowed limit (${MAX_PROJECT_TOTAL_BYTES.toLocaleString("en-US")} bytes).`
    );
  }

  const rawTitle = options.title ?? "";
  if (rawTitle.length > MAX_PROJECT_PATH_LENGTH) {
    globalErrors.push(
      `Project title must be ${MAX_PROJECT_PATH_LENGTH} characters or fewer.`
    );
  }

  const pathToIds = new Map<string, string[]>();
  const moduleToEntries = new Map<string, Array<{ id: string; path: string }>>();
  const validNormalizedPaths = new Set<string>();

  for (const file of files) {
    const res = validateRelativePythonPath(file.path);
    if (!res.ok) {
      fileErrors[file.id] = res.error;
      continue;
    }

    resolvedModules[file.id] = {
      moduleName: res.moduleName,
      isPackage: res.isPackage,
      normalizedPath: res.normalizedPath,
    };
    validNormalizedPaths.add(res.normalizedPath);

    const existingPathIds = pathToIds.get(res.normalizedPath) ?? [];
    existingPathIds.push(file.id);
    pathToIds.set(res.normalizedPath, existingPathIds);

    const existingModuleEntries = moduleToEntries.get(res.moduleName) ?? [];
    existingModuleEntries.push({ id: file.id, path: res.normalizedPath });
    moduleToEntries.set(res.moduleName, existingModuleEntries);
  }

  for (const [dupPath, ids] of pathToIds.entries()) {
    if (ids.length > 1) {
      const msg = `Duplicate file path in project payload: '${dupPath}'.`;
      globalErrors.push(msg);
      for (const id of ids) {
        fileErrors[id] = fileErrors[id] ? `${fileErrors[id]} ${msg}` : msg;
      }
    }
  }

  for (const [modName, entries] of moduleToEntries.entries()) {
    const distinctPaths = Array.from(new Set(entries.map((e) => e.path)));
    if (distinctPaths.length > 1) {
      const msg = `Duplicate module name '${modName}' produced by ${distinctPaths
        .map((p) => `'${p}'`)
        .join(" and ")}.`;
      globalErrors.push(msg);
      for (const entry of entries) {
        fileErrors[entry.id] = fileErrors[entry.id]
          ? `${fileErrors[entry.id]} ${msg}`
          : msg;
      }
    }
  }

  const rawEntrypoint = options.entrypoint ? normalizeRelativePathInput(options.entrypoint) : "";
  if (rawEntrypoint) {
    const entryValidation = validateRelativePythonPath(rawEntrypoint);
    if (!entryValidation.ok) {
      globalErrors.push(`Invalid entrypoint '${options.entrypoint}': ${entryValidation.error}`);
    } else if (!validNormalizedPaths.has(entryValidation.normalizedPath)) {
      globalErrors.push(
        `Entrypoint '${rawEntrypoint}' does not match any submitted project file.`
      );
    }
  }

  const rawTargetVersion = options.targetPythonVersion
    ? options.targetPythonVersion.trim()
    : "";
  if (rawTargetVersion && !TARGET_PYTHON_VERSION_RE.test(rawTargetVersion)) {
    globalErrors.push(
      `Invalid target_python_version '${rawTargetVersion}': expected 'major.minor' format (for example, '3.11').`
    );
  }

  const hasFileErrors = Object.keys(fileErrors).length > 0;
  return {
    isValid: !hasFileErrors && globalErrors.length === 0,
    fileCount: files.length,
    totalBytes,
    fileErrors,
    globalErrors,
    resolvedModules,
  };
}

export function buildProjectAnalyzeRequest(
  files: ProjectWorkspaceFile[],
  options: {
    title?: string;
    entrypoint?: string | null;
    targetPythonVersion?: string | null;
  } = {}
): ProjectAnalyzeRequest {
  const cleanedTitle = (options.title ?? "").trim();
  const cleanedEntrypoint = options.entrypoint
    ? normalizeRelativePathInput(options.entrypoint)
    : "";
  const cleanedTargetVersion = options.targetPythonVersion
    ? options.targetPythonVersion.trim()
    : "";

  return {
    schema_version: PROJECT_ANALYSIS_SCHEMA_VERSION,
    files: files.map((file) => ({
      path: normalizeRelativePathInput(file.path),
      code: file.code,
    })),
    title: cleanedTitle || "Untitled Project",
    entrypoint: cleanedEntrypoint || null,
    target_python_version: cleanedTargetVersion || null,
  };
}

export function serializeProjectSnapshotKey(
  files: ProjectWorkspaceFile[],
  title: string,
  entrypoint: string,
  targetPythonVersion: string
): string {
  return JSON.stringify({
    title: title.trim() || "Untitled Project",
    entrypoint: entrypoint.trim() || null,
    targetPythonVersion: targetPythonVersion.trim() || null,
    files: files.map((f) => ({ path: normalizeRelativePathInput(f.path), code: f.code })),
  });
}

export interface ProjectPreset {
  id: string;
  name: string;
  description: string;
  title: string;
  entrypoint: string | null;
  files: Array<{ path: string; code: string }>;
}

export const PROJECT_PRESETS: ProjectPreset[] = [
  {
    id: "package-cross-module",
    name: "Package & Cross-Module Pipeline",
    description: "Package __init__.py re-exports, relative imports, and cross-module complexity composition.",
    title: "Data Pipeline Package",
    entrypoint: "app.py",
    files: [
      {
        path: "pkg/__init__.py",
        code: "from .helpers import linear_scan\n",
      },
      {
        path: "pkg/helpers.py",
        code: `def linear_scan(items):
    total = 0
    for x in items:
        total += x
    return total
`,
      },
      {
        path: "app.py",
        code: `from pkg import linear_scan


def main(items):
    return linear_scan(items)
`,
      },
    ],
  },
  {
    id: "circular-import-demo",
    name: "Circular Import & External Call",
    description: "Demonstrates explicit circular import detection and conservative partial reporting.",
    title: "Cyclic Modules Demo",
    entrypoint: "a.py",
    files: [
      {
        path: "a.py",
        code: `import b


def run(items):
    return b.process(items)
`,
      },
      {
        path: "b.py",
        code: `import a


def process(items):
    total = 0
    for item in items:
        total += item
    return total
`,
      },
    ],
  },
];
