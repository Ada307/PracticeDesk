import hashlib
import shutil
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.config import settings
from app.extractor import validate_upload_bytes
from app.models import (
    ClientWorkspace,
    Document,
    Firm,
    FirmMembership,
    ProcessingJob,
    User,
    WorkspaceMembership,
)


def _get_or_create_user(db: Session, email: str, full_name: str, password: str) -> User:
    u = db.scalar(select(User).where(User.email == email.lower()))
    if u:
        return u
    u = User(email=email.lower(), full_name=full_name, password_hash=hash_password(password))
    db.add(u)
    db.flush()
    return u


def _get_or_create_firm(db: Session, name: str, owner: User) -> Firm:
    f = db.scalar(select(Firm).where(Firm.name == name))
    if f:
        return f
    f = Firm(name=name, created_by_user_id=owner.id)
    db.add(f)
    db.flush()
    return f


def _ensure_firm_member(db: Session, firm_id: int, user_id: int, role: str) -> None:
    m = db.scalar(select(FirmMembership).where(FirmMembership.firm_id == firm_id, FirmMembership.user_id == user_id))
    if not m:
        db.add(FirmMembership(firm_id=firm_id, user_id=user_id, role=role))


def _get_or_create_workspace(db: Session, firm_id: int, name: str) -> ClientWorkspace:
    ws = db.scalar(select(ClientWorkspace).where(ClientWorkspace.firm_id == firm_id, ClientWorkspace.name == name))
    if ws:
        return ws
    ws = ClientWorkspace(firm_id=firm_id, name=name)
    db.add(ws)
    db.flush()
    return ws


def _ensure_ws_member(db: Session, workspace_id: int, user_id: int, role: str) -> None:
    m = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_id == user_id,
        )
    )
    if not m:
        db.add(WorkspaceMembership(workspace_id=workspace_id, user_id=user_id, role=role))


def enqueue_file_for_workspace(
    db: Session,
    firm_id: int,
    workspace_id: int,
    uploaded_by_user_id: int,
    filename: str,
    raw_bytes: bytes,
    simulate_transient_error: bool = False,
) -> tuple[Document, ProcessingJob, bool]:
    ext = validate_upload_bytes(filename, raw_bytes)
    sha256_hash = hashlib.sha256(raw_bytes).hexdigest()

    existing = db.scalar(
        select(Document).where(
            Document.workspace_id == workspace_id,
            Document.sha256_hash == sha256_hash,
        )
    )
    if existing:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == existing.id))
        return existing, job, True

    if ext == ".pdf":
        pdf_count = db.query(Document).filter(Document.workspace_id == workspace_id, Document.file_ext == ".pdf").count()
        if pdf_count >= settings.MAX_PDFS_PER_WORKSPACE:
            raise ValueError(f"Workspace limit reached: maximum {settings.MAX_PDFS_PER_WORKSPACE} PDFs per client workspace.")

    total_docs = db.query(Document).filter(Document.workspace_id == workspace_id).count()
    if total_docs >= settings.MAX_DOCS_PER_WORKSPACE:
        raise ValueError(f"Workspace limit reached: maximum {settings.MAX_DOCS_PER_WORKSPACE} documents per client workspace.")

    content_type = "application/pdf" if ext == ".pdf" else ("image/png" if ext == ".png" else "image/jpeg")
    doc = Document(
        firm_id=firm_id,
        workspace_id=workspace_id,
        uploaded_by_user_id=uploaded_by_user_id,
        filename=Path(filename).name,
        content_type=content_type,
        file_ext=ext,
        file_size_bytes=len(raw_bytes),
        sha256_hash=sha256_hash,
        storage_relpath="pending",
        status="Queued",
    )
    db.add(doc)
    db.flush()

    relpath = f"firm_{firm_id}/ws_{workspace_id}/doc_{doc.id}{ext}"
    abs_path = settings.UPLOADS_DIR / relpath
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_bytes(raw_bytes)
    doc.storage_relpath = relpath

    job = ProcessingJob(
        firm_id=firm_id,
        workspace_id=workspace_id,
        document_id=doc.id,
        status="Queued",
        stage="queued",
        attempts=0,
        max_attempts=settings.MAX_JOB_ATTEMPTS,
        simulate_transient_error=bool(simulate_transient_error and settings.ENABLE_DEMO_FAULT_INJECTION),
    )
    db.add(job)
    db.flush()
    return doc, job, False


