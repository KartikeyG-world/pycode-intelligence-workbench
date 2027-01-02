import { describe, it, expect } from "vitest";
import {
  buildProjectAnalyzeRequest,
  MAX_PROJECT_FILES,
  MAX_PROJECT_TOTAL_BYTES,
  PROJECT_ANALYSIS_SCHEMA_VERSION,
  validateProjectWorkspace,
  validateRelativePythonPath,
} from "@/lib/projectWorkspace";

describe("validateRelativePythonPath", () => {
  it("accepts and trims valid relative module and package paths", () => {
    expect(validateRelativePythonPath("  app.py  ")).toEqual({
      ok: true,
      normalizedPath: "app.py",
      moduleName: "app",
      isPackage: false,
    });
    expect(validateRelativePythonPath("pkg/__init__.py")).toEqual({
      ok: true,
      normalizedPath: "pkg/__init__.py",
      moduleName: "pkg",
      isPackage: true,
    });
    expect(validateRelativePythonPath("pkg/sub/worker.py")).toEqual({
      ok: true,
      normalizedPath: "pkg/sub/worker.py",
      moduleName: "pkg.sub.worker",
      isPackage: false,
    });
  });

  it.each([
    "../secret.py",
    "pkg/../../secret.py",
    "./mod.py",
    "pkg/./mod.py",
    "pkg//mod.py",
    "/etc/passwd.py",
    "C:\\evil.py",
    "pkg\\mod.py",
    "readme.md",
    "bad-name.py",
    "123.py",
    "__init__.py",
    "",
    "   ",
    "pkg/\x00mod.py",
  ])("rejects unsafe or invalid path %j without altering or dropping it", (badPath) => {
    const res = validateRelativePythonPath(badPath);
    expect(res.ok).toBe(false);
  });
});

describe("validateProjectWorkspace", () => {
  it("rejects empty projects", () => {
    const result = validateProjectWorkspace([]);
    expect(result.isValid).toBe(false);
    expect(result.globalErrors).toContain(
      "Add at least one Python file before running project analysis."
    );
  });

  it("flags duplicate paths and module collisions without dropping or renaming files", () => {
    const dupFiles = [
      { id: "1", path: "app.py", code: "x = 1\n" },
      { id: "2", path: " app.py ", code: "x = 2\n" },
    ];
    const dupRes = validateProjectWorkspace(dupFiles);
    expect(dupRes.isValid).toBe(false);
    expect(dupRes.fileErrors["1"]).toContain("Duplicate file path");
    expect(dupRes.fileErrors["2"]).toContain("Duplicate file path");

    const collisionFiles = [
      { id: "a", path: "pkg.py", code: "x = 1\n" },
      { id: "b", path: "pkg/__init__.py", code: "" },
    ];
    const collisionRes = validateProjectWorkspace(collisionFiles);
    expect(collisionRes.isValid).toBe(false);
    expect(collisionRes.fileErrors["a"]).toContain("Duplicate module name 'pkg'");
    expect(collisionRes.fileErrors["b"]).toContain("Duplicate module name 'pkg'");
  });

  it("enforces file count, total UTF-8 byte limits, entrypoint, and target version", () => {
    const tooMany = Array.from({ length: MAX_PROJECT_FILES + 1 }, (_, i) => ({
      id: String(i),
      path: `m_${i}.py`,
      code: "x = 1\n",
    }));
    const countRes = validateProjectWorkspace(tooMany);
    expect(countRes.isValid).toBe(false);
    expect(countRes.globalErrors.some((e) => e.includes(`${MAX_PROJECT_FILES} files`))).toBe(true);

    const tooLarge = [
      { id: "big", path: "big.py", code: "x".repeat(MAX_PROJECT_TOTAL_BYTES + 1) },
    ];
    const byteRes = validateProjectWorkspace(tooLarge);
    expect(byteRes.isValid).toBe(false);
    expect(byteRes.globalErrors.some((e) => e.includes("500,000 bytes"))).toBe(true);

    const badEntry = validateProjectWorkspace(
      [{ id: "1", path: "app.py", code: "x = 1\n" }],
      { entrypoint: "missing.py", targetPythonVersion: "bad" }
    );
    expect(badEntry.isValid).toBe(false);
    expect(badEntry.globalErrors.some((e) => e.includes("does not match"))).toBe(true);
    expect(badEntry.globalErrors.some((e) => e.includes("Invalid target_python_version"))).toBe(
      true
    );
  });

  it("builds exact ProjectAnalyzeRequest preserving paths and source", () => {
    const req = buildProjectAnalyzeRequest(
      [
        { id: "1", path: " pkg/__init__.py ", code: "" },
        { id: "2", path: "pkg/main.py", code: "def run():\n    return 1\n" },
      ],
      {
        title: "My Project",
        entrypoint: "pkg/main.py",
        targetPythonVersion: "3.11",
      }
    );
    expect(req).toEqual({
      schema_version: PROJECT_ANALYSIS_SCHEMA_VERSION,
      title: "My Project",
      entrypoint: "pkg/main.py",
      target_python_version: "3.11",
      files: [
        { path: "pkg/__init__.py", code: "" },
        { path: "pkg/main.py", code: "def run():\n    return 1\n" },
      ],
    });
  });
});
