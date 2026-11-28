# SPDX-License-Identifier: EUPL-1.2
"""L-euro reference supplier app.

A light web app for suppliers without their own system (supplier interface
draft v0.4, section 8, "reference interfaces"). The supplier keeps its
catalogue, offers and signing key here. The depositary only learns the
supplier's public key, the hashes of offer versions, the availability and
the signed redemption requests.
"""
import json
import os
import re
import secrets
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import segno
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Cookie, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, RedirectResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from . import crypto

HERE = Path(__file__).parent
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql:///supplier")
DEPOSITARY_URL = os.environ.get("DEPOSITARY_URL", "http://api:8000").rstrip("/")
DOMAIN = os.environ.get("DOMAIN", "localhost")
ORIGIN = os.environ.get("ORIGIN", f"https://{DOMAIN}")
SECURE_COOKIE = ORIGIN.startswith("https://")
CEREMONY = timedelta(seconds=180)
SESSION = timedelta(hours=12)
REQUEST_WINDOW = timedelta(seconds=180)

ALLERGENS = ["gluten", "crustaceans", "eggs", "fish", "peanuts", "soybeans", "milk", "nuts",
             "celery", "mustard", "sesame", "sulphites", "lupin", "molluscs"]  # Reg. (EU) 1169/2011, Annex II
GOODS = {"11.1.1": "Ресторанти и кафенета", "11.1.2": "Столове", "01.1": "Храни (магазин)"}
MODULES = ("kitchen", "generic")


# --- helpers ----------------------------------------------------------------

def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str, n: int = 12) -> str:
    return f"{prefix}{crypto.b64u(secrets.token_bytes(n))}"


def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def fail(status: int, code: str, msg: str):
    raise HTTPException(status, {"error": code, "message": msg})