def seed_demo_data(db: Session, load_fixtures: bool = True) -> dict[str, int]:
    # Firm 1: Apex Ledger LLP (with Juniper Transit, Meridian Venue Works, Cedar Fulfilment)
    owner1 = _get_or_create_user(db, "owner@apexledger.demo", "Asha Rao (Firm 1 Owner)", "DemoPass123!")
    acct_assigned = _get_or_create_user(db, "accountant@apexledger.demo", "Rohan Mehta (Assigned Accountant)", "DemoPass123!")
    acct_unassigned = _get_or_create_user(db, "unassigned@apexledger.demo", "Neha Verma (Unassigned Accountant)", "DemoPass123!")
    client_juniper = _get_or_create_user(db, "client.juniper@demo.local", "Juniper Client User", "DemoPass123!")

    firm1 = _get_or_create_firm(db, "Apex Ledger LLP", owner1)
    _ensure_firm_member(db, firm1.id, owner1.id, "owner")
    _ensure_firm_member(db, firm1.id, acct_assigned.id, "accountant")
    _ensure_firm_member(db, firm1.id, acct_unassigned.id, "accountant")
    _ensure_firm_member(db, firm1.id, client_juniper.id, "client_user")

    ws_juniper = _get_or_create_workspace(db, firm1.id, "Juniper Transit")
    ws_meridian = _get_or_create_workspace(db, firm1.id, "Meridian Venue Works")
    ws_cedar = _get_or_create_workspace(db, firm1.id, "Cedar Fulfilment")

    for ws in (ws_juniper, ws_meridian, ws_cedar):
        _ensure_ws_member(db, ws.id, owner1.id, "owner")
        _ensure_ws_member(db, ws.id, acct_assigned.id, "accountant")
    # Note: acct_unassigned is intentionally NOT assigned to any workspace!
    _ensure_ws_member(db, ws_juniper.id, client_juniper.id, "client_user")

    # Firm 2: Harbor Tax Partners (independent tenant for cross-firm isolation)
    owner2 = _get_or_create_user(db, "owner@harbortax.demo", "Vikram Sen (Firm 2 Owner)", "DemoPass123!")
    firm2 = _get_or_create_firm(db, "Harbor Tax Partners", owner2)
    _ensure_firm_member(db, firm2.id, owner2.id, "owner")
    ws_pine = _get_or_create_workspace(db, firm2.id, "Pine Studio")
    _ensure_ws_member(db, ws_pine.id, owner2.id, "owner")

    queued_docs = 0
    if load_fixtures and settings.FIXTURES_DIR.exists():
        mapping = [
            (ws_juniper, settings.FIXTURES_DIR / "01_Juniper_Transit", owner1.id),
            (ws_meridian, settings.FIXTURES_DIR / "02_Meridian_Venue_Works", owner1.id),
            (ws_cedar, settings.FIXTURES_DIR / "03_Cedar_Fulfilment", owner1.id),
        ]
        for ws, folder, uid in mapping:
            if not folder.exists():
                continue
            for p in sorted(folder.iterdir()):
                if p.is_file() and p.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg"):
                    raw = p.read_bytes()
                    _, _, dup = enqueue_file_for_workspace(db, ws.firm_id, ws.id, uid, p.name, raw)
                    if not dup:
                        queued_docs += 1

    return {
        "firm1_id": firm1.id,
        "firm2_id": firm2.id,
        "juniper_ws_id": ws_juniper.id,
        "meridian_ws_id": ws_meridian.id,
        "cedar_ws_id": ws_cedar.id,
        "pine_ws_id": ws_pine.id,
        "queued_docs": queued_docs,
    }
