from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path as FilePath
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Path, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.exception_handlers import BadRequestError, EntityNotFoundError
from app.config import settings
from app.infrastructure.php_client import (
    PHPClient,
    PHPClientError,
    PHPForbiddenError,
    PHPNotFoundError,
    PHPUnauthorizedError,
)
from app.schemas import PeriodParams, validate_period

bearer_scheme = HTTPBearer(auto_error=False)
_ADMIN_ROLE_NAMES = frozenset({"admin", "superadmin"})


@dataclass(slots=True)
class CurrentUser:
    user_id: int | str
    role: str
    company_id: int | None
    is_admin: bool
    raw_token: str
    passport_id: int | str | None = None


def _get_jwt_algorithm() -> str:
    return os.getenv("JWT_ALGORITHM", settings.jwt_algorithm)


def _get_expected_client_id() -> str:
    return os.getenv("OAUTH2_CLIENT_ID") or os.getenv("JWT_AUDIENCE") or settings.oauth2_client_id


def _get_php_api_verify_ssl() -> bool:
    raw = os.getenv("PHP_API_VERIFY_SSL")
    if raw is None:
        return settings.php_api_verify_ssl
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_verification_key() -> str:
    inline_key = os.getenv("JWT_PUBLIC_KEY", settings.jwt_public_key).strip()
    if inline_key:
        return inline_key.replace("\\n", "\n")

    key_path: str = (
        os.getenv("OAUTH2_PUBLIC_KEY_PATH")
        or os.getenv("JWT_PUBLIC_KEY_PATH")
        or settings.oauth2_public_key_path
    )
    path = FilePath(key_path)
    if not path.is_file():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="OAuth public key is not configured or unreadable",
        )
    return path.read_text(encoding="utf-8")


def _extract_is_admin(payload: dict[str, Any]) -> bool:
    if payload.get("is_admin") is True:
        return True
    role = str(payload.get("role", "")).lower()
    if role in {"admin", "superadmin", "owner"}:
        return True
    roles = payload.get("roles")
    if isinstance(roles, list):
        return any(str(r).lower() in {"admin", "superadmin", "owner"} for r in roles)
    return False


