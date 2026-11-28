# SPDX-License-Identifier: EUPL-1.2
"""End-to-end test: supplier dashboard + reference depositary, both in process.

Needs PostgreSQL. DEPOSITARY_DATABASE_URL and DATABASE_URL are wiped/created.
"""
import importlib
import json
import os
import secrets
import sys
import urllib.parse
from pathlib import Path

import cbor2
import psycopg
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[3]
os.environ.setdefault("DOMAIN", "pilot.test")
os.environ["DEMO"] = "1"
os.environ.setdefault("LEURO_SCHEMAS", str(ROOT / "schemas"))
SUPPLIER_DB = os.environ["DATABASE_URL"]
os.environ["DATABASE_URL"] = os.environ["DEPOSITARY_DATABASE_URL"]
sys.path.insert(0, str(ROOT / "reference" / "depositary"))
dep_main = importlib.import_module("app.main")
from app import crypto  # noqa: E402
os.environ["DATABASE_URL"] = SUPPLIER_DB
sys.path.insert(0, str(ROOT / "reference" / "supplier"))
sup_main = importlib.import_module("supplier_app.main")

from fastapi.testclient import TestClient  # noqa: E402

ORIGIN = f"https://{os.environ['DOMAIN']}"


class SoftPasskey:
    def __init__(self, user_handle=b""):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = secrets.token_bytes(16)
        self.count = 0
        self.rp_hash = crypto.sha256(os.environ["DOMAIN"].encode())

    def _cd(self, typ, ch):
        return json.dumps({"type": typ, "challenge": ch, "origin": ORIGIN, "crossOrigin": False}).encode()

    def create(self, o):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        auth = (self.rp_hash + bytes([0x45]) + self.count.to_bytes(4, "big") + bytes(16)
                + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose)
        cid = crypto.b64u(self.cred_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": crypto.b64u(self._cd("webauthn.create", o["challenge"])),
                             "attestationObject": crypto.b64u(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth}))}}

    def get(self, o):
        self.count += 1
        auth = self.rp_hash + bytes([0x05]) + self.count.to_bytes(4, "big")
        cd = self._cd("webauthn.get", o["challenge"])
        sig = self.key.sign(auth + crypto.sha256(cd), ec.ECDSA(hashes.SHA256()))
        cid = crypto.b64u(self.cred_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": crypto.b64u(cd), "authenticatorData": crypto.b64u(auth),
                             "signature": crypto.b64u(sig), "userHandle": None}}


@pytest.fixture(scope="module")
def env():
    for url in (os.environ["DEPOSITARY_DATABASE_URL"],):
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    name = psycopg.conninfo.conninfo_to_dict(SUPPLIER_DB)["dbname"]
    with psycopg.connect(psycopg.conninfo.make_conninfo(SUPPLIER_DB, dbname="postgres"), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}"')  # the app must create it itself
    with TestClient(dep_main.app) as depc, TestClient(sup_main.app, base_url="https://testserver") as supc:
        def fake_dep(method, path, body=None):
            r = depc.request(method, path, json=body)
            if r.status_code >= 400:
                d = r.json().get("detail", {})
                raise HTTPException(r.status_code, {"error": "depositary", "message": d.get("message", "")})
            return r.json()
        sup_main.dep = fake_dep
        yield depc, supc


def signup(supc, name="Кухня Тест"):
    pk = SoftPasskey()
    s = supc.post("/supplier/api/signup/start", json={"name": name}).json()
    r = supc.post("/supplier/api/signup/finish", json={"ceremony": s["ceremony"], "credential": pk.create(s["options"])})
    assert r.status_code == 200, r.text
    return pk, r.json()["supplier"]


def holder(depc):
    pk = SoftPasskey()
    s = depc.post("/v0/enrol/start").json()
    r = depc.post("/v0/enrol/finish", json={"session": s["session"], "credential": pk.create(s["options"])})
    return pk, r.json()["account"]


def pay(depc, pk, acct, req):
    s = depc.post("/v0/redeem/start", json={"account": acct, "request": req})
    if s.status_code != 200:
        return s
    return depc.post("/v0/redeem/finish", json={"session": s.json()["session"], "credential": pk.get(s.json()["options"])})


LUNCH = {"title": "Обяд: супа + основно", "price": "6.50", "portion": "350 g + 250 ml",
         "allergens": ["gluten", "celery", "bogus"], "goodsCode": "11.1.1", "recipeHash": "sha256:abcdefgh12345678"}


