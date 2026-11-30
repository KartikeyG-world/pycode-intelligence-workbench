import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, desc, or_
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.models import AnalysisResult, CodeSubmission
from app.schemas.project import (
    HistoryItemResponse,
    HistoryDetailResponse,
    HistoryCompareRequest,
    HistoryComparisonResponse,
    HistoryPageResponse,
)
from app.services.comparison_service import ComparisonService

router = APIRouter(prefix="/history", tags=["History"])


def _encode_history_cursor(created_at: datetime, record_id: str) -> str:
    payload = json.dumps(
        {"created_at": created_at.astimezone(timezone.utc).isoformat(), "id": record_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_history_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError("Invalid cursor length")
        padded = cursor + ("=" * (-len(cursor) % 4))
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(payload, dict) or set(payload) != {"created_at", "id"}:
            raise ValueError("Invalid cursor payload")
        created_at = datetime.fromisoformat(payload["created_at"])
        record_id = payload["id"]
        if created_at.tzinfo is None or not isinstance(record_id, str) or not record_id:
            raise ValueError("Invalid cursor values")
        return created_at.astimezone(timezone.utc), record_id
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="Invalid history cursor.")


def _history_item(result: AnalysisResult) -> HistoryItemResponse:
    submission = result.submission
    code = submission.code if submission else ""
    snippet = (code[:120] + "...") if len(code) > 120 else code
    return HistoryItemResponse(
        id=result.id,
        submission_id=result.submission_id,
        title=submission.title if submission else "Untitled",
        code_snippet=snippet,
        time_complexity=result.time_complexity,
        space_complexity=result.space_complexity,
        confidence=result.confidence,
        created_at=result.created_at,
    )


@router.get("", summary="Retrieve analysis history")
def get_history(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: Optional[str] = Query(default=None, description="Opaque cursor from the previous page."),
    paginated: bool = Query(default=False, description="Opt in to the cursor-paginated response envelope."),
    db: Session = Depends(get_db),
):
    """Return the legacy array by default or a bounded cursor page when requested."""
    query = db.query(AnalysisResult).join(
        CodeSubmission, AnalysisResult.submission_id == CodeSubmission.id
    )
    if cursor is not None:
        cursor_created_at, cursor_id = _decode_history_cursor(cursor)
        query = query.filter(
            or_(
                AnalysisResult.created_at < cursor_created_at,
                and_(
                    AnalysisResult.created_at == cursor_created_at,
                    AnalysisResult.id < cursor_id,
                ),
            )
        )

    page_mode = paginated or cursor is not None
    results = (
        query
        .order_by(desc(AnalysisResult.created_at), desc(AnalysisResult.id))
        .limit(limit + 1 if page_mode else limit)
        .all()
    )
    if not page_mode:
        return [_history_item(result) for result in results]

    has_more = len(results) > limit
    page_results = results[:limit]
    next_cursor = (
        _encode_history_cursor(page_results[-1].created_at, page_results[-1].id)
        if has_more and page_results
        else None
    )
    return HistoryPageResponse(
        items=[_history_item(result) for result in page_results],
        next_cursor=next_cursor,
    )

@router.post("/compare", response_model=HistoryComparisonResponse, summary="Compare two historical analysis runs")
def compare_history_records(
    request: HistoryCompareRequest,
    db: Session = Depends(get_db),
):
    base_result = (
        db.query(AnalysisResult)
        .filter(AnalysisResult.submission_id == request.base_submission_id)
        .first()
    )
    if not base_result:
        base_result = db.query(AnalysisResult).filter(AnalysisResult.id == request.base_submission_id).first()

    if not base_result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Base analysis record '{request.base_submission_id}' not found.",
        )

    target_result = (
        db.query(AnalysisResult)
        .filter(AnalysisResult.submission_id == request.target_submission_id)
        .first()
    )
    if not target_result:
        target_result = db.query(AnalysisResult).filter(AnalysisResult.id == request.target_submission_id).first()

    if not target_result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Target analysis record '{request.target_submission_id}' not found.",
        )

    return ComparisonService.compare_records(base_result, target_result)


@router.get("/compare", response_model=HistoryComparisonResponse, summary="Compare two historical analysis runs via query parameters")
def compare_history_records_get(
    base_id: str,
    target_id: str,
    db: Session = Depends(get_db),
):
    return compare_history_records(
        HistoryCompareRequest(base_submission_id=base_id, target_submission_id=target_id),
        db=db,
    )


@router.get("/{submission_id}", response_model=HistoryDetailResponse, summary="Retrieve detailed past analysis")
def get_history_detail(submission_id: str, db: Session = Depends(get_db)):
    result = (
        db.query(AnalysisResult)
        .filter(AnalysisResult.submission_id == submission_id)
        .first()
    )
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analysis result not found."
        )

    sub = result.submission
    return HistoryDetailResponse(
        id=result.id,
        submission_id=result.submission_id,
        title=sub.title if sub else "Untitled",
        code=sub.code if sub else "",
        time_complexity=result.time_complexity,
        space_complexity=result.space_complexity,
        confidence=result.confidence,
        complexity_reasoning=result.complexity_reasoning,
        statistics=result.statistics,
        structure=result.structure,
        graph_data=result.graph_data,
        detected_patterns=result.detected_patterns,
        optimization_suggestions=result.optimization_suggestions,
        comparison_snapshot=result.comparison_snapshot,
        created_at=result.created_at,
    )


@router.delete("/{submission_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete an analysis record")
def delete_history_item(submission_id: str, db: Session = Depends(get_db)):
    submission = (
        db.query(CodeSubmission)
        .filter(CodeSubmission.id == submission_id)
        .first()
    )
    if not submission:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Submission not found."
        )
    db.delete(submission)
    db.commit()
    return None
