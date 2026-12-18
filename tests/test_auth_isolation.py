def _login(client, email, password):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def test_new_user_isolated_from_seeded_firms(seeded_env):
    client, ids = seeded_env
    r = client.post(
        "/api/auth/register",
        json={
            "email": "solo@newpractice.test",
            "full_name": "Solo CPA",
            "password": "Password123!",
            "practice_name": "Solo Accounting",
        },
    )
    assert r.status_code == 201
    tok = r.json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    me = client.get("/api/auth/me", headers=hdr).json()
    assert len(me["firms"]) == 1
    assert me["firms"][0]["name"] == "Solo Accounting"
    assert me["workspaces"] == []

    # Must be denied access to Firm 1's Juniper workspace
    r_deny = client.get(f"/api/workspaces/{ids['juniper_ws_id']}/documents", headers=hdr)
    assert r_deny.status_code == 403


def test_unassigned_same_firm_and_cross_firm_access_denied(seeded_env):
    client, ids = seeded_env
    unassigned = _login(client, "unassigned@apexledger.demo", "DemoPass123!")
    firm2 = _login(client, "owner@harbortax.demo", "DemoPass123!")
    client_j = _login(client, "client.juniper@demo.local", "DemoPass123!")

    hdr_un = {"Authorization": f"Bearer {unassigned['access_token']}"}
    hdr_f2 = {"Authorization": f"Bearer {firm2['access_token']}"}
    hdr_cj = {"Authorization": f"Bearer {client_j['access_token']}"}

    # Unassigned accountant in same firm has zero workspaces
    me_un = client.get("/api/auth/me", headers=hdr_un).json()
    assert me_un["workspaces"] == []
    assert client.get(f"/api/workspaces/{ids['juniper_ws_id']}/documents", headers=hdr_un).status_code == 403
    assert client.post(f"/api/workspaces/{ids['juniper_ws_id']}/chat", headers=hdr_un, json={"question": "steel"}).status_code == 403

    # Cross-firm owner denied on Firm 1 workspaces
    assert client.get(f"/api/workspaces/{ids['juniper_ws_id']}/documents", headers=hdr_f2).status_code == 403
    assert client.get(f"/api/workspaces/{ids['meridian_ws_id']}/chat", headers=hdr_f2).status_code == 403

    # Client user allowed in Juniper, denied in Meridian
    assert client.get(f"/api/workspaces/{ids['juniper_ws_id']}/documents", headers=hdr_cj).status_code == 200
    assert client.get(f"/api/workspaces/{ids['meridian_ws_id']}/documents", headers=hdr_cj).status_code == 403


def test_separate_chat_histories_per_user_and_workspace(seeded_env):
    client, ids = seeded_env
    owner1 = _login(client, "owner@apexledger.demo", "DemoPass123!")
    acct1 = _login(client, "accountant@apexledger.demo", "DemoPass123!")

    h_owner = {"Authorization": f"Bearer {owner1['access_token']}"}
    h_acct = {"Authorization": f"Bearer {acct1['access_token']}"}

    client.post(f"/api/workspaces/{ids['juniper_ws_id']}/chat", headers=h_owner, json={"question": "owner juniper question"})
    client.post(f"/api/workspaces/{ids['meridian_ws_id']}/chat", headers=h_owner, json={"question": "owner meridian question"})
    client.post(f"/api/workspaces/{ids['juniper_ws_id']}/chat", headers=h_acct, json={"question": "acct juniper question"})

    j_owner = client.get(f"/api/workspaces/{ids['juniper_ws_id']}/chat", headers=h_owner).json()["messages"]
    m_owner = client.get(f"/api/workspaces/{ids['meridian_ws_id']}/chat", headers=h_owner).json()["messages"]
    j_acct = client.get(f"/api/workspaces/{ids['juniper_ws_id']}/chat", headers=h_acct).json()["messages"]

    assert any("owner juniper question" in m["content"] for m in j_owner)
    assert not any("owner meridian question" in m["content"] for m in j_owner)
    assert not any("acct juniper question" in m["content"] for m in j_owner)
    assert any("owner meridian question" in m["content"] for m in m_owner)
    assert any("acct juniper question" in m["content"] for m in j_acct)
