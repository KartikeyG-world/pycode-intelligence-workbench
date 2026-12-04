from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.models import AnalysisResult, CodeSubmission, User
from app.schemas.project import (
    HistoryItemResponse,
    HistoryDetailResponse,
    HistoryCompareRequest,
    HistoryComparisonResponse,
)
from app.services.comparison_service import ComparisonService

router = APIRouter(prefix="/history", tags=["History"])


@router.get("", response_model=List[HistoryItemResponse], summary="Retrieve analysis history")
def get_history(
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    results = (
        db.query(AnalysisResult)
        .join(CodeSubmission, AnalysisResult.submission_id == CodeSubmission.id)
        .filter(CodeSubmission.user_id == current_user.id)
        .order_by(desc(AnalysisResult.created_at))
        .limit(max(1, min(limit, 100))).all()
    )
    items = []
    for result in results:
        sub = result.submission
        snippet = (sub.code[:120] + "...") if sub and len(sub.code) > 120 else (sub.code if sub else "")
        items.append(HistoryItemResponse(
            id=result.id, submission_id=result.submission_id,
            title=sub.title if sub else "Untitled", code_snippet=snippet,
            time_complexity=result.time_complexity, space_complexity=result.space_complexity,
            confidence=result.confidence, created_at=result.created_at,
        ))
    return items


def _get_owned_analysis(
    db: Session, identifier: str, user_id: str, record_label: str
) -> AnalysisResult:
    """Resolve a comparison identifier only when its submission belongs to the caller."""
    result = (
        db.query(AnalysisResult)
        .join(CodeSubmission, AnalysisResult.submission_id == CodeSubmission.id)
        .filter(
            CodeSubmission.user_id == user_id,
            (AnalysisResult.submission_id == identifier) | (AnalysisResult.id == identifier),
        )
        .first()
    )
    if result is None:
        # Do not reveal whether an inaccessible record exists.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{record_label} analysis record not found.",
        )
    return result


@router.post("/compare", response_model=HistoryComparisonResponse, summary="Compare two historical analysis runs")
def compare_history_records(
    request: HistoryCompareRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    base_result = _get_owned_analysis(
        db, request.base_submission_id, current_user.id, "Base"
    )
    target_result = _get_owned_analysis(
        db, request.target_submission_id, current_user.id, "Target"
    )
    return ComparisonService.compare_records(base_result, target_result)


@router.get("/compare", response_model=HistoryComparisonResponse, summary="Compare two historical analysis runs via query parameters")
def compare_history_records_get(
    base_id: str,
    target_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return compare_history_records(
        HistoryCompareRequest(base_submission_id=base_id, target_submission_id=target_id),
        db=db,
        current_user=current_user,
    )


@router.get("/{submission_id}", response_model=HistoryDetailResponse, summary="Retrieve detailed past analysis")
def get_history_detail(submission_id: str, db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    result = (
        db.query(AnalysisResult)
        .join(CodeSubmission, AnalysisResult.submission_id == CodeSubmission.id)
        .filter(AnalysisResult.submission_id == submission_id,
                CodeSubmission.user_id == current_user.id).first()
    )
    if not result:
        raise HTTPException(status_code=404, detail="Analysis result not found.")
    sub = result.submission
    return HistoryDetailResponse(
        id=result.id, submission_id=result.submission_id,
        title=sub.title if sub else "Untitled", code=sub.code if sub else "",
        time_complexity=result.time_complexity, space_complexity=result.space_complexity,
        confidence=result.confidence, complexity_reasoning=result.complexity_reasoning,
        statistics=result.statistics, structure=result.structure, graph_data=result.graph_data,
        detected_patterns=result.detected_patterns,
        optimization_suggestions=result.optimization_suggestions,
        comparison_snapshot=result.comparison_snapshot,
        created_at=result.created_at,
    )


@router.delete("/{submission_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete an analysis record")
def delete_history_item(submission_id: str, db: Session = Depends(get_db),
                        current_user: User = Depends(get_current_user)):
    submission = db.query(CodeSubmission).filter(
        CodeSubmission.id == submission_id, CodeSubmission.user_id == current_user.id
    ).first()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found.")
    db.delete(submission)
    db.commit()
    return None
