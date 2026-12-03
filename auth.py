"""JWT authentication utilities and route decorators for SmartHire."""

from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import (
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    request,
    url_for,
)

from extensions import db
from models import User

JWT_COOKIE_NAME = "access_token"
ADMIN_COOKIE_NAME = "admin_access_token"
JWT_ALGORITHM = "HS256"
DEFAULT_TOKEN_TTL = timedelta(hours=8)


def _get_jwt_secret() -> str:
    """Return the signing secret configured for JWT tokens."""
    return current_app.config.get("JWT_SECRET_KEY") or current_app.config["SECRET_KEY"]


def _get_token_ttl() -> timedelta:
    """Return the configured access token lifetime."""
    ttl = current_app.config.get("JWT_ACCESS_TOKEN_EXPIRES", DEFAULT_TOKEN_TTL)
    if isinstance(ttl, (int, float)):
        return timedelta(seconds=ttl)
    return ttl


def get_token_ttl_seconds() -> int:
    """Return the configured access token lifetime in whole seconds."""
    return max(0, int(_get_token_ttl().total_seconds()))


def create_access_token(user: User, expires_delta: timedelta | None = None) -> str:
    """Generate a signed HS256 JWT access token for the given user."""
    now = datetime.now(timezone.utc)
    ttl = expires_delta if expires_delta is not None else _get_token_ttl()
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "type": "access",
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm=JWT_ALGORITHM)


def _decode_token(token: str) -> dict | None:
    """Decode and verify signature and standard claims of a JWT token."""
    if not token:
        return None
    try:
        return jwt.decode(
            token,
            _get_jwt_secret(),
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "exp", "iat"]},
        )
    except jwt.PyJWTError:
        return None


def decode_access_token(token: str) -> dict | None:
    """Decode and validate a user JWT access token; return claims or None."""
    payload = _decode_token(token)
    if not payload or payload.get("type") != "access":
        return None
    return payload


def _extract_token_with_cookie(cookie_name: str) -> str | None:
    """Read JWT from Authorization Bearer header or the specified cookie."""
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()

    cookie_token = request.cookies.get(cookie_name)
    if cookie_token:
        return cookie_token.strip()
    return None


def extract_token_from_request() -> str | None:
    """Read user JWT from Authorization Bearer header or the auth cookie."""
    return _extract_token_with_cookie(JWT_COOKIE_NAME)


def get_authenticated_user() -> User | None:
    """Return the User for the current request's valid JWT, cached on flask.g."""
    if hasattr(g, "_jwt_user_loaded"):
        return g.current_user

    g._jwt_user_loaded = True
    g.current_user = None

    token = extract_token_from_request()
    payload = decode_access_token(token) if token else None
    if not payload:
        return None

    try:
        user_id = int(payload["sub"])
    except (ValueError, TypeError, KeyError):
        return None

    user = db.session.get(User, user_id)
    g.current_user = user
    return user


def _set_jwt_cookie(response, cookie_name: str, token: str) -> None:
    """Attach a JWT access token as an HttpOnly cookie on the response."""
    response.set_cookie(
        cookie_name,
        value=token,
        max_age=get_token_ttl_seconds(),
        httponly=True,
        samesite="Lax",
        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE", False)),
        path="/",
    )


def _clear_jwt_cookie(response, cookie_name: str) -> None:
    """Remove a JWT access token cookie from the response."""
    response.delete_cookie(
        cookie_name,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE", False)),
    )


def set_auth_cookie(response, token: str) -> None:
    """Attach the user JWT access token as an HttpOnly cookie on the response."""
    _set_jwt_cookie(response, JWT_COOKIE_NAME, token)


def clear_auth_cookie(response) -> None:
    """Remove the user JWT access token cookie from the response."""
    _clear_jwt_cookie(response, JWT_COOKIE_NAME)


def wants_json_response() -> bool:
    """Return True if the caller expects a JSON API response."""
    if request.path.startswith("/api/"):
        return True
    if request.is_json:
        return True
    if request.headers.get("Authorization", "").strip().lower().startswith("bearer "):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return (
        best == "application/json"
        and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]
    )


def jwt_required(view_func):
    """Protect a route so only requests with a valid JWT access token can proceed."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        user = get_authenticated_user()
        if user is None:
            if wants_json_response():
                return (
                    jsonify(
                        {
                            "error": "Authentication required. Please provide a valid JWT token."
                        }
                    ),
                    401,
                )
            flash("Please log in to continue.", "error")
            response = make_response(redirect(url_for("login")))
            if request.cookies.get(JWT_COOKIE_NAME):
                clear_auth_cookie(response)
            return response

        return view_func(*args, **kwargs)

    return wrapped


def create_admin_token(expires_delta: timedelta | None = None) -> str:
    """Generate a signed HS256 JWT access token for the admin user."""
    now = datetime.now(timezone.utc)
    ttl = expires_delta if expires_delta is not None else _get_token_ttl()
    payload = {
        "sub": "admin",
        "role": "admin",
        "type": "admin_access",
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm=JWT_ALGORITHM)


def decode_admin_token(token: str) -> dict | None:
    """Decode and validate an admin JWT token; return claims or None if invalid."""
    payload = _decode_token(token)
    if (
        not payload
        or payload.get("type") != "admin_access"
        or payload.get("role") != "admin"
        or payload.get("sub") != "admin"
    ):
        return None
    return payload


def is_admin_authenticated() -> bool:
    """Return True if the current request carries a valid admin JWT."""
    token = _extract_token_with_cookie(ADMIN_COOKIE_NAME)
    return decode_admin_token(token) is not None if token else False


def set_admin_cookie(response, token: str) -> None:
    """Attach the admin JWT access token as an HttpOnly cookie."""
    _set_jwt_cookie(response, ADMIN_COOKIE_NAME, token)


def clear_admin_cookie(response) -> None:
    """Remove the admin JWT access token cookie from the response."""
    _clear_jwt_cookie(response, ADMIN_COOKIE_NAME)


def admin_jwt_required(view_func):
    """Protect a route so only requests with a valid admin JWT can proceed."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not is_admin_authenticated():
            if wants_json_response():
                return (
                    jsonify(
                        {
                            "error": "Admin authentication required. Please provide a valid admin JWT token."
                        }
                    ),
                    401,
                )
            flash("Please log in as admin to continue.", "error")
            response = make_response(redirect(url_for("admin_login")))
            if request.cookies.get(ADMIN_COOKIE_NAME):
                clear_admin_cookie(response)
            return response

        return view_func(*args, **kwargs)

    return wrapped
