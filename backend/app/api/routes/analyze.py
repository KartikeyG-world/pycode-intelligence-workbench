import logging
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.models import User
from app.schemas.analysis import AnalyzeRequest, AnalyzeResponse
from app.services.analysis_service import AnalysisService

router = APIRouter(prefix="/analyze", tags=["Analysis"])
analysis_service = AnalysisService()
logger = logging.getLogger(__name__)


@router.post("", response_model=AnalyzeResponse, summary="Analyze Python source code statically")
def analyze_code(payload: AnalyzeRequest, db: Session = Depends(get_db),
                 current_user: User = Depends(get_current_user)):
    if not payload.code.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Source code cannot be empty.")
    try:
        return analysis_service.analyze_code(payload, db=db, user=current_user)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected internal error during static analysis")
        raise HTTPException(status_code=500, detail="An unexpected internal error occurred during static analysis.")
