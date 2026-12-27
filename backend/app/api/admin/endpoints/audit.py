# Pyright cannot model runtime scalar values on this module's legacy SQLAlchemy
# declarative Column attributes. Remove these overrides with Mapped[].
# pyright: reportGeneralTypeIssues=false, reportArgumentType=false
"""Audit log viewing endpoints."""

import json
import time
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_audit_log_service,
    get_current_superadmin,
    get_allowed_resource_ids,
    get_current_user_from_jwt,
)
from app.core.database import get_db
from app.models.audit_log import AuditAction, AuditLog
from app.models.token import APIToken
from app.models.user import User, UserRole
from app.services.audit_log import AuditLogService

ACTIVITY_ACTIONS = [
    AuditAction.ADMIN_CREATED,
    AuditAction.ADMIN_UPDATED,
    AuditAction.ADMIN_DELETED,
    AuditAction.TOKEN_CREATED,
    AuditAction.TOKEN_UPDATED,
    AuditAction.TOKEN_DELETED,
    AuditAction.TEAM_CREATED,
    AuditAction.TEAM_UPDATED,
    AuditAction.TEAM_DELETED,
    AuditAction.TEAM_MEMBER_ADDED,
    AuditAction.TEAM_MEMBER_REMOVED,
    AuditAction.TEAM_MEMBER_UPDATED,
    AuditAction.MODEL_UPDATED,
    AuditAction.ALERT_RULE_CREATED,
    AuditAction.ALERT_RULE_UPDATED,
    AuditAction.ALERT_RULE_DELETED,
]

_super_admin_cache: tuple[float, list] = (0.0, [])
_SUPER_ADMIN_CACHE_TTL = 60


async def _get_super_admin_ids(db: AsyncSession) -> list:
    global _super_admin_cache
    now = time.time()
    if now - _super_admin_cache[0] < _SUPER_ADMIN_CACHE_TTL:
        return _super_admin_cache[1]
    result = await db.execute(select(User.id).where(User.role == UserRole.SUPER_ADMIN))
    ids = [row.id for row in result]
    _super_admin_cache = (now, ids)
    return ids


def activity_scope_filters(user: User) -> list:
    """Hide activity on keys and teams outside the caller's permission scope.

    Every api_token entry carries the key's ID, and team entries carry member
    key names/IDs. A scoped admin must not learn IDs of keys they cannot
    manage, so those entries are limited to resources in the caller's scope,
    keys the caller owns, and actions the caller performed.
    """
    if user.role in (UserRole.SUPER_ADMIN, UserRole.VIEWER):
        return []

    filters = []
    key_scope = get_allowed_resource_ids(user, "manage_api_keys")
    if key_scope is not None:
        owned_keys = select(cast(APIToken.id, String)).where(
            APIToken.user_id == user.id
        )
        filters.append(
            or_(
                AuditLog.resource_type.is_(None),
                AuditLog.resource_type != "api_token",
                AuditLog.user_id == user.id,
                AuditLog.resource_id.in_(key_scope),
                AuditLog.resource_id.in_(owned_keys),
            )
        )
    team_scope = get_allowed_resource_ids(user, "manage_teams")
    if team_scope is not None:
        filters.append(
            or_(
                AuditLog.resource_type.is_(None),
                AuditLog.resource_type != "team",
                AuditLog.user_id == user.id,
                AuditLog.resource_id.in_(team_scope),
            )
        )
    return filters


_KEY_ID_DETAIL_FIELDS = ("token_id", "from_token_id", "to_token_id")


def redact_key_ids(details: str | None, visible_key_ids: set[str] | None) -> str | None:
    """Blank key IDs in an entry's details that the caller may not see.

    Model and team-transfer entries name keys in ``details`` rather than in
    ``resource_id``, so the row filter alone does not hide them.
    ``visible_key_ids`` of None means the caller sees every key.
    """
    if not details or visible_key_ids is None:
        return details
    try:
        data = json.loads(details)
    except ValueError:
        return details
    if not isinstance(data, dict):
        return details
    changed = False
    for field in _KEY_ID_DETAIL_FIELDS:
        value = data.get(field)
        if value is not None and str(value) not in visible_key_ids:
            data[field] = None
            changed = True
    return json.dumps(data) if changed else details


router = APIRouter()


class AuditLogResponse(BaseModel):
    """Single audit log entry response."""

    id: str
    user_id: str | None
    action: str
    success: bool
    details: str | None
    error_message: str | None
    ip_address: str | None
    user_agent: str | None
    resource_type: str | None
    resource_id: str | None
    created_at: datetime

    class Config:
        from_attributes = True