def test_full_supplier_flow(env):
    depc, supc = env
    spk, sid = signup(supc)
    assert depc.get(f"/v0/acceptors/{sid}").status_code == 200

    o = supc.post("/supplier/api/offers", json=LUNCH).json()
    v1 = o["offerHash"]
    assert depc.get(f"/v0/offer-versions/{sid}/{v1}").json()["version"] == "1"
    offers = supc.get("/supplier/api/offers").json()["offers"]
    ct = offers[0]["current"]["record"]["canonicalText"]
    assert ct["allergens"] == ["celery", "gluten"] and ct["price"] == {"amount": 6.5, "currency": "EUR"}

    # Unchanged edit does not create a version; a price change does.
    assert supc.post(f"/supplier/api/offers/{o['offer']}/versions", json=LUNCH).status_code == 409
    v2 = supc.post(f"/supplier/api/offers/{o['offer']}/versions", json={**LUNCH, "price": "6.80"}).json()
    assert v2["version"] == 2 and v2["offerHash"] != v1

    # The till signs a request for the current version; the holder pays it.
    t = supc.post("/supplier/api/till", json={"offer": o["offer"]}).json()
    assert t["request"]["offer"]["offerHash"] == v2["offerHash"] and t["request"]["amount"] == 6.8
    assert t["url"].endswith("/app/#q=" + t["request"]["nonce"])
    req = depc.get(f"/v0/requests/{t['request']['nonce']}").json()
    hpk, acct = holder(depc)
    r = pay(depc, hpk, acct, req)
    assert r.status_code == 200, r.text
    assert supc.get(f"/supplier/api/till/{req['nonce']}").json()["redeemed"]
    hist = supc.get("/supplier/api/till").json()["requests"]
    assert hist[0]["status"] == "redeemed"

    # Public catalogue: current version only, with its hash.
    cat = supc.get(f"/supplier/api/catalogue/{sid}").json()
    assert [x["version"] for x in cat["offers"]] == [2] and cat["offers"][0]["offerHash"] == v2["offerHash"]

    # Login again with the same passkey (discoverable credential).
    supc.post("/supplier/api/logout", json={})
    assert supc.get("/supplier/api/me").status_code == 401
    s = supc.post("/supplier/api/login/start", json={}).json()
    assert supc.post("/supplier/api/login/finish", json={"ceremony": s["ceremony"], "credential": spk.get(s["options"])}).status_code == 200
    assert supc.get("/supplier/api/me").json()["id"] == sid


def test_unregistered_offer_and_availability(env):
    depc, supc = env
    _, sid = signup(supc, "Кухня Две")
    o = supc.post("/supplier/api/offers", json={**LUNCH, "price": "2.00", "title": "Супа"}).json()
    with psycopg.connect(SUPPLIER_DB) as c:
        pem, kid = c.execute("SELECT private_pem, kid FROM suppliers WHERE id=%s", (sid,)).fetchone()
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(pem.encode(), None)
    t = supc.post("/supplier/api/till", json={"offer": o["offer"]}).json()["request"]

    # A request whose offer hash was never registered is refused (registered offers only).
    bad = {k: v for k, v in t.items() if k != "acceptorSignature"}
    bad["offer"] = {**bad["offer"], "offerHash": crypto.hash_obj({"x": 1})}
    bad["nonce"] = secrets.token_hex(16)
    bad["acceptorSignature"] = crypto.sign_detached(key, kid, bad)
    assert depc.post("/v0/requests", json={"request": bad}).json()["detail"]["error"] == "offer_unknown"

    # Availability 1: first payment passes, second is sold out.
    rec = {"acceptor": sid, "offer": o["offer"], "version": "1", "offerHash": o["offerHash"], "available": 1}
    assert depc.post("/v0/offer-versions", json={"record": rec, "signature": crypto.sign_detached(key, kid, rec)}).status_code == 200
    forged = {**rec, "available": 99}
    assert depc.post("/v0/offer-versions", json={"record": forged, "signature": crypto.sign_detached(key, kid, rec)}).status_code == 400
    hpk, acct = holder(depc)
    assert pay(depc, hpk, acct, t).status_code == 200
    t2 = supc.post("/supplier/api/till", json={"offer": o["offer"]})
    assert t2.status_code == 409


def test_auth_required(env):
    _, supc = env
    supc.cookies.clear()
    assert supc.get("/supplier/api/offers").status_code == 401
    assert supc.post("/supplier/api/offers", json=LUNCH).status_code == 401
