"""JSON analytics endpoints consumed by Chart.js."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth import ProjectAccess, require_project_access
from app.database import get_db
from app.schemas import ProjectAnalytics
from app.services.analytics import project_analytics

router = APIRouter(prefix="/api", tags=["analytics"])


@router.get("/projects/{project_id}/analytics", response_model=ProjectAnalytics)
def get_project_analytics(
    access: ProjectAccess = Depends(require_project_access),
    db: Session = Depends(get_db),
) -> ProjectAnalytics:
    # Team-wide workload is management information; workforce members see only their own tasks.
    if not access.can_manage:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Analytics are available to managers and admins.")
    return project_analytics(db, access.project)
