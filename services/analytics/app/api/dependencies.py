from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings
from app.infrastructure.php_client import PHPClient, PHPClientError, PHPNotFoundError

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(slots=True)
class CurrentUser:
    user_id: int | str
    role: str
    company_id: int | None
    is_admin: bool
    raw_token: str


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
    path = Path(key_path)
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


async def get_php_client() -> AsyncIterator[PHPClient]:
    client = PHPClient(
        base_url=os.getenv("PHP_API_URL", settings.php_api_url),
        verify_ssl=_get_php_api_verify_ssl(),
    )
    await client.connect()
    try:
        yield client
    finally:
        await client.close()


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CurrentUser:
    """Validate RS256 Bearer JWT, public key, aud and client_id."""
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

    user_id = payload.get("sub") or payload.get("user_id") or payload.get("id")
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token payload missing user identifier",
        )

    return CurrentUser(
        user_id=user_id,
        role=str(payload.get("role", "user")),
        company_id=payload.get("company_id"),
        is_admin=_extract_is_admin(payload),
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


def _is_member_of(user_id: int | str, members: list[dict[str, Any]]) -> bool:
    target = str(user_id)
    for member in members:
        member_uid = member.get("userId") or member.get("user_id") or member.get("id")
        if member_uid is not None and str(member_uid) == target:
            return True
    return False


async def verify_project_access(
    projectId: int,
    current_user: CurrentUser = Depends(get_current_user),
    php_client: PHPClient = Depends(get_php_client),
) -> CurrentUser:
    """Verify project existence (404) and user membership (403)."""
    try:
        await php_client.get_project(projectId, token=current_user.raw_token)
        if current_user.is_admin:
            return current_user
        members = await php_client.get_project_members(projectId, token=current_user.raw_token)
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
    """Verify board existence (404) and user membership in its project (403)."""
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
