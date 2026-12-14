from typing import Any, Dict, Optional

def success(
    data: Any = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "success": True,
        "data": data,
        "error": None,
        "meta": meta or {},
    }

def error(
    code: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "success": False,
        "data": None,
        "error": {
            "code": code,
            "message": message,
            "details": details,
        },
        "meta": {},
    }

def health_response(
    status: str = "ok",
    version: str = "1.1.0",
) -> Dict[str, Any]:
    return {
        "success": True,
        "data": {
            "status": status,
            "version": version,
        },
        "error": None,
        "meta": {},
    }

def health() -> Dict[str, Any]:
    """Return a standard health-check response."""
    return health_response()