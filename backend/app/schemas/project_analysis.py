from typing import Any, Dict, List, Literal, Optional, Sequence
from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.analysis import AnalyzeResponse, SyntaxErrorInfo


MAX_PROJECT_FILES: int = 50
MAX_PROJECT_BYTES: int = 1_000_000
MAX_PROJECT_LINES: int = 15_000
MAX_PROJECT_AST_NODES: int = 100_000


class ProjectValidationError(ValueError):
    """Raised when project request or resource-boundary validation fails."""


def is_initializer_path(path: str) -> bool:
    """Return True if a normalized POSIX path points to a package __init__.py file."""
    return path.rsplit("/", 1)[-1] == "__init__.py"


def validate_project_file_path(path: str) -> str:
    """Validate that a file path is a strict normalized relative POSIX Python path."""
    if not isinstance(path, str) or not path or not path.strip():
        raise ProjectValidationError("File path must not be empty.")
    if path != path.strip():
        raise ProjectValidationError(f"File path '{path}' must not have leading or trailing whitespace.")
    if "\x00" in path:
        raise ProjectValidationError(f"File path '{path}' contains invalid null bytes.")
    if "\\" in path:
        raise ProjectValidationError(
            f"File path '{path}' must use POSIX '/' separators and must not contain backslashes."
        )
    if path.startswith("/"):
        raise ProjectValidationError(
            f"Absolute file path '{path}' is not allowed; provide a relative POSIX path."
        )
    if len(path) >= 2 and path[1] == ":" and path[0].isascii() and path[0].isalpha():
        raise ProjectValidationError(
            f"Drive-qualified path '{path}' is not allowed; provide a relative POSIX path."
        )

    parts = path.split("/")
    if any(part == "" for part in parts):
        raise ProjectValidationError(
            f"File path '{path}' must not contain empty path segments or trailing slashes."
        )
    if any(part in (".", "..") for part in parts):
        raise ProjectValidationError(
            f"File path '{path}' must not contain '.' or '..' traversal segments."
        )

    filename = parts[-1]
    if not filename.endswith(".py") or filename == ".py":
        raise ProjectValidationError(
            f"File path '{path}' must refer to a valid Python '.py' source file."
        )

    return path


