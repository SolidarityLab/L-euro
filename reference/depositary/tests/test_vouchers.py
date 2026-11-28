# SPDX-License-Identifier: EUPL-1.2
"""Vouchers as links: issuer dashboard API, claim with a passkey, revocation."""
import psycopg
import pytest
from fastapi.testclient import TestClient

from test_flow import SoftPasskey, demo_req, enrol, main, pay


@pytest.fixture(scope="module")
def client():
    with psycopg.connect(main.DATABASE_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    with TestClient(main.app, base_url="https://testserver") as cl:
        yield cl


def issuer(client, name="Община Тест"):
    pk = SoftPasskey()
    s = client.post("/v0/issuer/signup/start", json={"name": name}).json()
    r = client.post("/v0/issuer/signup/finish", json={"session": s["session"], "credential": pk.create(s["options"])})
    assert r.status_code == 200, r.text
    return pk, dict(client.cookies)


def batch(client, cookies, **kw):
    body = {"title": "Топъл обяд", "amount": 10, "count": 3, "validDays": 14, **kw}
    r = client.post("/v0/issuer/batches", json=body, cookies=cookies)
    assert r.status_code == 200, r.text
    return r.json()


def enrol_with(client, code):
    pk = SoftPasskey()
    s = client.post("/v0/enrol/start").json()
    r = client.post("/v0/enrol/finish", json={"session": s["session"], "credential": pk.create(s["options"]),
                                              "voucher": code})
    return pk, r


def claim(client, pk, acct, code):
    s = client.post(f"/v0/vouchers/{code}/claim/start", json={"account": acct})
    assert s.status_code == 200, s.text
    return client.post("/v0/vouchers/claim/finish", json={"session": s.json()["session"],
                                                           "credential": pk.get(s.json()["options"])})


def test_batch_has_one_time_links(client):
    _, ck = issuer(client)
    b = batch(client, ck)
    assert b["counts"]["total"] == 3 and b["counts"]["issued"] == 3 and b["totals"]["issued"] == 30
    assert all(v["link"] == f"https://{main.DOMAIN}/v/{v['code']}" for v in b["vouchers"])
    p = client.get(f"/v0/vouchers/{b['vouchers'][0]['code']}").json()
    assert p["status"] == "issued" and p["amount"] == 10 and p["issuer"] == "Община Тест"
    assert client.get(f"/v/{b['vouchers'][0]['code']}").status_code == 200
    csv = client.get(f"/v0/issuer/batches/{b['id']}/csv", cookies=ck).text.splitlines()
    assert len(csv) == 4 and csv[1].startswith("1,")
    qr = client.get(f"/v0/issuer/batches/{b['id']}?qr=1", cookies=ck).json()
    assert qr["vouchers"][0]["qrSvg"].startswith("<svg")


def test_new_holder_enrols_from_voucher_link(client):
    _, ck = issuer(client)
    code = batch(client, ck)["vouchers"][0]["code"]
    pk, r = enrol_with(client, code)
    assert r.status_code == 200, r.text
    a = client.get(f"/v0/accounts/{r.json()['account']}").json()
    assert [e["balance"] for e in a["entitlements"]] == [10]  # no demo voucher on top
    assert client.get(f"/v0/vouchers/{code}").json()["status"] == "claimed"
    _, again = enrol_with(client, code)
    assert again.status_code == 409


def test_existing_holder_claims_and_spends(client):
    _, ck = issuer(client)
    b = batch(client, ck, amount=20)
    pk, acct = enrol(client)
    r = claim(client, pk, acct, b["vouchers"][1]["code"])
    assert r.status_code == 200 and r.json()["amount"] == 20
    # Claiming the same link again from the same account is idempotent.
    assert claim(client, pk, acct, b["vouchers"][1]["code"]).status_code == 200
    assert len(client.get(f"/v0/accounts/{acct}").json()["entitlements"]) == 2
    assert pay(client, pk, acct, demo_req(client)).status_code == 200
    d = client.get(f"/v0/issuer/batches/{b['id']}", cookies=ck).json()
    assert d["counts"]["claimed"] == 1
    # Per voucher the issuer sees only that it was claimed, never balance or use.
    v = next(v for v in d["vouchers"] if v["status"] == "claimed")
    assert set(v) == {"seq", "code", "link", "status", "claimedOn"}


def test_revoked_voucher_cannot_be_claimed(client):
    _, ck = issuer(client)
    b = batch(client, ck)
    codes = [v["code"] for v in b["vouchers"]]
    pk, acct = enrol(client)
    assert claim(client, pk, acct, codes[0]).status_code == 200
    r = client.post(f"/v0/issuer/batches/{b['id']}/revoke", json={}, cookies=ck).json()
    assert sorted(r["revoked"]) == sorted(codes[1:])  # the claimed one stays with its holder
    assert client.get(f"/v0/vouchers/{codes[1]}").json()["status"] == "revoked"
    assert claim(client, pk, acct, codes[1]).status_code == 410


def test_acceptor_restriction_is_enforced(client):
    _, ck = issuer(client)
    b = batch(client, ck, acceptors=["urn:test:acceptor:elsewhere"])
    pk, r = enrol_with(client, b["vouchers"][0]["code"])
    r = pay(client, pk, r.json()["account"], demo_req(client))
    assert r.status_code == 402


def test_issuer_api_needs_login_and_ownership(client):
    _, ck1 = issuer(client, "A")
    b = batch(client, ck1)
    client.cookies.clear()
    assert client.get("/v0/issuer/batches").status_code == 401
    _, ck2 = issuer(client, "B")
    client.cookies.clear()
    assert client.get(f"/v0/issuer/batches/{b['id']}", cookies=ck2).status_code == 404
    assert client.post(f"/v0/issuer/batches/{b['id']}/revoke", json={}, cookies=ck2).status_code == 404
    assert client.post("/v0/issuer/batches", json={"title": "x", "amount": 10, "count": 999},
                       cookies=ck2).status_code == 422


def test_issuer_logs_in_with_passkey(client):
    pk, _ = issuer(client, "C")
    client.cookies.clear()
    s = client.post("/v0/issuer/login/start").json()
    assert s["options"].get("allowCredentials", []) == []  # discoverable passkey
    r = client.post("/v0/issuer/login/finish", json={"session": s["session"], "credential": pk.get(s["options"])})
    assert r.status_code == 200 and r.json()["name"] == "C"
    assert client.get("/v0/issuer/me", cookies=dict(client.cookies)).json()["name"] == "C"
    client.cookies.clear()


def test_coupon_of_portions(client):
    _, ck = issuer(client)
    b = batch(client, ck, kind="coupon", portions=2, amount=None)
    assert b["unit"] == "count" and b["amount"] == 2 and b["kind"] == "coupon"
    pk, r = enrol_with(client, b["vouchers"][0]["code"])
    acct = r.json()["account"]
    for _ in range(2):
        assert pay(client, pk, acct, demo_req(client, "demo-coupon-lunch")).status_code == 200
    assert pay(client, pk, acct, demo_req(client, "demo-coupon-lunch")).status_code == 402
    # EUR items are not covered by a coupon.
    assert pay(client, pk, acct, demo_req(client)).status_code == 402
    d = client.get(f"/v0/issuer/batches/{b['id']}", cookies=ck).json()
    assert d["counts"]["used_up"] == 1 and d["totals"]["redeemed"] == 2
    assert d["byAcceptor"][0]["redemptions"] == 2 and d["byAcceptor"][0]["amount"] == 2


def test_ticket_only_inside_its_window(client):
    from datetime import datetime, timedelta, timezone
    _, ck = issuer(client)
    t = datetime.now(timezone.utc)
    later = batch(client, ck, kind="ticket", validFrom=main.iso(t + timedelta(hours=1)),
                  validTo=main.iso(t + timedelta(hours=3)))
    assert later["vouchers"][0]["status"] == "issued"
    pk, r = enrol_with(client, later["vouchers"][0]["code"])
    acct = r.json()["account"]
    assert pay(client, pk, acct, demo_req(client, "demo-coupon-lunch")).status_code == 402  # not yet
    now_b = batch(client, ck, kind="ticket", validFrom=main.iso(t - timedelta(minutes=5)),
                  validTo=main.iso(t + timedelta(hours=2)))
    assert claim(client, pk, acct, now_b["vouchers"][0]["code"]).status_code == 200
    assert pay(client, pk, acct, demo_req(client, "demo-coupon-lunch")).status_code == 200
    assert pay(client, pk, acct, demo_req(client, "demo-coupon-lunch")).status_code == 402  # single entry
    assert client.post("/v0/issuer/batches", cookies=ck, json={"title": "x", "kind": "ticket", "count": 1}).status_code == 422


def test_reports(client):
    _, ck = issuer(client)
    b = batch(client, ck)
    pk, r = enrol_with(client, b["vouchers"][0]["code"])
    assert pay(client, pk, r.json()["account"], demo_req(client)).status_code == 200
    rep = client.get(f"/v0/issuer/batches/{b['id']}/report.csv", cookies=ck).text
    assert f"{main.DEMO_ACCEPTOR}," in rep and "totals,redeemed,5.2" in rep
    till = client.get("/v0/demo/acceptor/report").json()
    assert any(i["offer"] == "demo-lunch-1" and i["redemptions"] >= 1 for i in till["items"])
