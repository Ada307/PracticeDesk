import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, HTTPException, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    require_document_access,
    require_firm_member,
    require_workspace_access,
    verify_password,
)
from app.config import settings
from app.db import get_db, init_db, session_scope
from app.models import (
    ChatMessage,
    ClientWorkspace,
    Document,
    DocumentPage,
    Firm,
    FirmMembership,
    InvoiceExtraction,
    ProcessingJob,
    User,
    WorkspaceMembership,
)
from app.retrieval import search_and_answer
from app.schemas import (
    AssignFirmMemberRequest,
    AssignWorkspaceMemberRequest,
    ChatRequest,
    CreateFirmRequest,
    CreateWorkspaceRequest,
    LoginRequest,
    RegisterRequest,
)
from app.seed import enqueue_file_for_workspace, seed_demo_data
from app.worker import worker_pool


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if settings.AUTO_SEED_DEMO:
        with session_scope() as db:
            if db.query(User).count() == 0:
                seed_demo_data(db, load_fixtures=True)
    worker_pool.start()
    yield
    worker_pool.stop()


app = FastAPI(title="PracticeDesk API", version="1.0.0", lifespan=lifespan)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key="pd_session",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=settings.SESSION_TTL_SECONDS,
    )


def _user_context_payload(user: User, db: Session) -> dict:
    firm_rows = db.execute(
        select(Firm, FirmMembership)
        .join(FirmMembership, FirmMembership.firm_id == Firm.id)
        .where(FirmMembership.user_id == user.id)
        .order_by(Firm.id.asc())
    ).all()

    firms = []
    workspaces = []
    for firm, fmem in firm_rows:
        firms.append({"id": firm.id, "name": firm.name, "role": fmem.role})
        if fmem.role in ("owner", "admin"):
            ws_list = db.scalars(
                select(ClientWorkspace).where(ClientWorkspace.firm_id == firm.id).order_by(ClientWorkspace.id.asc())
            ).all()
            for ws in ws_list:
                workspaces.append(
                    {
                        "id": ws.id,
                        "firm_id": ws.firm_id,
                        "firm_name": firm.name,
                        "name": ws.name,
                        "role": fmem.role,
                        "index_revision": ws.index_revision,
                    }
                )
        else:
            ws_rows = db.execute(
                select(ClientWorkspace, WorkspaceMembership)
                .join(WorkspaceMembership, WorkspaceMembership.workspace_id == ClientWorkspace.id)
                .where(ClientWorkspace.firm_id == firm.id, WorkspaceMembership.user_id == user.id)
                .order_by(ClientWorkspace.id.asc())
            ).all()
            for ws, wmem in ws_rows:
                workspaces.append(
                    {
                        "id": ws.id,
                        "firm_id": ws.firm_id,
                        "firm_name": firm.name,
                        "name": ws.name,
                        "role": wmem.role,
                        "index_revision": ws.index_revision,
                    }
                )

    return {
        "user": {"id": user.id, "email": user.email, "full_name": user.full_name},
        "firms": firms,
        "workspaces": workspaces,
    }


@app.get("/")
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return {"message": "PracticeDesk API running. UI not found."}
    return FileResponse(str(index_file))


@app.get("/health")
def health(db: Session = Depends(get_db)):
    queued = db.query(ProcessingJob).filter(ProcessingJob.status == "Queued").count()
    processing = db.query(ProcessingJob).filter(ProcessingJob.status == "Processing").count()
    return {
        "status": "ok",
        "app": settings.APP_NAME,
        "queue": {"queued": queued, "processing": processing},
    }


@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register(req: RegisterRequest, response: Response, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

    user = User(email=email, full_name=req.full_name.strip(), password_hash=hash_password(req.password))
    db.add(user)
    db.flush()

    if req.practice_name and req.practice_name.strip():
        firm = Firm(name=req.practice_name.strip(), created_by_user_id=user.id)
        db.add(firm)
        db.flush()
        db.add(FirmMembership(firm_id=firm.id, user_id=user.id, role="owner"))

    db.commit()
    token = create_access_token(user.id, user.email)
    _set_auth_cookie(response, token)
    return {"access_token": token, "token_type": "bearer", **_user_context_payload(user, db)}


@app.post("/api/auth/login")
def login(req: LoginRequest, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == req.email.strip().lower()))
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    token = create_access_token(user.id, user.email)
    _set_auth_cookie(response, token)
    return {"access_token": token, "token_type": "bearer", **_user_context_payload(user, db)}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie("pd_session")
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _user_context_payload(user, db)


@app.post("/api/firms", status_code=status.HTTP_201_CREATED)
def create_firm(req: CreateFirmRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    firm = Firm(name=req.name.strip(), created_by_user_id=user.id)
    db.add(firm)
    db.flush()
    db.add(FirmMembership(firm_id=firm.id, user_id=user.id, role="owner"))
    db.commit()
    return {"id": firm.id, "name": firm.name, "role": "owner"}


@app.get("/api/firms/{firm_id}/members")
def list_firm_members(firm_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_firm_member(firm_id, user, db, allowed_roles=("owner", "admin"))
    rows = db.execute(
        select(User, FirmMembership)
        .join(FirmMembership, FirmMembership.user_id == User.id)
        .where(FirmMembership.firm_id == firm_id)
        .order_by(User.id.asc())
    ).all()
    return {"members": [{"user_id": u.id, "email": u.email, "full_name": u.full_name, "role": m.role} for u, m in rows]}


@app.post("/api/firms/{firm_id}/members", status_code=status.HTTP_201_CREATED)
def add_firm_member(
    firm_id: int,
    req: AssignFirmMemberRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_firm_member(firm_id, user, db, allowed_roles=("owner", "admin"))
    email = req.email.strip().lower()
    target = db.scalar(select(User).where(User.email == email))
    if not target:
        if not req.password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="User does not exist; provide password and full_name to invite/create account.",
            )
        target = User(
            email=email,
            full_name=(req.full_name or email.split("@")[0]).strip(),
            password_hash=hash_password(req.password),
        )
        db.add(target)
        db.flush()

    existing = db.scalar(
        select(FirmMembership).where(FirmMembership.firm_id == firm_id, FirmMembership.user_id == target.id)
    )
    if existing:
        existing.role = req.role
    else:
        db.add(FirmMembership(firm_id=firm_id, user_id=target.id, role=req.role))
    db.commit()
    return {"user_id": target.id, "email": target.email, "full_name": target.full_name, "role": req.role}


@app.get("/api/firms/{firm_id}/workspaces")
def list_firm_workspaces(firm_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    fmem = require_firm_member(firm_id, user, db)
    if fmem.role in ("owner", "admin"):
        ws_list = db.scalars(
            select(ClientWorkspace).where(ClientWorkspace.firm_id == firm_id).order_by(ClientWorkspace.id.asc())
        ).all()
        return {"workspaces": [{"id": w.id, "firm_id": w.firm_id, "name": w.name, "index_revision": w.index_revision} for w in ws_list]}

    rows = db.execute(
        select(ClientWorkspace)
        .join(WorkspaceMembership, WorkspaceMembership.workspace_id == ClientWorkspace.id)
        .where(ClientWorkspace.firm_id == firm_id, WorkspaceMembership.user_id == user.id)
        .order_by(ClientWorkspace.id.asc())
    ).all()
    return {"workspaces": [{"id": w.id, "firm_id": w.firm_id, "name": w.name, "index_revision": w.index_revision} for (w,) in rows]}


@app.post("/api/firms/{firm_id}/workspaces", status_code=status.HTTP_201_CREATED)
def create_workspace(
    firm_id: int,
    req: CreateWorkspaceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    fmem = require_firm_member(firm_id, user, db, allowed_roles=("owner", "admin"))
    ws = ClientWorkspace(firm_id=firm_id, name=req.name.strip())
    db.add(ws)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Workspace with this name already exists in firm")
    db.add(WorkspaceMembership(workspace_id=ws.id, user_id=user.id, role=fmem.role))
    db.commit()
    return {"id": ws.id, "firm_id": ws.firm_id, "name": ws.name, "index_revision": ws.index_revision}


@app.get("/api/workspaces/{workspace_id}/members")
def list_workspace_members(workspace_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, firm_mem, _ = require_workspace_access(workspace_id, user, db)
    if firm_mem.role not in ("owner", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only firm owners/admins can manage workspace members")
    rows = db.execute(
        select(User, WorkspaceMembership)
        .join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
        .where(WorkspaceMembership.workspace_id == ws.id)
    ).all()
    return {"members": [{"user_id": u.id, "email": u.email, "full_name": u.full_name, "role": m.role} for u, m in rows]}


@app.post("/api/workspaces/{workspace_id}/members", status_code=status.HTTP_201_CREATED)
def assign_workspace_member(
    workspace_id: int,
    req: AssignWorkspaceMemberRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws, firm_mem, _ = require_workspace_access(workspace_id, user, db)
    if firm_mem.role not in ("owner", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only firm owners/admins can assign workspace members")
    target = db.scalar(select(User).where(User.email == req.email.strip().lower()))
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    target_firm_mem = db.scalar(
        select(FirmMembership).where(FirmMembership.firm_id == ws.firm_id, FirmMembership.user_id == target.id)
    )
    if not target_firm_mem:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User must belong to this firm before being assigned to its client workspace",
        )
    role = req.role or target_firm_mem.role
    existing = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == ws.id,
            WorkspaceMembership.user_id == target.id,
        )
    )
    if existing:
        existing.role = role
    else:
        db.add(WorkspaceMembership(workspace_id=ws.id, user_id=target.id, role=role))
    db.commit()
    return {"workspace_id": ws.id, "user_id": target.id, "email": target.email, "role": role}


@app.post("/api/workspaces/{workspace_id}/documents", status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(
    workspace_id: int,
    files: Annotated[list[UploadFile], File(...)],
    simulate_transient_error: Annotated[bool, Form()] = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws, _fmem, _wmem = require_workspace_access(workspace_id, user, db)
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No files provided")

    accepted = []
    rejected = []
    for f in files:
        raw = await f.read()
        fname = f.filename or "upload"
        try:
            doc, job, deduplicated = enqueue_file_for_workspace(
                db=db,
                firm_id=ws.firm_id,
                workspace_id=ws.id,
                uploaded_by_user_id=user.id,
                filename=fname,
                raw_bytes=raw,
                simulate_transient_error=simulate_transient_error,
            )
            accepted.append(
                {
                    "document_id": doc.id,
                    "job_id": job.id if job else None,
                    "filename": doc.filename,
                    "status": doc.status,
                    "stage": job.stage if job else "unknown",
                    "sha256": doc.sha256_hash,
                    "deduplicated": deduplicated,
                }
            )
        except ValueError as exc:
            rejected.append({"filename": fname, "error": str(exc)})
        except IntegrityError:
            db.rollback()
            rejected.append({"filename": fname, "error": "Concurrent duplicate upload detected"})

    db.commit()
    if not accepted and rejected:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=rejected[0]["error"])
    return {"accepted": accepted, "rejected": rejected}


@app.get("/api/workspaces/{workspace_id}/documents")
def list_documents(workspace_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    rows = db.execute(
        select(Document, ProcessingJob)
        .outerjoin(ProcessingJob, ProcessingJob.document_id == Document.id)
        .where(Document.workspace_id == ws.id, Document.firm_id == ws.firm_id)
        .order_by(Document.id.desc())
    ).all()

    docs = []
    for doc, job in rows:
        docs.append(
            {
                "id": doc.id,
                "workspace_id": doc.workspace_id,
                "firm_id": doc.firm_id,
                "filename": doc.filename,
                "file_ext": doc.file_ext,
                "file_size_bytes": doc.file_size_bytes,
                "sha256_hash": doc.sha256_hash,
                "page_count": doc.page_count,
                "document_type": doc.document_type,
                "status": doc.status,
                "warnings": json.loads(doc.warnings_json or "[]"),
                "created_at": doc.created_at.isoformat(),
                "job": {
                    "id": job.id,
                    "status": job.status,
                    "stage": job.stage,
                    "attempts": job.attempts,
                    "max_attempts": job.max_attempts,
                    "error_message": job.error_message,
                }
                if job
                else None,
            }
        )
    return {"workspace": {"id": ws.id, "name": ws.name, "index_revision": ws.index_revision}, "documents": docs}


@app.get("/api/workspaces/{workspace_id}/jobs/{job_id}")
def get_job_status(workspace_id: int, job_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    job = db.scalar(
        select(ProcessingJob).where(
            ProcessingJob.id == job_id,
            ProcessingJob.workspace_id == ws.id,
            ProcessingJob.firm_id == ws.firm_id,
        )
    )
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found in this workspace")
    return {
        "id": job.id,
        "document_id": job.document_id,
        "workspace_id": job.workspace_id,
        "status": job.status,
        "stage": job.stage,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "error_message": job.error_message,
    }


@app.post("/api/workspaces/{workspace_id}/jobs/{job_id}/retry")
def retry_job(workspace_id: int, job_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    job = db.scalar(
        select(ProcessingJob).where(
            ProcessingJob.id == job_id,
            ProcessingJob.workspace_id == ws.id,
            ProcessingJob.firm_id == ws.firm_id,
        )
    )
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found in this workspace")
    if job.status not in ("Failed",):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Job is in state '{job.status}', only Failed jobs can be retried")
    if job.attempts >= job.max_attempts:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Retry limit reached ({job.attempts}/{job.max_attempts})")

    job.status = "Queued"
    job.stage = "queued"
    job.error_message = None
    job.finished_at = None
    doc = db.get(Document, job.document_id)
    if doc:
        doc.status = "Queued"
    db.commit()
    return {"id": job.id, "document_id": job.document_id, "status": job.status, "stage": job.stage, "attempts": job.attempts}


@app.get("/api/workspaces/{workspace_id}/documents/{document_id}/extraction")
def get_document_extraction(
    workspace_id: int,
    document_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc, _ws, _ = require_document_access(workspace_id, document_id, user, db)
    ext = db.scalar(select(InvoiceExtraction).where(InvoiceExtraction.document_id == doc.id))
    pages = db.scalars(
        select(DocumentPage).where(DocumentPage.document_id == doc.id).order_by(DocumentPage.page_number.asc())
    ).all()

    return {
        "document": {
            "id": doc.id,
            "workspace_id": doc.workspace_id,
            "firm_id": doc.firm_id,
            "filename": doc.filename,
            "status": doc.status,
            "document_type": doc.document_type,
            "page_count": doc.page_count,
            "sha256_hash": doc.sha256_hash,
            "warnings": json.loads(doc.warnings_json or "[]"),
        },
        "structured": json.loads(ext.structured_json) if ext else None,
        "pages": [
            {
                "page_number": p.page_number,
                "extraction_method": p.extraction_method,
                "width": p.width,
                "height": p.height,
                "rotation_applied": p.rotation_applied,
                "transcription": p.transcription,
                "blocks": json.loads(p.blocks_json or "[]"),
                "tables": json.loads(p.tables_json or "[]"),
                "flagged_regions": json.loads(p.flagged_regions_json or "[]"),
                "image_url": f"/api/workspaces/{workspace_id}/documents/{doc.id}/pages/{p.page_number}/image",
            }
            for p in pages
        ],
    }


@app.get("/api/workspaces/{workspace_id}/documents/{document_id}/export")
def export_document_json(
    workspace_id: int,
    document_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    payload = get_document_extraction(workspace_id, document_id, user, db)
    filename = f"practicedesk_doc_{document_id}_extraction.json"
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/workspaces/{workspace_id}/documents/{document_id}/file")
def download_original_file(
    workspace_id: int,
    document_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc, _ws, _ = require_document_access(workspace_id, document_id, user, db)
    abs_path = (settings.UPLOADS_DIR / doc.storage_relpath).resolve()
    if not str(abs_path).startswith(str(settings.UPLOADS_DIR.resolve())) or not abs_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Original file not found")
    return FileResponse(str(abs_path), media_type=doc.content_type, filename=doc.filename)


@app.get("/api/workspaces/{workspace_id}/documents/{document_id}/pages/{page_number}/image")
def get_page_render(
    workspace_id: int,
    document_id: int,
    page_number: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc, _ws, _ = require_document_access(workspace_id, document_id, user, db)
    page = db.scalar(
        select(DocumentPage).where(DocumentPage.document_id == doc.id, DocumentPage.page_number == page_number)
    )
    if not page or not page.render_relpath:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rendered page not found")
    abs_path = (settings.RENDERS_DIR / page.render_relpath).resolve()
    if not str(abs_path).startswith(str(settings.RENDERS_DIR.resolve())) or not abs_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rendered page file missing")
    return FileResponse(str(abs_path), media_type="image/png")


@app.post("/api/workspaces/{workspace_id}/chat")
def workspace_chat(
    workspace_id: int,
    req: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    if req.document_id is not None:
        require_document_access(workspace_id, req.document_id, user, db)

    result = search_and_answer(
        db=db,
        firm_id=ws.firm_id,
        workspace=ws,
        user_id=user.id,
        question=req.question,
        document_id=req.document_id,
    )

    db.add(
        ChatMessage(
            firm_id=ws.firm_id,
            workspace_id=ws.id,
            user_id=user.id,
            role="user",
            content=req.question.strip(),
            citations_json="[]",
            document_filter_id=req.document_id,
        )
    )
    db.add(
        ChatMessage(
            firm_id=ws.firm_id,
            workspace_id=ws.id,
            user_id=user.id,
            role="assistant",
            content=result["answer"],
            citations_json=json.dumps(result["citations"]),
            cache_status=result["cache_status"],
            document_filter_id=req.document_id,
        )
    )
    db.commit()
    return result


@app.get("/api/workspaces/{workspace_id}/chat")
def get_chat_history(workspace_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    msgs = db.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.workspace_id == ws.id,
            ChatMessage.firm_id == ws.firm_id,
            ChatMessage.user_id == user.id,
        )
        .order_by(ChatMessage.id.asc())
    ).all()
    return {
        "workspace_id": ws.id,
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "citations": json.loads(m.citations_json or "[]"),
                "cache_status": m.cache_status,
                "document_filter_id": m.document_filter_id,
                "created_at": m.created_at.isoformat(),
            }
            for m in msgs
        ],
    }


@app.delete("/api/workspaces/{workspace_id}/chat")
def clear_chat_history(workspace_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ws, _, _ = require_workspace_access(workspace_id, user, db)
    db.query(ChatMessage).filter(
        ChatMessage.workspace_id == ws.id,
        ChatMessage.firm_id == ws.firm_id,
        ChatMessage.user_id == user.id,
    ).delete()
    db.commit()
    return {"ok": True}