class PaginatedAuditLogsResponse(BaseModel):
    """Paginated audit logs response."""

    items: list[AuditLogResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class AuditSummaryResponse(BaseModel):
    """Audit activity summary response."""

    total: int
    success_count: int
    failure_count: int
    action_counts: dict[str, int]


@router.get("", response_model=PaginatedAuditLogsResponse)
async def list_audit_logs(
    current_user: User = Depends(get_current_superadmin),
    audit_service: AuditLogService = Depends(get_audit_log_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user_id: UUID | None = None,
    action: AuditAction | None = None,
    success: bool | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
):
    """
    List audit logs with pagination and optional filters.

    - **page**: Page number (1-based)
    - **page_size**: Items per page (max 200)
    - **user_id**: Filter by user ID
    - **action**: Filter by action type
    - **success**: Filter by success/failure
    - **start_date**: Filter from date
    - **end_date**: Filter to date
    """
    logs, total = await audit_service.get_audit_logs(
        page=page,
        page_size=page_size,
        user_id=user_id,
        action=action,
        success=success,
        start_date=start_date,
        end_date=end_date,
    )

    total_pages = (total + page_size - 1) // page_size if total > 0 else 0

    items = [
        AuditLogResponse(
            id=str(log.id),
            user_id=str(log.user_id) if log.user_id else None,
            action=log.action.value,
            success=log.success,
            details=log.details,
            error_message=log.error_message,
            ip_address=log.ip_address,
            user_agent=log.user_agent,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            created_at=log.created_at,
        )
        for log in logs
    ]

    return PaginatedAuditLogsResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/summary", response_model=AuditSummaryResponse)
async def get_audit_summary(
    current_user: User = Depends(get_current_superadmin),
    audit_service: AuditLogService = Depends(get_audit_log_service),
    start_date: datetime | None = None,
    end_date: datetime | None = None,
):
    """
    Get audit activity summary with counts by action type and success/failure breakdown.

    - **start_date**: Filter from date
    - **end_date**: Filter to date
    """
    summary = await audit_service.get_audit_summary(
        start_date=start_date,
        end_date=end_date,
    )

    return AuditSummaryResponse(**summary)


class ActivityItem(BaseModel):
    """Simplified activity entry visible to all admins."""

    id: str
    user_id: str | None
    user_email: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    details: str | None
    created_at: datetime


class PaginatedActivityResponse(BaseModel):
    """Paginated activity feed response."""

    items: list[ActivityItem]
    total: int
    page: int
    page_size: int
    total_pages: int


@router.get("/activity", response_model=PaginatedActivityResponse)
async def list_activity(
    current_user: User = Depends(get_current_user_from_jwt),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    days: int = Query(7, ge=1, le=30),
):
    """
    Activity feed visible to all admins.
    Shows only management operations (token/team/model/admin CRUD). Scoped
    admins only see key and team entries within their permission scope.
    """
    start_date = datetime.utcnow() - timedelta(days=days)

    filters = [
        AuditLog.action.in_(ACTIVITY_ACTIONS),
        AuditLog.created_at >= start_date,
    ]

    if current_user.role not in (UserRole.SUPER_ADMIN, UserRole.VIEWER):
        super_admin_ids = await _get_super_admin_ids(db)
        if super_admin_ids:
            filters.append(AuditLog.user_id.notin_(super_admin_ids))
    filters.extend(activity_scope_filters(current_user))

    base_filter = tuple(filters)

    total_result = await db.execute(select(func.count(AuditLog.id)).where(*base_filter))
    total = total_result.scalar() or 0

    offset = (page - 1) * page_size
    result = await db.execute(
        select(AuditLog)
        .where(*base_filter)
        .order_by(AuditLog.created_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    logs = list(result.scalars().all())

    total_pages = (total + page_size - 1) // page_size if total > 0 else 0

    # Batch load user emails
    user_ids = {log.user_id for log in logs if log.user_id}
    email_map: dict[str, str] = {}
    if user_ids:
        result = await db.execute(
            select(User.id, User.email).where(User.id.in_(user_ids))
        )
        email_map = {str(row.id): row.email for row in result}

    # Key IDs the caller may see inside entry details (None = all).
    visible_key_ids: set[str] | None = None
    if current_user.role not in (UserRole.SUPER_ADMIN, UserRole.VIEWER):
        key_scope = get_allowed_resource_ids(current_user, "manage_api_keys")
        if key_scope is not None:
            owned = await db.execute(
                select(APIToken.id).where(APIToken.user_id == current_user.id)
            )
            visible_key_ids = {str(k) for k in key_scope} | {
                str(row.id) for row in owned
            }

    items = [
        ActivityItem(
            id=str(log.id),
            user_id=str(log.user_id) if log.user_id else None,
            user_email=email_map.get(str(log.user_id)) if log.user_id else None,
            action=log.action.value,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            details=(
                log.details
                if log.user_id == current_user.id
                else redact_key_ids(log.details, visible_key_ids)
            ),
            created_at=log.created_at,
        )
        for log in logs
    ]

    return PaginatedActivityResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )
