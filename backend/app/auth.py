"""
Session tokens and demo access limits.

The relay used to take `user_id` from a WebSocket query param, so anyone could
read anyone's history by typing a different id. Identity is now issued by the
server: `POST /api/session` returns an HMAC-signed token naming a server-chosen
user id, and the relay accepts only that.

There are no accounts. A returning browser presents its old token and keeps its
user id, which is all `get_user_history` needs. Anyone who reaches the endpoint
gets a session, so a public deployment sets DEMO_PASSCODE; every session spends
real OpenAI Realtime credit.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time

logger = logging.getLogger(__name__)

_secret = os.getenv("SESSION_SECRET", "")
if not _secret:
    # Tokens then stop verifying on restart, so visitors get a new user id and
    # lose their history. Fine locally; set SESSION_SECRET when deployed.
    logger.warning("SESSION_SECRET is unset; using a per-process random secret")
    _secret = secrets.token_urlsafe(32)
SESSION_SECRET = _secret.encode()

# Empty means no passcode is required.
DEMO_PASSCODE = os.getenv("DEMO_PASSCODE", "")

TOKEN_TTL_SECONDS = int(os.getenv("TOKEN_TTL_SECONDS", str(30 * 24 * 3600)))

# Per-session and global ceilings on Realtime spend.
MAX_SESSION_SECONDS = int(os.getenv("MAX_SESSION_SECONDS", "600"))
MAX_CONCURRENT_SESSIONS = int(os.getenv("MAX_CONCURRENT_SESSIONS", "5"))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).digest())


def new_user_id() -> str:
    return f"u_{secrets.token_hex(8)}"


def issue_token(user_id: str, name: str, *, now: float | None = None) -> str:
    now = time.time() if now is None else now
    claims = {"uid": user_id, "name": name, "exp": int(now + TOKEN_TTL_SECONDS)}
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{payload}.{_sign(payload)}"


def verify_token(token: str | None, *, now: float | None = None) -> dict | None:
    """The token's claims, or None if it is missing, forged, or expired."""
    if not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".")
    if not hmac.compare_digest(signature, _sign(payload)):
        return None
    try:
        claims = json.loads(_unb64(payload))
    except ValueError:
        return None
    now = time.time() if now is None else now
    if not isinstance(claims, dict) or claims.get("exp", 0) < now:
        return None
    return claims


def passcode_ok(given: str | None) -> bool:
    if not DEMO_PASSCODE:
        return True
    return hmac.compare_digest((given or "").encode(), DEMO_PASSCODE.encode())
