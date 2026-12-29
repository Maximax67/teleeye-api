from collections.abc import Callable

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.core.settings import settings

limiter = Limiter(key_func=get_remote_address, headers_enabled=True)


def user_or_ip_key(request: Request) -> str:
    """Rate-limit key: the verified JWT subject, falling back to the client IP.

    Several users behind one NAT (an office) must not share a bucket, and a client that
    sends a bad or missing token is limited per address like before. The token is only
    verified (signature, expiry, revocation), never trusted blindly.
    """
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        # Imported lazily: app.services.auth pulls in the database layer.
        from app.services.auth import decode_jwt_token

        try:
            subject = decode_jwt_token(token.strip()).get("sub")
        except Exception:  # noqa: BLE001 - a rate-limit key must never fail the request
            subject = None

        if subject is not None:
            return f"user:{subject}"

    return get_remote_address(request)


def configured(name: str) -> Callable[[], str]:
    """Limit string read from ``settings.<name>`` on every request (so tests can change it)."""

    def provider() -> str:
        return str(getattr(settings, name))

    return provider
