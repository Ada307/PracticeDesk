import time


def _upload_and_wait(client, hdr, ws_id, paths):
    files = [("files", (p.name, p.read_bytes(), "application/pdf")) for p in paths]
    r = client.post(f"/api/workspaces/{ws_id}/documents", headers=hdr, files=files)
    assert r.status_code == 202
    doc_ids = [a["document_id"] for a in r.json()["accepted"]]
    deadline = time.time() + 45
    while time.time() < deadline:
        docs = client.get(f"/api/workspaces/{ws_id}/documents", headers=hdr).json()["documents"]
        status_map = {d["id"]: d["status"] for d in docs}
        if all(status_map.get(did) == "Ready" for did in doc_ids):
            return doc_ids
        time.sleep(0.3)
    raise AssertionError("Documents did not reach Ready state")


def test_juniper_vs_meridian_steel_and_cedar_buried_clause_and_cache(seeded_env, fixtures_dir):
    client, ids = seeded_env
    tok = client.post("/api/auth/login", json={"email": "owner@apexledger.demo", "password": "DemoPass123!"}).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    # Upload Juniper steel + timber
    _upload_and_wait(
        client,
        hdr,
        ids["juniper_ws_id"],
        [
            fixtures_dir / "01_Juniper_Transit" / "01_steel_tax_invoice.pdf",
            fixtures_dir / "01_Juniper_Transit" / "02_timber_handwritten_scan.pdf",
        ],
    )
    # Upload Meridian distributor steel + manufacturer registration
    _upload_and_wait(
        client,
        hdr,
        ids["meridian_ws_id"],
        [
            fixtures_dir / "02_Meridian_Venue_Works" / "01_steel_distributor_invoice.pdf",
            fixtures_dir / "02_Meridian_Venue_Works" / "03_manufacturer_registration_scan.pdf",
        ],
    )
    # Upload Cedar cold-chain notice + 24-page agreement
    cedar_ids = _upload_and_wait(
        client,
        hdr,
        ids["cedar_ws_id"],
        [
            fixtures_dir / "03_Cedar_Fulfilment" / "01_cold_chain_service_notice.pdf",
            fixtures_dir / "03_Cedar_Fulfilment" / "02_vendor_agreement_24_pages.pdf",
        ],
    )

    # Juniper steel answer
    rj = client.post(
        f"/api/workspaces/{ids['juniper_ws_id']}/chat",
        headers=hdr,
        json={"question": "Who supplied our steel stock and timber? What GSTIN is listed for the timber supplier?"},
    ).json()
    assert rj["found"] is True
    assert "northforge steelworks" in rj["answer"].lower()
    assert "cedarline timber company" in rj["answer"].lower()
    assert "05demox0205t1zx" in rj["answer"].lower()

    # Meridian steel answer (separating distributor vs manufacturer)
    rm = client.post(
        f"/api/workspaces/{ids['meridian_ws_id']}/chat",
        headers=hdr,
        json={"question": "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"},
    ).json()
    assert rm["found"] is True
    assert "rivetlane metals distribution" in rm["answer"].lower()
    assert "arcbeam rolling works" in rm["answer"].lower()
    assert "05demox0105a1zx" in rm["answer"].lower()

    # Cedar buried clause (Page 13, 14 calendar days) + cache MISS -> HIT
    q_cedar = "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"
    rc1 = client.post(f"/api/workspaces/{ids['cedar_ws_id']}/chat", headers=hdr, json={"question": q_cedar}).json()
    assert rc1["found"] is True
    assert rc1["cache_status"] == "MISS"
    assert "14 calendar days" in rc1["answer"].lower()
    assert any(c["page_number"] == 13 for c in rc1["citations"])

    rc2 = client.post(f"/api/workspaces/{ids['cedar_ws_id']}/chat", headers=hdr, json={"question": q_cedar}).json()
    assert rc2["cache_status"] == "HIT"

    # Honest no-answer
    r_none = client.post(
        f"/api/workspaces/{ids['cedar_ws_id']}/chat",
        headers=hdr,
        json={"question": "What is the customs brokerage penalty in Singapore in USD?"},
    ).json()
    assert r_none["found"] is False
    assert r_none["answer"] == "Not found in the indexed documents."

    # Cache invalidation when a new document finishes indexing in Cedar workspace
    _upload_and_wait(
        client,
        hdr,
        ids["cedar_ws_id"],
        [fixtures_dir / "03_Cedar_Fulfilment" / "03_mixed_packet_handwritten_receiving_log.pdf"],
    )
    rc3 = client.post(f"/api/workspaces/{ids['cedar_ws_id']}/chat", headers=hdr, json={"question": q_cedar}).json()
    assert rc3["cache_status"] == "MISS"

    # Single-document filter works
    r_doc = client.post(
        f"/api/workspaces/{ids['cedar_ws_id']}/chat",
        headers=hdr,
        json={"question": "What is the claim deadline for a delayed temperature-controlled shipment?", "document_id": cedar_ids[0]},
    ).json()
    assert all(c["document_id"] == cedar_ids[0] for c in r_doc["citations"])
