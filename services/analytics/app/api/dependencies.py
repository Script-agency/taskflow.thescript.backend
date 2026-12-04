from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(slots=True)
class CurrentUser:
    user_id: int | str
    role: str
    company_id: int | None
    is_admin: bool
    raw_token: str


def _get_jwt_secret() -> str:
    return os.getenv("JWT_SECRET", "dev-secret-change-me")


def _get_jwt_algorithm() -> str:
    return os.getenv("JWT_ALGORITHM", "HS256")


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


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CurrentUser:
    """Проверяет Bearer JWT-токен входящего запроса. При ошибке возвращает 401."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
        )

    token = credentials.credentials
    try:
        payload = jwt.decode(
            token,
            _get_jwt_secret(),
            algorithms=[_get_jwt_algorithm()],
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
    """Проверяет роль admin для системной аналитики и rebuild. Иначе возвращает 403."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user