def _safe_utf8_byte_length(code: str) -> Optional[int]:
    try:
        return len(code.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def validate_project_request_data(project_id: Any, files: Sequence[Any]) -> None:
    """Shared validation enforced across schemas, endpoints, and internal callers."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ProjectValidationError("project_id must be a non-empty string.")

    if not isinstance(files, Sequence) or isinstance(files, (str, bytes)) or len(files) == 0:
        raise ProjectValidationError("Project must include at least one Python file.")

    if len(files) > MAX_PROJECT_FILES:
        raise ProjectValidationError(
            f"Project exceeds maximum file count limit ({len(files)} > {MAX_PROJECT_FILES} files)."
        )

    seen_paths: set[str] = set()
    total_bytes = 0
    total_lines = 0

    for idx, item in enumerate(files):
        if isinstance(item, BaseModel):
            raw_path = getattr(item, "path", None)
            raw_code = getattr(item, "code", None)
        elif isinstance(item, dict):
            raw_path = item.get("path")
            raw_code = item.get("code")
        else:
            raw_path = getattr(item, "path", None)
            raw_code = getattr(item, "code", None)

        if not isinstance(raw_path, str):
            raise ProjectValidationError(f"File at index {idx} has a non-string path.")
        validated_path = validate_project_file_path(raw_path)

        if validated_path in seen_paths:
            raise ProjectValidationError(f"Duplicate file path '{validated_path}' is not allowed.")
        seen_paths.add(validated_path)

        if not isinstance(raw_code, str):
            raise ProjectValidationError(f"File '{validated_path}' must provide string source code.")

        if not is_initializer_path(validated_path) and not raw_code.strip():
            raise ProjectValidationError(
                f"Ordinary Python file '{validated_path}' cannot be empty."
            )

        byte_len = _safe_utf8_byte_length(raw_code)
        if byte_len is not None:
            total_bytes += byte_len
            if total_bytes > MAX_PROJECT_BYTES:
                raise ProjectValidationError(
                    f"Project exceeds maximum aggregate size limit ({total_bytes} > {MAX_PROJECT_BYTES} bytes)."
                )

        total_lines += len(raw_code.splitlines())
        if total_lines > MAX_PROJECT_LINES:
            raise ProjectValidationError(
                f"Project exceeds maximum aggregate line count limit ({total_lines} > {MAX_PROJECT_LINES} lines)."
            )


class ProjectFileInput(BaseModel):
    path: str = Field(..., min_length=1, description="Normalized relative POSIX path ending in .py")
    code: str = Field(..., description="UTF-8 encodable Python source code (empty allowed only for __init__.py)")

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        return validate_project_file_path(value)

    @model_validator(mode="after")
    def check_non_empty_ordinary_file(self) -> "ProjectFileInput":
        if not is_initializer_path(self.path) and not self.code.strip():
            raise ValueError(f"Ordinary Python file '{self.path}' cannot be empty.")
        return self


class ProjectAnalyzeRequest(BaseModel):
    project_id: str = Field(..., min_length=1, description="Opaque non-empty project identifier")
    files: List[ProjectFileInput] = Field(
        ...,
        min_length=1,
        max_length=MAX_PROJECT_FILES,
        description="Project Python source files",
    )

    @field_validator("project_id")
    @classmethod
    def check_project_id(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("project_id must be a non-empty string.")
        return value

    @model_validator(mode="after")
    def check_project_limits_and_paths(self) -> "ProjectAnalyzeRequest":
        validate_project_request_data(self.project_id, self.files)
        return self


class ProjectResourceUsage(BaseModel):
    file_count: int
    total_bytes: int
    total_lines: int
    total_ast_nodes: int
    max_files_limit: int = MAX_PROJECT_FILES
    max_bytes_limit: int = MAX_PROJECT_BYTES
    max_lines_limit: int = MAX_PROJECT_LINES
    max_ast_nodes_limit: int = MAX_PROJECT_AST_NODES


class ProjectFileResult(BaseModel):
    path: str
    module_name: str
    is_package_init: bool = False
    is_empty_init: bool = False
    bytes: int
    lines: int
    ast_nodes: int = 0
    success: bool
    error: Optional[SyntaxErrorInfo] = None
    analysis: Optional[AnalyzeResponse] = None


class VerifiedCrossModuleCall(BaseModel):
    caller_file: str
    caller_module: str
    caller_scope: str
    caller_line: int
    caller_col: int
    expression: str
    target_file: str
    target_module: str
    target_symbol: str
    target_kind: Literal[
        "function",
        "async_function",
        "generator",
        "async_generator",
        "class",
        "method",
        "static_method",
        "class_method",
        "property",
    ]
    target_line: int
    resolution_kind: str
    target_time_complexity: Optional[str] = None
    target_space_complexity: Optional[str] = None


class UnresolvedImportItem(BaseModel):
    source_file: str
    source_module: str
    line: int
    col_offset: int
    import_statement: str
    target_module: Optional[str] = None
    imported_name: Optional[str] = None
    category: Literal[
        "external_dependency",
        "missing_module",
        "namespace_package",
        "module_package_collision",
        "wildcard_import",
        "dynamic_import",
        "relative_beyond_top_level",
        "missing_symbol",
        "ambiguous_symbol",
        "cyclic_or_unproven",
    ]
    reason: str


class UnresolvedSymbolItem(BaseModel):
    source_file: str
    source_module: str
    line: int
    col_offset: int
    scope: str
    symbol: str
    target_module: Optional[str] = None
    reason: str


class UnresolvedProjectCallItem(BaseModel):
    source_file: str
    source_module: str
    line: int
    col_offset: int
    caller_scope: str
    call_expression: str
    category: str
    reason: str


class ModuleDependencyEdge(BaseModel):
    source_file: str
    source_module: str
    target_file: Optional[str] = None
    target_module: str
    line: int
    import_kind: Literal["import", "from_import"]
    resolved: bool


class ProjectAggregateStatistics(BaseModel):
    total_files: int = 0
    parsed_files: int = 0
    failed_files: int = 0
    package_count: int = 0
    initializer_count: int = 0
    total_functions: int = 0
    total_classes: int = 0
    total_loops: int = 0
    total_conditionals: int = 0
    total_operations: int = 0
    total_comprehensions: int = 0
    verified_cross_module_call_count: int = 0
    unresolved_import_count: int = 0
    unresolved_symbol_count: int = 0
    unresolved_call_count: int = 0
    external_dependency_count: int = 0
    cyclic_import_groups: List[List[str]] = Field(default_factory=list)


class ProjectAnalyzeResponse(BaseModel):
    success: bool
    project_id: str
    analysis_status: Literal["COMPLETE", "PARTIAL", "FAILED"]
    analysis_complete: bool
    project_complexity_computed: bool = False
    persistence_status: Literal["skipped"] = "skipped"
    resource_usage: ProjectResourceUsage
    files: List[ProjectFileResult] = Field(default_factory=list)
    module_dependencies: List[ModuleDependencyEdge] = Field(default_factory=list)
    verified_calls: List[VerifiedCrossModuleCall] = Field(default_factory=list)
    unresolved_imports: List[UnresolvedImportItem] = Field(default_factory=list)
    unresolved_symbols: List[UnresolvedSymbolItem] = Field(default_factory=list)
    unresolved_calls: List[UnresolvedProjectCallItem] = Field(default_factory=list)
    statistics: ProjectAggregateStatistics = Field(default_factory=ProjectAggregateStatistics)
    limitations: List[str] = Field(default_factory=list)
    errors: List[Dict[str, Any]] = Field(default_factory=list)
