import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.models import Project, User
from app.schemas.analysis import AnalyzeRequest, AnalyzeResponse
from app.schemas.project_analysis import ProjectAnalyzeRequest, ProjectAnalyzeResponse
from app.analyzers.project_analyzer import ProjectAnalyzer, ProjectInputError
from app.services.analysis_service import AnalysisService

router = APIRouter(prefix="/analyze", tags=["Analysis"])
analysis_service = AnalysisService()
project_analyzer = ProjectAnalyzer()
logger = logging.getLogger(__name__)


@router.post("", response_model=AnalyzeResponse, summary="Analyze Python source code statically")
def analyze_code(
    payload: AnalyzeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not payload.code.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source code cannot be empty.",
        )
    try:
        return analysis_service.analyze_code(payload, db=db, user=current_user)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected internal error during static analysis")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected internal error occurred during static analysis.",
        )


@router.post(
    "/project",
    response_model=ProjectAnalyzeResponse,
    summary="Analyze a bounded Python project without executing submitted code",
)
def analyze_project(
    payload: ProjectAnalyzeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Treat missing and foreign-owned IDs identically to avoid disclosing
    # whether a project belonging to another account exists.
    project = (
        db.query(Project)
        .filter(Project.id == payload.project_id, Project.user_id == current_user.id)
        .first()
    )
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    try:
        return project_analyzer.analyze(
            [item.model_dump() for item in payload.files],
            project_id=payload.project_id,
        )
    except ProjectInputError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    except Exception:
        logger.exception("Unexpected internal error during project analysis")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected internal error occurred during project analysis.",
        )
