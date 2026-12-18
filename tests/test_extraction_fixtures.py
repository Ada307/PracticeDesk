import time


def _wait_for_doc(client, hdr, ws_id, doc_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        docs = client.get(f"/api/workspaces/{ws_id}/documents", headers=hdr).json()["documents"]
        d = next((x for x in docs if x["id"] == doc_id), None)
        if d and d["status"] in ("Ready", "Failed"):
            return d
        time.sleep(0.3)
    raise AssertionError(f"Document {doc_id} did not finish processing in {timeout}s")


def test_upload_validation_rejects_bad_magic_bytes(seeded_env):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@apexledger.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    r = client.post(
        f"/api/workspaces/{ids['pine_ws_id']}/documents",
        headers=hdr,
        files=[("files", ("fake.pdf", b"not a real pdf", "application/pdf"))],
    )
    # Pine belongs to Firm 2 -> 403 first!
    assert r.status_code == 403

    r2 = client.post(
        f"/api/workspaces/{ids['juniper_ws_id']}/documents",
        headers=hdr,
        files=[("files", ("fake.pdf", b"not a real pdf", "application/pdf"))],
    )
    assert r2.status_code == 400


def test_scanned_invoice_mismatch_and_handwriting_flagging(seeded_env, fixtures_dir):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@harbortax.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    png_path = fixtures_dir / "04_OCR_And_Recovery" / "03_scanned_invoice.png"
    r = client.post(
        f"/api/workspaces/{ids['pine_ws_id']}/documents",
        headers=hdr,
        files=[("files", (png_path.name, png_path.read_bytes(), "image/png"))],
    )
    assert r.status_code == 202
    doc_id = r.json()["accepted"][0]["document_id"]
    doc = _wait_for_doc(client, hdr, ids["pine_ws_id"], doc_id)
    assert doc["status"] == "Ready"

    ext = client.get(f"/api/workspaces/{ids['pine_ws_id']}/documents/{doc_id}/extraction", headers=hdr).json()
    st = ext["structured"]
    assert st["reported_total"]["value"] == 3250.0
    assert st["computed_line_sum"] == 3240.0
    assert st["reconciliation_status"] == "mismatch"
    assert len(st["flagged_regions"]) >= 1
    assert any("recheck freight" in fr["text"].lower() or not fr["legible"] for fr in st["flagged_regions"])

    # JSON export and page image endpoint work
    exp = client.get(f"/api/workspaces/{ids['pine_ws_id']}/documents/{doc_id}/export", headers=hdr)
    assert exp.status_code == 200
    assert exp.json()["document"]["id"] == doc_id
    img_r = client.get(ext["pages"][0]["image_url"], headers=hdr)
    assert img_r.status_code == 200
    assert img_r.headers["content-type"].startswith("image/png")


def test_rotated_jpeg_and_dense_173_row_register(seeded_env, fixtures_dir):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@harbortax.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    rot_path = fixtures_dir / "04_OCR_And_Recovery" / "timber_invoice_handwritten_rotated.jpg"
    reg_path = fixtures_dir / "02_Meridian_Venue_Works" / "04_GST_sectionwise_invoice_register.pdf"
    r = client.post(
        f"/api/workspaces/{ids['pine_ws_id']}/documents",
        headers=hdr,
        files=[
            ("files", (rot_path.name, rot_path.read_bytes(), "image/jpeg")),
            ("files", (reg_path.name, reg_path.read_bytes(), "application/pdf")),
        ],
    )
    assert r.status_code == 202
    rot_id = r.json()["accepted"][0]["document_id"]
    reg_id = r.json()["accepted"][1]["document_id"]

    d_rot = _wait_for_doc(client, hdr, ids["pine_ws_id"], rot_id, timeout=45)
    d_reg = _wait_for_doc(client, hdr, ids["pine_ws_id"], reg_id, timeout=45)
    assert d_rot["status"] == "Ready"
    assert d_reg["status"] == "Ready"

    rot_ext = client.get(f"/api/workspaces/{ids['pine_ws_id']}/documents/{rot_id}/extraction", headers=hdr).json()
    assert rot_ext["pages"][0]["rotation_applied"] in (90, 270)
    assert "cedarline" in rot_ext["pages"][0]["transcription"].lower()

    reg_ext = client.get(f"/api/workspaces/{ids['pine_ws_id']}/documents/{reg_id}/extraction", headers=hdr).json()
    assert reg_ext["document"]["page_count"] == 7
    assert reg_ext["structured"]["document_type"] == "register"
    assert len(reg_ext["structured"]["line_items"]) == 173