def _is_admin_role_name(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _ADMIN_ROLE_NAMES


def _extract_php_user_is_admin(user: dict[str, Any]) -> bool:
    roles = user.get("roles")
    if not isinstance(roles, list):
        return False
    for role in roles:
        if _is_admin_role_name(role):
            return True
        if isinstance(role, dict):
            candidates: list[Any] = [
                role.get("name"),
                role.get("slug"),
                role.get("code"),
                role.get("role_name"),
                role.get("roleName"),
            ]
            nested = role.get("role")
            if isinstance(nested, dict):
                candidates.extend([nested.get("name"), nested.get("slug"), nested.get("code")])
            if any(_is_admin_role_name(c) for c in candidates):
                return True
    return False


def _extract_php_user_role_ids(user: dict[str, Any]) -> list[int]:
    roles = user.get("roles")
    if not isinstance(roles, list):
        return []
    role_ids: list[int] = []
    seen: set[int] = set()
    for role in roles:
        if not isinstance(role, dict):
            continue
        raw_role_id = role.get("role_id")
        if raw_role_id is None:
            raw_role_id = role.get("roleId")
        if raw_role_id is None or isinstance(raw_role_id, bool):
            continue
        try:
            role_id = int(raw_role_id)
        except (TypeError, ValueError):
            continue
        if role_id not in seen:
            seen.add(role_id)
            role_ids.append(role_id)
    return role_ids


async def _resolve_php_user_is_admin(
    user: dict[str, Any],
    php_client: PHPClient,
    token: str,
) -> bool:
    if _extract_php_user_is_admin(user):
        return True

    for role_id in _extract_php_user_role_ids(user):
        try:
            role_data = await php_client.get_role(role_id, token=token)
        except (PHPNotFoundError, PHPForbiddenError):
            continue
        if any(_is_admin_role_name(role_data.get(key)) for key in ("name", "slug", "code")):
            return True

    return False


def create_php_client() -> PHPClient:
    """Создаёт экземпляр PHPClient с актуальными настройками подключения к PHP API."""
    return PHPClient(
        base_url=os.getenv("PHP_API_URL", settings.php_api_url),
        verify_ssl=_get_php_api_verify_ssl(),
    )


async def get_php_client() -> AsyncIterator[PHPClient]:
    client = create_php_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.close()


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    php_client: PHPClient = Depends(get_php_client),
) -> CurrentUser:
    """Validate RS256 Bearer JWT and resolve Passport sub to local PHP users.id and roles."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
        )

    token = credentials.credentials
    expected_client_id = _get_expected_client_id()
    verification_key = _get_verification_key()

    try:
        payload: dict[str, Any] = jwt.decode(
            token,
            verification_key,
            algorithms=[_get_jwt_algorithm()],
            audience=expected_client_id,
            options={"require": ["exp", "aud"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc

    client_id = payload.get("client_id")
    if client_id is not None and str(client_id) != expected_client_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Access token was issued for another client",
        )

    passport_sub = payload.get("sub") or payload.get("user_id") or payload.get("id")
    if passport_sub is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token payload missing user identifier",
        )

    try:
        local_user = await php_client.get_user_by_passport_id(passport_sub, token=token)
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied while resolving authenticated user",
        ) from exc
    except PHPNotFoundError as exc:
        raise EntityNotFoundError("User", passport_sub) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to resolve local user from PHP backend",
        ) from exc

    if local_user is None or local_user.get("id") is None:
        raise EntityNotFoundError("User", passport_sub)

    local_user_id: int | str = local_user["id"]
    is_admin = _extract_is_admin(payload)
    if not is_admin:
        try:
            is_admin = await _resolve_php_user_is_admin(local_user, php_client, token)
        except PHPUnauthorizedError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token",
            ) from exc
        except PHPClientError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Unable to resolve user roles from PHP backend",
            ) from exc

    role = str(payload.get("role") or ("admin" if is_admin else "user"))

    return CurrentUser(
        user_id=local_user_id,
        passport_id=passport_sub,
        role=role,
        company_id=payload.get("company_id"),
        is_admin=is_admin,
        raw_token=token,
    )


async def require_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Require admin privileges for system analytics and rebuild endpoints."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


async def verify_user_access(
    userId: int = Path(..., ge=1),
    current_user: CurrentUser = Depends(get_current_user),
    php_client: PHPClient = Depends(get_php_client),
) -> CurrentUser:
    """Verify user analytics access: self, or admin with PHP existence check (404)."""
    if str(current_user.user_id) == str(userId):
        return current_user
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to user analytics",
        )
    try:
        user_data = await php_client.get_user(userId, token=current_user.raw_token)
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to user analytics",
        ) from exc
    except PHPNotFoundError as exc:
        raise EntityNotFoundError("User", userId) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify user existence in PHP backend",
        ) from exc
    if not user_data or user_data.get("id") is None:
        raise EntityNotFoundError("User", userId)
    return current_user


def _is_member_of(user_id: int | str, members: list[dict[str, Any]]) -> bool:
    target = str(user_id)
    for member in members:
        member_uid = member.get("userId") or member.get("user_id") or member.get("id")
        if member_uid is not None and str(member_uid) == target:
            return True
    return False


async def verify_project_access(
    projectId: int = Path(..., ge=1),
    current_user: CurrentUser = Depends(get_current_user),
    php_client: PHPClient = Depends(get_php_client),
) -> CurrentUser:
    """Verify project existence (404) and user membership (403) by local users.id."""
    try:
        await php_client.get_project(projectId, token=current_user.raw_token)
        if current_user.is_admin:
            return current_user
        members = await php_client.get_project_members(projectId, token=current_user.raw_token)
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not a member of this project",
        ) from exc
    except PHPNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project {projectId} not found",
        ) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify project permissions",
        ) from exc

    if not _is_member_of(current_user.user_id, members):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not a member of this project",
        )
    return current_user


async def verify_board_access(
    boardId: int,
    current_user: CurrentUser = Depends(get_current_user),
    php_client: PHPClient = Depends(get_php_client),
) -> CurrentUser:
    """Verify board existence (404) and user membership in its project (403) by local users.id."""
    try:
        board = await php_client.get_board(boardId, token=current_user.raw_token)
        if current_user.is_admin:
            return current_user
        project_id = board.get("projectId") or board.get("project_id")
        if project_id is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Board {boardId} not found",
            )
        members = await php_client.get_project_members(
            int(project_id),
            token=current_user.raw_token,
        )
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User has no access to this board",
        ) from exc
    except PHPNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Board {boardId} not found",
        ) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify board permissions",
        ) from exc

    if not _is_member_of(current_user.user_id, members):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User has no access to this board",
        )
    return current_user


@dataclass(slots=True)
class CompanyAccessContext:
    """Company access context with preloaded metadata and members."""

    user: CurrentUser
    company: dict[str, Any]
    members: list[dict[str, Any]]


async def verify_company_access(
    companyId: int,
    current_user: CurrentUser = Depends(get_current_user),
    php_client: PHPClient = Depends(get_php_client),
) -> CompanyAccessContext:
    """Verify company existence (404) and user membership (403) without duplicate PHP calls."""
    try:
        company = await php_client.get_company(companyId, token=current_user.raw_token)
        members = await php_client.get_company_members(companyId, token=current_user.raw_token)
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not a member of this company",
        ) from exc
    except PHPNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Company {companyId} not found",
        ) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify company permissions",
        ) from exc

    if not current_user.is_admin:
        owner_id = company.get("ownerId")
        if owner_id is None:
            owner_id = company.get("owner_id")
        is_owner = owner_id is not None and str(owner_id) == str(current_user.user_id)
        if not is_owner and not _is_member_of(current_user.user_id, members):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User is not a member of this company",
            )

    return CompanyAccessContext(user=current_user, company=company, members=members)


def get_period_params(
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    period_start: date | None = Query(default=None, include_in_schema=False),
    period_end: date | None = Query(default=None, include_in_schema=False),
) -> PeriodParams:
    """Extract and validate period query parameters (camelCase and snake_case)."""
    if periodStart is not None and period_start is not None and periodStart != period_start:
        raise BadRequestError("Conflicting periodStart and period_start values")
    if periodEnd is not None and period_end is not None and periodEnd != period_end:
        raise BadRequestError("Conflicting periodEnd and period_end values")
    resolved_start = periodStart if periodStart is not None else period_start
    resolved_end = periodEnd if periodEnd is not None else period_end
    validate_period(resolved_start, resolved_end)
    return PeriodParams(periodStart=resolved_start, periodEnd=resolved_end)
