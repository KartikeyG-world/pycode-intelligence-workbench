from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class ProjectFileInput(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    code: str = Field(..., min_length=1)

    model_config = ConfigDict(extra="forbid")


class ProjectAnalyzeRequest(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=255)
    files: list[ProjectFileInput] = Field(..., min_length=1, max_length=50)

    model_config = ConfigDict(extra="forbid")


class ProjectAnalyzeResponse(BaseModel):
    success: bool
    project_id: str
    file_count: int
    resource_usage: dict[str, int]
    project_statistics: dict[str, int]
    files: list[dict[str, Any]]
    imports: list[dict[str, Any]]
    inter_module_calls: list[dict[str, Any]]
    unresolved: list[dict[str, Any]]
    analysis_complete: bool
    analysis_status: str
    limitations: list[str]
