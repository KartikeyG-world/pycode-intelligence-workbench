import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db.database import get_db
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
    db: Session = Depends(get_db)
):
    if not payload.code.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source code cannot be empty."
        )

    try:
        result = analysis_service.analyze_code(payload, db=db)
        return result
    except Exception:
        logger.exception("Unexpected internal error during static analysis")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected internal error occurred during static analysis."
        )


@router.post(
    "/project",
    response_model=ProjectAnalyzeResponse,
    summary="Analyze a bounded Python project without executing submitted code",
)
def analyze_project(payload: ProjectAnalyzeRequest):
    try:
        return project_analyzer.analyze(
            [item.model_dump() for item in payload.files],
            project_id=payload.project_id,
        )
    except ProjectInputError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except Exception:
        logger.exception("Unexpected internal error during project analysis")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected internal error occurred during project analysis.",
        )