def dep(method: str, path: str, body: dict | None = None) -> dict:
    """Call the depositary's public API."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(DEPOSITARY_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail", {})
        except Exception:
            detail = {}
        msg = detail.get("message") if isinstance(detail, dict) else str(detail)
        fail(502 if e.code >= 500 else e.code, "depositary", f"depositary: {msg or e.reason}")


def private_key(sup: dict):
    return serialization.load_pem_private_key(sup["private_pem"].encode(), None)


def sign(sup: dict, obj: dict) -> str:
    return crypto.sign_detached(private_key(sup), sup["kid"], obj)


def current_supplier(conn, token: str | None) -> dict:
    if not token:
        fail(401, "login", "not signed in")
    row = conn.execute("SELECT s.* FROM auth_sessions a JOIN suppliers s ON s.id=a.supplier_id "
                       "WHERE a.token=%s AND a.expires_at > now()", (token,)).fetchone()
    if not row:
        fail(401, "login", "session expired")
    return row


def start_session(conn, response: Response, supplier_id: str):
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO auth_sessions VALUES (%s,%s,%s)", (token, supplier_id, now() + SESSION))
    response.set_cookie("sup_session", token, httponly=True, secure=SECURE_COOKIE, samesite="strict",
                        path="/supplier", max_age=int(SESSION.total_seconds()))


def canonical_text(body: dict) -> dict:
    """Validate and normalise the canonical text the holder sees (v0.4, section 4)."""
    title = str(body.get("title", "")).strip()
    if not 2 <= len(title) <= 120:
        fail(422, "title", "title must be 2–120 characters")
    try:
        amount = round(float(body.get("price")), 2)
    except (TypeError, ValueError):
        fail(422, "price", "price must be a number")
    if not 0 < amount <= 1000:
        fail(422, "price", "price must be between 0 and 1000 EUR")
    allergens = sorted({a for a in body.get("allergens", []) if a in ALLERGENS})
    ct = {"title": title, "allergens": allergens, "price": {"amount": amount, "currency": "EUR"}}
    portion = str(body.get("portion", "")).strip()
    if portion:
        ct["portion"] = portion[:80]
    kcal = body.get("energyKcal")
    if kcal not in (None, ""):
        try:
            ct["nutritionPerPortion"] = {"energyKcal": int(kcal)}
        except ValueError:
            fail(422, "energyKcal", "energy must be a whole number")
    recipe = str(body.get("recipeHash", "")).strip()
    if recipe:
        if not re.fullmatch(r"sha256:[A-Za-z0-9_+/=-]{8,88}", recipe):
            fail(422, "recipeHash", "recipeHash must look like sha256:<hash>")
        ct["recipeHash"] = recipe
    return ct


def make_version(sup: dict, offer_id: str, version: int, body: dict) -> tuple[dict, str, str]:
    module = body.get("module", "kitchen")
    if module not in MODULES:
        fail(422, "module", "unknown module")
    code = body.get("goodsCode", "11.1.1")
    if code not in GOODS:
        fail(422, "goodsCode", "unknown goods class")
    valid_from = str(body.get("validFrom") or date.today().isoformat())
    try:
        date.fromisoformat(valid_from)
    except ValueError:
        fail(422, "validFrom", "validFrom must be a date")
    record = {
        "offer": offer_id,
        "version": version,
        "supplier": sup["id"],
        "module": module,
        "canonicalText": canonical_text(body),
        "goodsClass": {"scheme": "COICOP-2018", "code": code},
        "formsAccepted": ["voucher"],
        "validFrom": valid_from,
    }
    return record, crypto.hash_obj(record), sign(sup, record)


def register_version(sup: dict, record: dict, offer_hash: str, extra: dict | None = None):
    rec = {"acceptor": sup["id"], "offer": record["offer"], "version": str(record["version"]),
           "offerHash": offer_hash, "validFrom": record["validFrom"] + "T00:00:00Z", **(extra or {})}
    dep("POST", "/v0/offer-versions", {"record": rec, "signature": sign(sup, rec)})


def offers_of(conn, supplier_id: str, active_only=False) -> list[dict]:
    rows = conn.execute(
        "SELECT o.id, o.active, v.version, v.record, v.offer_hash, v.created_at FROM offers o "
        "JOIN offer_versions v ON v.offer_id=o.id WHERE o.supplier_id=%s ORDER BY o.created_at, v.version",
        (supplier_id,)).fetchall()
    out = {}
    for r in rows:
        o = out.setdefault(r["id"], {"id": r["id"], "active": r["active"], "versions": []})
        o["versions"].append({"version": r["version"], "offerHash": r["offer_hash"], "record": r["record"],
                              "createdAt": iso(r["created_at"])})
    res = [{**o, "current": o["versions"][-1]} for o in out.values()]
    return [o for o in res if o["active"]] if active_only else res


# --- app --------------------------------------------------------------------

def ensure_database():
    try:
        psycopg.connect(DATABASE_URL).close()
    except psycopg.OperationalError as e:
        if "does not exist" not in str(e):
            raise
        name = psycopg.conninfo.conninfo_to_dict(DATABASE_URL)["dbname"]
        admin = psycopg.conninfo.make_conninfo(DATABASE_URL, dbname="postgres")
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f'CREATE DATABASE "{name}"')


@asynccontextmanager
async def lifespan(_app):
    ensure_database()
    with db() as conn:
        conn.execute((HERE / "schema.sql").read_text())
    yield


app = FastAPI(title="L-euro reference supplier app", version="0.0.1", lifespan=lifespan,
              docs_url="/supplier/api/docs", openapi_url="/supplier/api/openapi.json", redoc_url=None)


@app.get("/supplier/api/health")
def health():
    with db() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/supplier/api/meta")
def meta():
    return {"allergens": ALLERGENS, "goods": GOODS, "modules": MODULES}


# --- staff sign-up and sign-in with passkeys --------------------------------

@app.post("/supplier/api/signup/start")
def signup_start(body: dict):
    name = str(body.get("name", "")).strip()
    if not 2 <= len(name) <= 120:
        fail(422, "name", "name must be 2–120 characters")
    sid = crypto.b64u(secrets.token_bytes(9))
    opts = generate_registration_options(
        rp_id=DOMAIN, rp_name="L-euro доставчик", user_id=sid.encode(), user_name=name,
        user_display_name=f"{name} (доставчик L-euro)", timeout=120000,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED))
    cid = new_id("cer_")
    with db() as conn:
        conn.execute("DELETE FROM ceremonies WHERE expires_at < now()")
        conn.execute("INSERT INTO ceremonies VALUES (%s,'signup',%s,%s,%s)",
                     (cid, opts.challenge, Jsonb({"name": name, "legalId": str(body.get("legalId", ""))[:40],
                                                  "sid": sid}), now() + CEREMONY))
    return {"ceremony": cid, "options": json.loads(options_to_json(opts))}


@app.post("/supplier/api/signup/finish")
def signup_finish(body: dict, response: Response):
    with db() as conn:
        c = conn.execute("DELETE FROM ceremonies WHERE id=%s AND kind='signup' AND expires_at > now() RETURNING *",
                         (body.get("ceremony"),)).fetchone()
        if not c:
            fail(400, "ceremony", "unknown or expired sign-up")
        try:
            v = verify_registration_response(credential=body["credential"], expected_challenge=c["challenge"],
                                             expected_rp_id=DOMAIN, expected_origin=ORIGIN,
                                             require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey registration failed: {e}")
        d = c["data"]
        sup_id = f"urn:l-euro:demo:supplier:{d['sid']}"
        priv = ec.generate_private_key(ec.SECP256R1())
        jwk = crypto.public_jwk(priv.public_key())
        reg = dep("POST", "/v0/demo/acceptors", {"id": sup_id, "name": d["name"], "jwk": jwk})
        pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()
        conn.execute("INSERT INTO suppliers (id, name, legal_id, private_pem, kid) VALUES (%s,%s,%s,%s,%s)",
                     (sup_id, d["name"], d["legalId"] or None, pem, reg["kid"]))
        conn.execute("INSERT INTO staff_credentials (id, supplier_id, public_key, sign_count) VALUES (%s,%s,%s,%s)",
                     (crypto.b64u(v.credential_id), sup_id, v.credential_public_key, v.sign_count))
        start_session(conn, response, sup_id)
    return {"supplier": sup_id}


@app.post("/supplier/api/login/start")
def login_start():
    opts = generate_authentication_options(rp_id=DOMAIN, timeout=120000,
                                           user_verification=UserVerificationRequirement.REQUIRED)
    cid = new_id("cer_")
    with db() as conn:
        conn.execute("DELETE FROM ceremonies WHERE expires_at < now()")
        conn.execute("INSERT INTO ceremonies (id, kind, challenge, expires_at) VALUES (%s,'login',%s,%s)",
                     (cid, opts.challenge, now() + CEREMONY))
    return {"ceremony": cid, "options": json.loads(options_to_json(opts))}


@app.post("/supplier/api/login/finish")
def login_finish(body: dict, response: Response):
    cred = body.get("credential") or {}
    with db() as conn:
        c = conn.execute("DELETE FROM ceremonies WHERE id=%s AND kind='login' AND expires_at > now() RETURNING *",
                         (body.get("ceremony"),)).fetchone()
        if not c:
            fail(400, "ceremony", "unknown or expired sign-in")
        sc = conn.execute("SELECT * FROM staff_credentials WHERE id=%s", (cred.get("id"),)).fetchone()
        if not sc:
            fail(400, "credential", "this passkey does not belong to a supplier on this node")
        try:
            v = verify_authentication_response(
                credential=cred, expected_challenge=c["challenge"], expected_rp_id=DOMAIN, expected_origin=ORIGIN,
                credential_public_key=bytes(sc["public_key"]), credential_current_sign_count=sc["sign_count"],
                require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey check failed: {e}")
        conn.execute("UPDATE staff_credentials SET sign_count=%s WHERE id=%s", (v.new_sign_count, sc["id"]))
        start_session(conn, response, sc["supplier_id"])
    return {"supplier": sc["supplier_id"]}


@app.post("/supplier/api/logout")
def logout(response: Response, sup_session: str | None = Cookie(None)):
    with db() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE token=%s", (sup_session,))
    response.delete_cookie("sup_session", path="/supplier")
    return {"ok": True}


@app.get("/supplier/api/me")
def me(sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
    return {"id": s["id"], "name": s["name"], "legalId": s["legal_id"], "kid": s["kid"],
            "catalogueUrl": f"{ORIGIN}/supplier/api/catalogue/{s['id']}"}


# --- offers and versions ----------------------------------------------------

@app.get("/supplier/api/offers")
def list_offers(sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        return {"offers": offers_of(conn, s["id"])}


@app.post("/supplier/api/offers")
def create_offer(body: dict, sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        n = conn.execute("SELECT count(*) AS n FROM offers WHERE supplier_id=%s", (s["id"],)).fetchone()["n"]
        if n >= 200:
            fail(429, "limit", "offer limit reached on this test node")
        oid = f"urn:l-euro:offer:{s['id'].rsplit(':', 1)[1]}:{crypto.b64u(secrets.token_bytes(6))}"
        record, h, sig = make_version(s, oid, 1, body)
        register_version(s, record, h)
        conn.execute("INSERT INTO offers (id, supplier_id) VALUES (%s,%s)", (oid, s["id"]))
        conn.execute("INSERT INTO offer_versions (offer_id, version, record, offer_hash, signature) "
                     "VALUES (%s,1,%s,%s,%s)", (oid, Jsonb(record), h, sig))
    return {"offer": oid, "version": 1, "offerHash": h}


@app.post("/supplier/api/offers/{offer_id}/versions")
def new_version(offer_id: str, body: dict, sup_session: str | None = Cookie(None)):
    """Any change of text, price, portion or composition creates a new version (v0.4, section 4)."""
    with db() as conn:
        s = current_supplier(conn, sup_session)
        last = conn.execute("SELECT v.* FROM offer_versions v JOIN offers o ON o.id=v.offer_id "
                            "WHERE o.id=%s AND o.supplier_id=%s ORDER BY v.version DESC LIMIT 1",
                            (offer_id, s["id"])).fetchone()
        if not last:
            fail(404, "not_found", "unknown offer")
        record, h, sig = make_version(s, offer_id, last["version"] + 1, body)
        same = {k: v for k, v in record.items() if k != "version"} == \
            {k: v for k, v in last["record"].items() if k != "version"}
        if same:
            fail(409, "unchanged", "nothing changed, so no new version was created")
        register_version(s, record, h)
        conn.execute("INSERT INTO offer_versions (offer_id, version, record, offer_hash, signature) "
                     "VALUES (%s,%s,%s,%s,%s)", (offer_id, record["version"], Jsonb(record), h, sig))
    return {"offer": offer_id, "version": record["version"], "offerHash": h}


@app.post("/supplier/api/offers/{offer_id}/active")
def set_active(offer_id: str, body: dict, sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        r = conn.execute("UPDATE offers SET active=%s WHERE id=%s AND supplier_id=%s RETURNING id",
                         (bool(body.get("active")), offer_id, s["id"])).fetchone()
        if not r:
            fail(404, "not_found", "unknown offer")
    return {"offer": offer_id, "active": bool(body.get("active"))}


@app.get("/supplier/api/catalogue/{supplier_id}")
def catalogue(supplier_id: str):
    """Public catalogue of the supplier: the current version of each active offer."""
    with db() as conn:
        s = conn.execute("SELECT id, name FROM suppliers WHERE id=%s", (supplier_id,)).fetchone()
        if not s:
            fail(404, "not_found", "unknown supplier")
        offers = offers_of(conn, supplier_id, active_only=True)
    return {"supplier": s, "offers": [{**o["current"]["record"], "offerHash": o["current"]["offerHash"]}
                                      for o in offers]}


# --- till: signed redemption requests (spec 7.3) -----------------------------

@app.post("/supplier/api/till")
def till_request(body: dict, sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        cur = conn.execute("SELECT v.* FROM offer_versions v JOIN offers o ON o.id=v.offer_id WHERE o.id=%s "
                           "AND o.supplier_id=%s AND o.active ORDER BY v.version DESC LIMIT 1",
                           (body.get("offer"), s["id"])).fetchone()
        if not cur:
            fail(404, "not_found", "unknown or inactive offer")
        ct = cur["record"]["canonicalText"]
        t = now()
        req = {"v": "0.1", "acceptor": s["id"],
               "offer": {"ref": cur["offer_id"], "version": str(cur["version"]), "offerHash": cur["offer_hash"],
                         "text": ct["title"] + (f" · {ct['portion']}" if ct.get("portion") else "")},
               "amount": ct["price"]["amount"], "unit": "EUR", "goodsClass": cur["record"]["goodsClass"],
               "nonce": crypto.b64u(secrets.token_bytes(16)), "issuedAt": iso(t), "expiresAt": iso(t + REQUEST_WINDOW)}
        req["acceptorSignature"] = sign(s, req)
        relayed = dep("POST", "/v0/requests", {"request": req})
        conn.execute("INSERT INTO till_requests (nonce, supplier_id, offer_id, version, request) VALUES (%s,%s,%s,%s,%s)",
                     (req["nonce"], s["id"], cur["offer_id"], cur["version"], Jsonb(req)))
    svg = segno.make(relayed["url"], error="m").svg_inline(scale=6, border=3, omitsize=True)
    return {"request": req, "url": relayed["url"], "qrSvg": svg}


@app.get("/supplier/api/till/{nonce}")
def till_status(nonce: str, sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        if not conn.execute("SELECT 1 FROM till_requests WHERE nonce=%s AND supplier_id=%s", (nonce, s["id"])).fetchone():
            fail(404, "not_found", "unknown request")
    return dep("GET", f"/v0/redeem/status/{nonce}")


@app.get("/supplier/api/till")
def till_history(sup_session: str | None = Cookie(None)):
    with db() as conn:
        s = current_supplier(conn, sup_session)
        rows = conn.execute("SELECT nonce, request, created_at FROM till_requests WHERE supplier_id=%s "
                            "ORDER BY created_at DESC LIMIT 20", (s["id"],)).fetchall()
    out = []
    for r in rows:
        st = dep("GET", f"/v0/redeem/status/{r['nonce']}")
        expired = r["request"]["expiresAt"] < iso(now())
        out.append({"nonce": r["nonce"], "text": r["request"]["offer"]["text"], "amount": r["request"]["amount"],
                    "createdAt": iso(r["created_at"]),
                    "status": "redeemed" if st["redeemed"] else ("expired" if expired else "open")})
    return {"requests": out}


# --- page -------------------------------------------------------------------

@app.get("/supplier")
def supplier_redirect():
    return RedirectResponse("/supplier/")


@app.get("/supplier/")
def supplier_page():
    return FileResponse(HERE / "static" / "supplier.html", headers={"Cache-Control": "no-store"})
