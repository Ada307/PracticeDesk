import time
from sqlalchemy import select

from app.db import session_scope
from app.models import Document, ProcessingJob, SearchChunk
from app.worker import worker_pool


def _wait_for_doc(client, hdr, ws_id, doc_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        docs = client.get(f"/api/workspaces/{ws_id}/documents", headers=hdr).json()["documents"]
        d = next((x for x in docs if x["id"] == doc_id), None)
        if d and d["status"] in ("Ready", "Failed"):
            return d
        time.sleep(0.25)
    raise AssertionError("Timed out")


def test_dedup_same_filename_diff_bytes_and_damaged_pdf_isolation(seeded_env, fixtures_dir):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@apexledger.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    txt_inv = fixtures_dir / "04_OCR_And_Recovery" / "01_text_invoice.pdf"
    bad_pdf = fixtures_dir / "04_OCR_And_Recovery" / "corrupted_invoice_expected_failure.pdf"

    # 1. Upload valid invoice + damaged PDF together
    r1 = client.post(
        f"/api/workspaces/{ids['juniper_ws_id']}/documents",
        headers=hdr,
        files=[
            ("files", ("01_text_invoice.pdf", txt_inv.read_bytes(), "application/pdf")),
            ("files", (bad_pdf.name, bad_pdf.read_bytes(), "application/pdf")),
        ],
    )
    assert r1.status_code == 202
    good_id = r1.json()["accepted"][0]["document_id"]
    bad_id = r1.json()["accepted"][1]["document_id"]

    d_good = _wait_for_doc(client, hdr, ids["juniper_ws_id"], good_id)
    d_bad = _wait_for_doc(client, hdr, ids["juniper_ws_id"], bad_id)
    assert d_good["status"] == "Ready"
    assert d_bad["status"] == "Failed"
    assert d_bad["job"]["stage"] == "failed_extraction"

    # 2. Exact byte duplicate in same workspace -> deduplicated=True, same doc_id
    r_dup = client.post(
        f"/api/workspaces/{ids['juniper_ws_id']}/documents",
        headers=hdr,
        files=[("files", ("renamed_copy.pdf", txt_inv.read_bytes(), "application/pdf"))],
    )
    assert r_dup.status_code == 202
    assert r_dup.json()["accepted"][0]["deduplicated"] is True
    assert r_dup.json()["accepted"][0]["document_id"] == good_id

    # 3. Same filename with different bytes -> distinct document
    other_pdf = fixtures_dir / "01_Juniper_Transit" / "03_safety_footwear_invoice.pdf"
    r_diff = client.post(
        f"/api/workspaces/{ids['juniper_ws_id']}/documents",
        headers=hdr,
        files=[("files", ("01_text_invoice.pdf", other_pdf.read_bytes(), "application/pdf"))],
    )
    assert r_diff.status_code == 202
    diff_info = r_diff.json()["accepted"][0]
    assert diff_info["deduplicated"] is False
    assert diff_info["document_id"] != good_id
    assert _wait_for_doc(client, hdr, ids["juniper_ws_id"], diff_info["document_id"])["status"] == "Ready"


def test_transient_failure_retry_and_startup_recovery(seeded_env, fixtures_dir):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@apexledger.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    cn_pdf = fixtures_dir / "02_Meridian_Venue_Works" / "02_credit_note_with_original_reference.pdf"
    r = client.post(
        f"/api/workspaces/{ids['meridian_ws_id']}/documents",
        headers=hdr,
        data={"simulate_transient_error": "true"},
        files=[("files", (cn_pdf.name, cn_pdf.read_bytes(), "application/pdf"))],
    )
    assert r.status_code == 202
    doc_id = r.json()["accepted"][0]["document_id"]
    job_id = r.json()["accepted"][0]["job_id"]

    failed = _wait_for_doc(client, hdr, ids["meridian_ws_id"], doc_id)
    assert failed["status"] == "Failed"
    assert failed["job"]["attempts"] == 1

    # Retry job -> succeeds without duplicating chunks
    r_retry = client.post(f"/api/workspaces/{ids['meridian_ws_id']}/jobs/{job_id}/retry", headers=hdr)
    assert r_retry.status_code == 200
    ready = _wait_for_doc(client, hdr, ids["meridian_ws_id"], doc_id)
    assert ready["status"] == "Ready"
    assert ready["job"]["attempts"] == 2

    with session_scope() as db:
        chunk_count = db.query(SearchChunk).filter(SearchChunk.document_id == doc_id).count()
        assert chunk_count >= 1
        # Simulate an interrupted Processing job on restart
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        doc = db.get(Document, doc_id)
        job.status = "Processing"
        job.attempts = 1
        doc.status = "Processing"

    recovered = worker_pool.recover_interrupted_jobs()
    assert recovered >= 1
    ready2 = _wait_for_doc(client, hdr, ids["meridian_ws_id"], doc_id)
    assert ready2["status"] == "Ready"
    with session_scope() as db:
        assert db.query(SearchChunk).filter(SearchChunk.document_id == doc_id).count() == chunk_count
