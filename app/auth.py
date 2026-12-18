import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Iterable

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import ClientWorkspace, Document, FirmMembership, User, WorkspaceMembership


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(derived).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_b64, hash_b64 = stored_hash.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + pad)


def create_access_token(user_id: int, email: str) -> str:
    payload = {
        "uid": user_id,
        "email": email,
        "exp": int(time.time()) + settings.SESSION_TTL_SECONDS,
        "jti": secrets.token_hex(8),
    }
    payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64u_encode(sig)}"


def decode_access_token(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        expected_sig = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided_sig = _b64u_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def get_current_user(
    authorization: str | None = Header(default=None),
    pd_session: str | None = Cookie(default=None),
    db: Session = Depends(get_db),
) -> User:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif pd_session:
        token = pd_session.strip()

    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    payload = decode_access_token(token)
    if not payload or "uid" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session token")

    user = db.get(User, int(payload["uid"]))
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


def require_firm_member(
    firm_id: int,
    user: User,
    db: Session,
    allowed_roles: Iterable[str] | None = None,
) -> FirmMembership:
    mem = db.scalar(
        select(FirmMembership).where(
            FirmMembership.firm_id == firm_id,
            FirmMembership.user_id == user.id,
        )
    )
    if not mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: not a member of this firm")
    if allowed_roles is not None and mem.role not in set(allowed_roles):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: insufficient firm role")
    return mem


def require_workspace_access(
    workspace_id: int,
    user: User,
    db: Session,
) -> tuple[ClientWorkspace, FirmMembership, WorkspaceMembership | None]:
    ws = db.get(ClientWorkspace, workspace_id)
    if not ws:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client workspace not found")

    firm_mem = db.scalar(
        select(FirmMembership).where(
            FirmMembership.firm_id == ws.firm_id,
            FirmMembership.user_id == user.id,
        )
    )
    if not firm_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: cross-firm access is forbidden")

    ws_mem = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == ws.id,
            WorkspaceMembership.user_id == user.id,
        )
    )
    if firm_mem.role in ("owner", "admin"):
        return ws, firm_mem, ws_mem

    if not ws_mem:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: user is not assigned to this client workspace",
        )
    return ws, firm_mem, ws_mem


def require_document_access(
    workspace_id: int,
    document_id: int,
    user: User,
    db: Session,
) -> tuple[Document, ClientWorkspace, FirmMembership]:
    ws, firm_mem, _ = require_workspace_access(workspace_id, user, db)
    doc = db.scalar(
        select(Document).where(
            Document.id == document_id,
            Document.workspace_id == ws.id,
            Document.firm_id == ws.firm_id,
        )
    )
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found in this workspace")
    return doc, ws, firm_mem
