# SPDX-License-Identifier: EUPL-1.2
"""L-euro reference depositary: a minimal register for a test pilot.

Implements spec v0.1: holder accounts (партида) with passkeys (7.2), an
append-only hash-chained event log (6.1), and redemption over channel A
(7.3) with the evidence of 7.6. Not production software: see README.md.
"""
import json
from contextlib import asynccontextmanager
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import jsonschema
import psycopg
import segno
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi import Cookie, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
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
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from . import crypto

HERE = Path(__file__).parent
SCHEMAS = Path(os.environ.get("LEURO_SCHEMAS", HERE.parent / "schemas"))
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql:///leuro")
DOMAIN = os.environ.get("DOMAIN", "localhost")
ORIGIN = os.environ.get("ORIGIN", f"https://{DOMAIN}")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
DEMO = os.environ.get("DEMO", "1") == "1"
DEMO_MAX_ACCOUNTS = int(os.environ.get("DEMO_MAX_ACCOUNTS", "1000"))
MAX_WINDOW = timedelta(seconds=300)
SKEW = timedelta(seconds=30)
CEREMONY = timedelta(seconds=180)

DEMO_ACCEPTOR = "urn:l-euro:demo:acceptor:canteen"
DEMO_GOODS = {"scheme": "COICOP-2018", "code": "11.1"}
DEMO_MENU = [
    {"ref": "demo-lunch-1", "version": "1", "text": "Обедно меню 1: супа и основно", "amount": 5.2, "unit": "EUR"},
    {"ref": "demo-lunch-2", "version": "1", "text": "Обедно меню 2: вегетарианско", "amount": 4.8, "unit": "EUR"},
    {"ref": "demo-soup", "version": "1", "text": "Супа на деня", "amount": 2.0, "unit": "EUR"},
    {"ref": "demo-coupon-lunch", "version": "1", "text": "Обяд срещу талон или билет", "amount": 1, "unit": "count"},
]


def _schema(name):
    s = json.loads((SCHEMAS / name).read_text())
    return jsonschema.Draft202012Validator(s, format_checker=jsonschema.FormatChecker())


REQUEST_SCHEMA = _schema("redemption-request.schema.json")
ENTITLEMENT_SCHEMA = _schema("entitlement.schema.json")
EVENT_SCHEMA = _schema("event.schema.json")

@asynccontextmanager
async def lifespan(_app):
    startup()
    yield


app = FastAPI(title="L-euro reference depositary", version="0.0.1", lifespan=lifespan,
              docs_url="/v0/docs", openapi_url="/v0/openapi.json", redoc_url=None)


# --- helpers ----------------------------------------------------------------

def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def num(x) -> float | int:
    d = Decimal(str(x)).quantize(Decimal("0.01"))
    return int(d) if d == d.to_integral_value() else float(d)


def new_id(prefix: str) -> str:
    return f"{prefix}{crypto.b64u(secrets.token_bytes(16))}"


def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def fail(status: int, code: str, msg: str):
    raise HTTPException(status, {"error": code, "message": msg})


def require_admin(authorization: str | None):
    if not ADMIN_TOKEN:
        fail(403, "admin_disabled", "admin API is disabled on this node")
    if not secrets.compare_digest(authorization or "", f"Bearer {ADMIN_TOKEN}"):
        fail(401, "unauthorized", "bad admin token")


def valid_until(spec: str, start: datetime) -> datetime:
    m = re.fullmatch(r"P(\d+)([DM])", spec or "")
    if m:
        n = int(m.group(1))
        return start + (timedelta(days=n) if m.group(2) == "D" else timedelta(days=30 * n))
    return parse_time(spec)


def append_event(cur, account: str, etype: str, entitlement: str, actor: str,
                 occurred: datetime | None = None, **extra) -> dict:
    """Append one event to the account's hash chain (spec 6.1)."""
    cur.execute("SELECT last_seq, last_hash FROM accounts WHERE ref=%s FOR UPDATE", (account,))
    acc = cur.fetchone()
    t = now()
    doc = {
        "v": "0.1",
        "eventId": new_id("urn:l-euro:event:"),
        "type": etype,
        "entitlement": entitlement,
        "account": account,
        "seq": acc["last_seq"] + 1,
        "prevHash": acc["last_hash"],
        "occurredAt": iso(occurred or t),
        "recordedAt": iso(t),
        "actor": actor,
        **extra,
    }
    EVENT_SCHEMA.validate(doc)
    h = crypto.hash_obj(doc)
    cur.execute("INSERT INTO events (event_id, account_ref, seq, doc, hash) VALUES (%s,%s,%s,%s,%s)",
                (doc["eventId"], account, doc["seq"], Jsonb(doc), h))
    cur.execute("UPDATE accounts SET last_seq=%s, last_hash=%s WHERE ref=%s", (doc["seq"], h, account))
    return doc


def issue_and_load(cur, account: str, ent: dict, actor: str) -> dict:
    """Record issue and load of an entitlement for an existing account."""
    t = now()
    ent = {**ent, "holder": {"ref": account}, "status": "loaded"}
    ent.setdefault("id", new_id("urn:l-euro:entitlement:"))
    ent.setdefault("balance", ent.get("nominal"))
    ENTITLEMENT_SCHEMA.validate(ent)
    start = parse_time(ent["validFrom"]) if ent.get("validFrom", "load") != "load" else None
    until = valid_until(ent["validUntil"], max(start or t, t))
    cur.execute(
        """INSERT INTO entitlements (id, account_ref, doc, form, unit, balance, divisible,
           goods_scheme, goods_code, valid_from, valid_until, status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (ent["id"], account, Jsonb(ent), ent["form"], ent["unit"], Decimal(str(ent["balance"])),
         ent["divisible"], ent["goodsClass"]["scheme"], ent["goodsClass"]["code"], start, until, "loaded"))
    append_event(cur, account, "issue", ent["id"], actor, amount=num(ent["nominal"]), unit=ent["unit"])
    append_event(cur, account, "load", ent["id"], actor, amount=num(ent["balance"]), unit=ent["unit"],
                 balanceAfter=num(ent["balance"]))
    return ent


def covers(ent_code: str, offer_code: str) -> bool:
    return offer_code == ent_code or offer_code.startswith(ent_code + ".")


# --- startup ----------------------------------------------------------------

def startup():
    with db() as conn:
        conn.execute((HERE / "schema.sql").read_text())
        if DEMO:
            row = conn.execute("SELECT 1 FROM demo_keys WHERE acceptor_id=%s", (DEMO_ACCEPTOR,)).fetchone()
            if not row:
                priv = ec.generate_private_key(ec.SECP256R1())
                jwk = crypto.public_jwk(priv.public_key())
                pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()).decode()
                conn.execute("INSERT INTO acceptors (id, name, jwk, kid) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                             (DEMO_ACCEPTOR, "Демо кухня (тест)", Jsonb(jwk), crypto.jwk_thumbprint(jwk)))
                conn.execute("INSERT INTO demo_keys VALUES (%s,%s)", (DEMO_ACCEPTOR, pem))


@app.exception_handler(jsonschema.ValidationError)
def schema_error(_req: Request, exc: jsonschema.ValidationError):
    return JSONResponse({"detail": {"error": "schema", "message": exc.message,
                                    "path": list(exc.absolute_path)}}, status_code=422)


# --- public -----------------------------------------------------------------

@app.get("/v0/health")
def health():
    with db() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/v0/info")
def info():
    return {"service": "L-euro reference depositary (prototype)", "spec": "0.1", "version": app.version,
            "rpId": DOMAIN, "demo": DEMO, "admin": bool(ADMIN_TOKEN),
            "notice": "Test node. Demo entitlements have no monetary value."}


@app.get("/v0/acceptors/{acceptor_id}")
def get_acceptor(acceptor_id: str):
    with db() as conn:
        row = conn.execute("SELECT id, name, jwk, kid FROM acceptors WHERE id=%s", (acceptor_id,)).fetchone()
    if not row:
        fail(404, "not_found", "unknown acceptor")
    return row


# --- admin (issuer / operator) ---------------------------------------------

@app.post("/v0/acceptors")
def register_acceptor(body: dict, authorization: str | None = Header(None)):
    require_admin(authorization)
    jwk = body.get("jwk") or {}
    crypto.jwk_to_public(jwk)
    jwk = {k: jwk[k] for k in ("kty", "crv", "x", "y")}
    kid = crypto.jwk_thumbprint(jwk)
    with db() as conn:
        conn.execute("INSERT INTO acceptors (id, name, jwk, kid) VALUES (%s,%s,%s,%s)",
                     (body["id"], body.get("name", body["id"]), Jsonb(jwk), kid))
    return {"id": body["id"], "kid": kid}


@app.post("/v0/accounts")
def create_account(authorization: str | None = Header(None)):
    require_admin(authorization)
    ref = new_id("acct_")
    with db() as conn:
        conn.execute("INSERT INTO accounts (ref) VALUES (%s)", (ref,))
    return {"account": ref}


@app.post("/v0/accounts/{ref}/entitlements")
def issue_entitlement(ref: str, body: dict, authorization: str | None = Header(None)):
    require_admin(authorization)
    with db() as conn, conn.cursor() as cur:
        if not cur.execute("SELECT 1 FROM accounts WHERE ref=%s", (ref,)).fetchone():
            fail(404, "not_found", "unknown account")
        ent = issue_and_load(cur, ref, body, f"issuer:{body.get('issuer', {}).get('id', 'unknown')}")
    return ent


# --- holder: enrolment with passkey (7.2) -----------------------------------

@app.post("/v0/enrol/start")
def enrol_start():
    """Create a holder account and start passkey registration (demo mode)."""
    if not DEMO:
        fail(403, "demo_disabled", "self-service enrolment is only available in demo mode")
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        n = conn.execute("SELECT count(*) AS n FROM accounts").fetchone()["n"]
        if n >= DEMO_MAX_ACCOUNTS:
            fail(429, "demo_full", "demo account limit reached")
        ref = new_id("acct_")
        opts = generate_registration_options(
            rp_id=DOMAIN, rp_name="L-euro (тест)", user_id=ref.encode(), user_name="L-euro демо",
            user_display_name="L-euro демо партида", timeout=120000,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED))
        sid = new_id("ses_")
        conn.execute("INSERT INTO sessions (id, kind, account_ref, challenge, expires_at) VALUES (%s,'enrol',%s,%s,%s)",
                     (sid, ref, opts.challenge, now() + CEREMONY))
    return {"session": sid, "options": json.loads(options_to_json(opts))}


@app.post("/v0/enrol/finish")
def enrol_finish(body: dict):
    with db() as conn, conn.cursor() as cur:
        s = cur.execute("DELETE FROM sessions WHERE id=%s AND kind='enrol' AND expires_at > now() RETURNING *",
                        (body.get("session"),)).fetchone()
        if not s:
            fail(400, "session", "unknown or expired session")
        try:
            v = verify_registration_response(credential=body["credential"], expected_challenge=s["challenge"],
                                             expected_rp_id=DOMAIN, expected_origin=ORIGIN,
                                             require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey registration failed: {e}")
        ref = s["account_ref"]
        cur.execute("INSERT INTO accounts (ref) VALUES (%s)", (ref,))
        cur.execute("INSERT INTO credentials (id, account_ref, public_key, sign_count) VALUES (%s,%s,%s,%s)",
                    (crypto.b64u(v.credential_id), ref, v.credential_public_key, v.sign_count))
        if body.get("voucher"):
            # Enrolment from a voucher link: load that voucher instead of the demo one.
            ent = claim_voucher(cur, str(body["voucher"]), ref)
            return {"account": ref, "entitlement": ent["id"], "voucher": body["voucher"]}
        ent = issue_and_load(cur, ref, {
            "form": "voucher", "programme": "urn:l-euro:programme:demo-meal",
            "issuer": {"id": "urn:l-euro:demo:issuer"},
            "payers": [{"party": {"id": "urn:l-euro:demo:payer"}, "share": 1}],
            "acceptanceNetwork": {"category": "catering"},
            "unit": "EUR", "nominal": 50, "goodsClass": DEMO_GOODS, "divisible": True,
            "validFrom": "load", "validUntil": "P30D", "transferable": False, "convertible": False,
            "coverMode": "prepaid", "remainderRule": "extinguish",
            "signature": "DEMO-UNSIGNED", "revocationUri": f"{ORIGIN}/v0/revocation",
        }, "issuer:urn:l-euro:demo:issuer")
    return {"account": ref, "entitlement": ent["id"]}


@app.get("/v0/accounts/{ref}")
def get_account(ref: str):
    """Holder view. The account ref is an unguessable bearer reference in this prototype."""
    with db() as conn:
        if not conn.execute("SELECT 1 FROM accounts WHERE ref=%s", (ref,)).fetchone():
            fail(404, "not_found", "unknown account")
        ents = conn.execute("SELECT doc, balance, status, valid_from, valid_until FROM entitlements WHERE account_ref=%s "
                            "ORDER BY created_at", (ref,)).fetchall()
        evs = conn.execute("SELECT doc, hash FROM events WHERE account_ref=%s ORDER BY seq", (ref,)).fetchall()
    return {
        "account": ref,
        "entitlements": [{**e["doc"], "balance": num(e["balance"]), "status": e["status"],
                          "validUntil": iso(e["valid_until"]),
                          "validFrom": iso(e["valid_from"]) if e["valid_from"] else e["doc"].get("validFrom", "load")}
                         for e in ents],
        "events": [{**e["doc"], "hash": e["hash"]} for e in evs],
    }


@app.get("/v0/accounts/{ref}/verify")
def verify_chain(ref: str):
    with db() as conn:
        evs = conn.execute("SELECT doc, hash FROM events WHERE account_ref=%s ORDER BY seq", (ref,)).fetchall()
    prev, problems = "", []
    for i, e in enumerate(evs):
        d = e["doc"]
        if d["seq"] != i:
            problems.append(f"seq {d['seq']} at position {i}")
        if d["prevHash"] != prev:
            problems.append(f"broken link at seq {d['seq']}")
        if crypto.hash_obj(d) != e["hash"]:
            problems.append(f"hash mismatch at seq {d['seq']}")
        prev = e["hash"]
    return {"account": ref, "events": len(evs), "head": prev, "valid": not problems, "problems": problems}


# --- redemption, channel A (7.3) --------------------------------------------

def check_request(conn, req: dict) -> dict:
    REQUEST_SCHEMA.validate(req)
    acc = conn.execute("SELECT * FROM acceptors WHERE id=%s", (req["acceptor"],)).fetchone()
    if not acc:
        fail(400, "acceptor", "acceptor is not registered at this depositary")
    if crypto.jws_kid(req["acceptorSignature"]) not in (None, acc["kid"]):
        fail(400, "signature", "signature key is not the acceptor's registered key")
    if not crypto.verify_detached(crypto.jwk_to_public(acc["jwk"]), req["acceptorSignature"],
                                  crypto.unsigned(req)):
        fail(400, "signature", "acceptor signature is invalid")
    issued, expires, t = parse_time(req["issuedAt"]), parse_time(req["expiresAt"]), now()
    if issued > t + SKEW or expires < t or expires - issued > MAX_WINDOW:
        fail(400, "expired", "the request is outside its validity window")
    return acc


def public_result(result: dict) -> dict:
    """What anyone holding the request may learn: confirmation, not the holder's balance (spec 7)."""
    keep = ("eventId", "acceptor", "offer", "offerHash", "amount", "unit", "recordedAt")
    return {k: result[k] for k in keep}


def find_entitlement(conn, account: str, req: dict):
    rows = conn.execute(
        "SELECT * FROM entitlements WHERE account_ref=%s AND status='loaded' AND unit=%s AND goods_scheme=%s "
        "AND (valid_until IS NULL OR valid_until > now()) AND (valid_from IS NULL OR valid_from <= now()) "
        "AND balance >= %s ORDER BY valid_until NULLS LAST",
        (account, req["unit"], req["goodsClass"]["scheme"], Decimal(str(req["amount"])))).fetchall()
    for r in rows:
        allowed = (r["doc"].get("acceptanceNetwork") or {}).get("acceptors")
        if allowed and req["acceptor"] not in allowed:
            continue
        if covers(r["goods_code"], req["goodsClass"]["code"]) and (
                r["divisible"] or Decimal(str(req["amount"])) == Decimal(str(req["amount"])).to_integral_value()):
            return r
    return None


def check_offer(conn, acc: dict, req: dict):
    """Offer-version registry check (supplier interface v0.4, section 6)."""
    ov = conn.execute("SELECT * FROM offer_versions WHERE acceptor_id=%s AND offer_hash=%s",
                      (acc["id"], req["offer"]["offerHash"])).fetchone()
    if not ov:
        if acc["registered_offers_only"]:
            fail(400, "offer_unknown", "this offer version is not registered at the depositary")
        return None
    t = now()
    if (ov["valid_from"] and ov["valid_from"] > t) or (ov["valid_until"] and ov["valid_until"] < t):
        fail(400, "offer_expired", "this offer version is not valid now")
    if ov["available"] is not None and ov["available"] <= 0:
        fail(409, "sold_out", "no availability left for this offer")
    return ov


def relay_store(conn, req: dict):
    conn.execute("DELETE FROM relayed_requests WHERE expires_at < now() - interval '1 hour'")
    conn.execute("INSERT INTO relayed_requests (nonce, acceptor_id, request, expires_at) VALUES (%s,%s,%s,%s) "
                 "ON CONFLICT (nonce) DO NOTHING",
                 (req["nonce"], req["acceptor"], Jsonb(req), parse_time(req["expiresAt"])))


def get_relayed(nonce: str):
    with db() as conn:
        row = conn.execute("SELECT request FROM relayed_requests WHERE nonce=%s", (nonce,)).fetchone()
    if not row:
        fail(404, "not_found", "unknown or expired request")
    return row["request"]


@app.post("/v0/requests")
def relay_request(body: dict):
    """Acceptor systems post a signed redemption request and get a short QR reference."""
    req = body.get("request") or {}
    with db() as conn:
        acc = check_request(conn, req)
        check_offer(conn, acc, req)
        relay_store(conn, req)
    return {"nonce": req["nonce"], "url": f"{ORIGIN}/app/#q={req['nonce']}"}


@app.get("/v0/requests/{nonce}")
def relayed_request(nonce: str):
    return get_relayed(nonce)


@app.post("/v0/offer-versions")
def register_offer_version(body: dict):
    """Register the hash of a signed offer version, with optional validity and availability."""
    rec, sig = body.get("record") or {}, body.get("signature") or ""
    for k in ("acceptor", "offer", "version", "offerHash"):
        if not isinstance(rec.get(k), (str, int)) or rec.get(k) == "":
            fail(422, "schema", f"record.{k} is required")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", str(rec["offerHash"])):
        fail(422, "schema", "offerHash must be base64url SHA-256")
    avail = rec.get("available")
    if avail is not None and (not isinstance(avail, int) or avail < 0):
        fail(422, "schema", "available must be a non-negative integer")
    with db() as conn:
        acc = conn.execute("SELECT * FROM acceptors WHERE id=%s", (rec["acceptor"],)).fetchone()
        if not acc:
            fail(400, "acceptor", "acceptor is not registered at this depositary")
        if not crypto.verify_detached(crypto.jwk_to_public(acc["jwk"]), sig, rec):
            fail(400, "signature", "signature over the record is invalid")
        conn.execute(
            """INSERT INTO offer_versions (acceptor_id, offer_hash, offer, version, valid_from, valid_until,
               available, record, signature) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (acceptor_id, offer_hash) DO UPDATE SET valid_from=EXCLUDED.valid_from,
               valid_until=EXCLUDED.valid_until, available=EXCLUDED.available, record=EXCLUDED.record,
               signature=EXCLUDED.signature, updated_at=now()""",
            (acc["id"], rec["offerHash"], str(rec["offer"]), str(rec["version"]),
             parse_time(rec["validFrom"]) if rec.get("validFrom") else None,
             parse_time(rec["validUntil"]) if rec.get("validUntil") else None,
             avail, Jsonb(rec), sig))
    return {"registered": True, "offerHash": rec["offerHash"], "available": avail}


@app.get("/v0/offer-versions/{acceptor_id}/{offer_hash}")
def get_offer_version(acceptor_id: str, offer_hash: str):
    with db() as conn:
        row = conn.execute("SELECT offer, version, offer_hash, valid_from, valid_until, available "
                           "FROM offer_versions WHERE acceptor_id=%s AND offer_hash=%s",
                           (acceptor_id, offer_hash)).fetchone()
    if not row:
        fail(404, "not_found", "unknown offer version")
    return row


@app.post("/v0/demo/acceptors")
def demo_register_acceptor(body: dict):
    """Demo mode: a supplier system (for example Syndical) registers a supplier's public key."""
    if not DEMO:
        fail(404, "not_found", "demo disabled")
    aid = str(body.get("id", ""))
    if not re.fullmatch(r"urn:l-euro:demo:supplier:[A-Za-z0-9_-]{6,64}", aid):
        fail(422, "schema", "id must look like urn:l-euro:demo:supplier:<id>")
    jwk = body.get("jwk") or {}
    crypto.jwk_to_public(jwk)
    jwk = {k: jwk[k] for k in ("kty", "crv", "x", "y")}
    with db() as conn:
        n = conn.execute("SELECT count(*) AS n FROM acceptors WHERE id LIKE 'urn:l-euro:demo:supplier:%%'").fetchone()["n"]
        if n >= 200:
            fail(429, "demo_full", "demo supplier limit reached")
        conn.execute("INSERT INTO acceptors (id, name, jwk, kid, registered_offers_only) VALUES (%s,%s,%s,%s,true)",
                     (aid, str(body.get("name", aid))[:120], Jsonb(jwk), crypto.jwk_thumbprint(jwk)))
    return {"id": aid, "kid": crypto.jwk_thumbprint(jwk)}


@app.post("/v0/redeem/start")
def redeem_start(body: dict):
    req, account = body.get("request") or {}, body.get("account")
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        done = conn.execute("SELECT result FROM redemptions WHERE nonce=%s", (req.get("nonce"),)).fetchone()
        if done:
            return {"status": "redeemed", "result": public_result(done["result"])}
        acc = check_request(conn, req)
        check_offer(conn, acc, req)
        ent = find_entitlement(conn, account, req)
        if not ent:
            fail(402, "not_covered", "no entitlement covers this goods class and amount")
        creds = conn.execute("SELECT id FROM credentials WHERE account_ref=%s", (account,)).fetchall()
        dep_nonce = secrets.token_bytes(16)
        challenge = crypto.sha256(crypto.jcs(req) + ent["id"].encode() + dep_nonce)
        opts = generate_authentication_options(
            rp_id=DOMAIN, challenge=challenge, timeout=120000,
            allow_credentials=[PublicKeyCredentialDescriptor(id=crypto.b64u_dec(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED)
        sid = new_id("ses_")
        conn.execute("INSERT INTO sessions (id, kind, account_ref, challenge, data, expires_at) "
                     "VALUES (%s,'redeem',%s,%s,%s,%s)",
                     (sid, account, challenge, Jsonb({"request": req, "entitlement": ent["id"],
                                                      "depositaryNonce": crypto.b64u(dep_nonce)}),
                      min(now() + CEREMONY, parse_time(req["expiresAt"]))))
    return {
        "status": "confirm",
        "session": sid,
        "display": {"acceptor": acc["name"], "acceptorId": acc["id"], "offer": req["offer"],
                    "amount": req["amount"], "unit": req["unit"], "balance": num(ent["balance"]),
                    "entitlement": ent["id"]},
        "options": json.loads(options_to_json(opts)),
    }


@app.post("/v0/redeem/finish")
def redeem_finish(body: dict):
    cred = body.get("credential") or {}
    with db() as conn, conn.cursor() as cur:
        s = cur.execute("DELETE FROM sessions WHERE id=%s AND kind='redeem' AND expires_at > now() RETURNING *",
                        (body.get("session"),)).fetchone()
        if not s:
            fail(400, "session", "unknown or expired session")
        req, account = s["data"]["request"], s["account_ref"]
        c = cur.execute("SELECT * FROM credentials WHERE id=%s AND account_ref=%s",
                        (cred.get("id"), account)).fetchone()
        if not c:
            fail(400, "credential", "passkey is not registered for this account")
        try:
            v = verify_authentication_response(
                credential=cred, expected_challenge=s["challenge"], expected_rp_id=DOMAIN,
                expected_origin=ORIGIN, credential_public_key=bytes(c["public_key"]),
                credential_current_sign_count=c["sign_count"], require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey check failed: {e}")
        # Serialise per account, then re-check idempotency and balance.
        cur.execute("SELECT 1 FROM accounts WHERE ref=%s FOR UPDATE", (account,))
        done = cur.execute("SELECT result FROM redemptions WHERE nonce=%s", (req["nonce"],)).fetchone()
        if done:
            return {"status": "redeemed", "result": public_result(done["result"])}
        ent = cur.execute("SELECT * FROM entitlements WHERE id=%s FOR UPDATE", (s["data"]["entitlement"],)).fetchone()
        amount = Decimal(str(req["amount"]))
        if ent["status"] != "loaded" or ent["balance"] < amount:
            fail(402, "not_covered", "balance no longer covers the amount")
        ov = cur.execute("SELECT available FROM offer_versions WHERE acceptor_id=%s AND offer_hash=%s FOR UPDATE",
                         (req["acceptor"], req["offer"]["offerHash"])).fetchone()
        if ov and ov["available"] is not None:
            if ov["available"] <= 0:
                fail(409, "sold_out", "no availability left for this offer")
            cur.execute("UPDATE offer_versions SET available=available-1 WHERE acceptor_id=%s AND offer_hash=%s",
                        (req["acceptor"], req["offer"]["offerHash"]))
        after = ent["balance"] - amount
        status = "loaded" if after > 0 else "redeemed"
        cur.execute("UPDATE entitlements SET balance=%s, status=%s WHERE id=%s", (after, status, ent["id"]))
        cur.execute("UPDATE credentials SET sign_count=%s WHERE id=%s", (v.new_sign_count, c["id"]))
        r = cred.get("response", {})
        ev = append_event(
            cur, account, "redeem", ent["id"], f"acceptor:{req['acceptor']}",
            amount=num(amount), unit=req["unit"], balanceAfter=num(after), idempotencyKey=req["nonce"],
            evidence={"offerHash": req["offer"]["offerHash"], "acceptorSignature": req["acceptorSignature"],
                      "webauthn": {"credentialId": c["id"], "authenticatorData": r.get("authenticatorData", ""),
                                   "clientDataJSON": r.get("clientDataJSON", ""),
                                   "signature": r.get("signature", "")}})
        result = {"eventId": ev["eventId"], "acceptor": req["acceptor"], "offer": req["offer"]["ref"],
                  "offerHash": req["offer"]["offerHash"], "amount": num(amount), "unit": req["unit"],
                  "balanceAfter": num(after), "recordedAt": ev["recordedAt"]}
        cur.execute("INSERT INTO redemptions (nonce, event_id, acceptor_id, result) VALUES (%s,%s,%s,%s)",
                    (req["nonce"], ev["eventId"], req["acceptor"], Jsonb(result)))
    return {"status": "redeemed", "result": result}


@app.get("/v0/redeem/status/{nonce}")
def redeem_status(nonce: str):
    """For the acceptor system: has this request been redeemed? (stands in for the webhook of 7.3)"""
    with db() as conn:
        row = conn.execute("SELECT result FROM redemptions WHERE nonce=%s", (nonce,)).fetchone()
    if not row:
        return {"redeemed": False, "result": None}
    return {"redeemed": True, "result": public_result(row["result"])}


# --- demo acceptor ----------------------------------------------------------

def demo_offer(item: dict) -> dict:
    canonical = {"ref": item["ref"], "version": item["version"], "text": item["text"],
                 "amount": item["amount"], "unit": item["unit"], "goodsClass": DEMO_GOODS}
    return {**canonical, "offerHash": crypto.hash_obj(canonical)}


@app.get("/v0/demo/menu")
def demo_menu():
    if not DEMO:
        fail(404, "not_found", "demo disabled")
    return {"acceptor": DEMO_ACCEPTOR, "items": [demo_offer(i) for i in DEMO_MENU]}


@app.post("/v0/demo/request")
def demo_request(body: dict):
    """Acts as the demo kitchen's till: creates and signs a redemption request."""
    if not DEMO:
        fail(404, "not_found", "demo disabled")
    item = next((i for i in DEMO_MENU if i["ref"] == body.get("ref")), None)
    if not item:
        fail(400, "item", "unknown menu item")
    o = demo_offer(item)
    with db() as conn:
        k = conn.execute("SELECT d.private_pem, a.kid FROM demo_keys d JOIN acceptors a ON a.id=d.acceptor_id "
                         "WHERE d.acceptor_id=%s", (DEMO_ACCEPTOR,)).fetchone()
    priv = serialization.load_pem_private_key(k["private_pem"].encode(), None)
    t = now()
    req = {"v": "0.1", "acceptor": DEMO_ACCEPTOR,
           "offer": {"ref": o["ref"], "version": o["version"], "offerHash": o["offerHash"], "text": o["text"]},
           "amount": o["amount"], "unit": o["unit"], "goodsClass": DEMO_GOODS,
           "nonce": crypto.b64u(secrets.token_bytes(16)), "issuedAt": iso(t), "expiresAt": iso(t + timedelta(seconds=120))}
    req["acceptorSignature"] = crypto.sign_detached(priv, k["kid"], req)
    with db() as conn:
        relay_store(conn, req)
    # The full request (`#r=`) makes a QR code too dense for many phone cameras,
    # so the demo till shows a short reference (`#q=`) that the holder app resolves.
    url = f"{ORIGIN}/app/#q={req['nonce']}"
    full_url = f"{ORIGIN}/app/#r={crypto.b64u(json.dumps(req, separators=(',', ':'), ensure_ascii=False).encode())}"
    svg = segno.make(url, error="m").svg_inline(scale=6, border=3, omitsize=True)
    return {"request": req, "url": url, "fullUrl": full_url, "qrSvg": svg}


@app.get("/v0/demo/acceptor/report")
def demo_acceptor_report():
    """Demo till: today's redemptions at the demo acceptor, per offer. A real acceptor's
    system would fetch this for its own key only; it never names holders."""
    if not DEMO:
        fail(404, "not_found", "demo disabled")
    with db() as conn:
        rows = conn.execute(
            "SELECT result->>'offer' AS offer, result->>'unit' AS unit, count(*) AS n, "
            "sum((result->>'amount')::numeric) AS amount FROM redemptions "
            "WHERE acceptor_id=%s AND created_at >= date_trunc('day', now()) GROUP BY 1, 2 ORDER BY 1",
            (DEMO_ACCEPTOR,)).fetchall()
    return {"acceptor": DEMO_ACCEPTOR, "since": iso(now().replace(hour=0, minute=0, second=0)),
            "items": [{"offer": r["offer"], "unit": r["unit"], "redemptions": r["n"], "amount": num(r["amount"])}
                      for r in rows]}


@app.get("/v0/demo/request/{nonce}")
def demo_request_get(nonce: str):
    return get_relayed(nonce)


# --- vouchers as links (/v/<code>) -----------------------------------------
#
# An issuer creates a batch of vouchers. Each voucher is a one-time code; its
# link opens the holder app, and whoever confirms with a passkey gets the
# entitlement loaded into their account. The issuer sees per voucher only
# whether it was claimed, and spending only as totals per batch.

ISSUER_COOKIE = "leuro_issuer"
ISSUER_SESSION = timedelta(hours=12)
MAX_BATCH = 200


def voucher_link(code: str) -> str:
    return f"{ORIGIN}/v/{code}"


def voucher_state(v: dict) -> str:
    if v["status"] == "revoked":
        return "revoked"
    if v["status"] == "issued":
        return "expired" if v["claim_until"] and v["claim_until"] < now() else "issued"
    return "expired" if v.get("valid_until") and v["valid_until"] < now() else "claimed"


def claim_voucher(cur, code: str, account: str) -> dict:
    """Atomically turn an unclaimed voucher into an entitlement of the account."""
    v = cur.execute("SELECT v.*, b.template, b.issuer_id, b.claim_until FROM vouchers v "
                    "JOIN voucher_batches b ON b.id=v.batch_id WHERE v.code=%s FOR UPDATE OF v", (code,)).fetchone()
    if not v:
        fail(404, "not_found", "unknown voucher")
    if v["status"] == "claimed":
        e = cur.execute("SELECT doc, account_ref FROM entitlements WHERE id=%s", (v["entitlement_id"],)).fetchone()
        if e["account_ref"] == account:
            return e["doc"]
        fail(409, "claimed", "this voucher has already been claimed")
    if v["status"] == "revoked":
        fail(410, "revoked", "this voucher has been revoked by its issuer")
    if v["claim_until"] and v["claim_until"] < now():
        fail(410, "expired", "the claim period of this voucher has ended")
    ent = issue_and_load(cur, account, v["template"], f"issuer:{v['issuer_id']}")
    cur.execute("UPDATE vouchers SET status='claimed', entitlement_id=%s, claimed_at=now() WHERE code=%s",
                (ent["id"], code))
    return ent


@app.get("/v0/vouchers/{code}")
def voucher_preview(code: str):
    """Public preview for whoever holds the link: what the voucher gives, not who holds it."""
    with db() as conn:
        v = conn.execute(
            "SELECT v.status, v.entitlement_id, b.title, b.template, b.claim_until, i.name AS issuer, "
            "e.valid_until FROM vouchers v JOIN voucher_batches b ON b.id=v.batch_id "
            "JOIN issuers i ON i.id=b.issuer_id LEFT JOIN entitlements e ON e.id=v.entitlement_id "
            "WHERE v.code=%s", (code,)).fetchone()
        if not v:
            fail(404, "not_found", "unknown voucher")
        t = v["template"]
        ids = (t.get("acceptanceNetwork") or {}).get("acceptors") or []
        names = [r["name"] for r in conn.execute("SELECT name FROM acceptors WHERE id = ANY(%s) ORDER BY name",
                                                 (ids,)).fetchall()] if ids else []
    return {"code": code, "title": v["title"], "issuer": v["issuer"], "amount": num(t["nominal"]),
            "unit": t["unit"], "form": t["form"], "goodsClass": t["goodsClass"],
            "validFrom": t["validFrom"], "validUntil": t["validUntil"],
            "claimUntil": iso(v["claim_until"]) if v["claim_until"] else None,
            "acceptors": names, "status": voucher_state(v)}


@app.post("/v0/vouchers/{code}/claim/start")
def voucher_claim_start(code: str, body: dict):
    account = body.get("account")
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        if not conn.execute("SELECT 1 FROM accounts WHERE ref=%s", (account,)).fetchone():
            fail(404, "not_found", "unknown account")
        if not conn.execute("SELECT 1 FROM vouchers WHERE code=%s", (code,)).fetchone():
            fail(404, "not_found", "unknown voucher")
        creds = conn.execute("SELECT id FROM credentials WHERE account_ref=%s", (account,)).fetchall()
        challenge = crypto.sha256(b"l-euro:claim:" + code.encode() + account.encode() + secrets.token_bytes(16))
        opts = generate_authentication_options(
            rp_id=DOMAIN, challenge=challenge, timeout=120000,
            allow_credentials=[PublicKeyCredentialDescriptor(id=crypto.b64u_dec(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED)
        sid = new_id("ses_")
        conn.execute("INSERT INTO sessions (id, kind, account_ref, challenge, data, expires_at) "
                     "VALUES (%s,'claim',%s,%s,%s,%s)", (sid, account, challenge, Jsonb({"code": code}),
                                                         now() + CEREMONY))
    return {"session": sid, "options": json.loads(options_to_json(opts))}


@app.post("/v0/vouchers/claim/finish")
def voucher_claim_finish(body: dict):
    cred = body.get("credential") or {}
    with db() as conn, conn.cursor() as cur:
        s = cur.execute("DELETE FROM sessions WHERE id=%s AND kind='claim' AND expires_at > now() RETURNING *",
                        (body.get("session"),)).fetchone()
        if not s:
            fail(400, "session", "unknown or expired session")
        c = cur.execute("SELECT * FROM credentials WHERE id=%s AND account_ref=%s",
                        (cred.get("id"), s["account_ref"])).fetchone()
        if not c:
            fail(400, "credential", "passkey is not registered for this account")
        try:
            v = verify_authentication_response(
                credential=cred, expected_challenge=s["challenge"], expected_rp_id=DOMAIN,
                expected_origin=ORIGIN, credential_public_key=bytes(c["public_key"]),
                credential_current_sign_count=c["sign_count"], require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey check failed: {e}")
        cur.execute("UPDATE credentials SET sign_count=%s WHERE id=%s", (v.new_sign_count, c["id"]))
        ent = claim_voucher(cur, s["data"]["code"], s["account_ref"])
    return {"status": "claimed", "entitlement": ent["id"], "amount": num(ent["nominal"]), "unit": ent["unit"]}


# --- issuer dashboard (/issuer/) --------------------------------------------

def set_issuer_cookie(cur, resp: Response, issuer_id: str):
    token = secrets.token_urlsafe(32)
    cur.execute("DELETE FROM issuer_sessions WHERE expires_at < now()")
    cur.execute("INSERT INTO issuer_sessions VALUES (%s,%s,%s)",
                (crypto.b64u(crypto.sha256(token.encode())), issuer_id, now() + ISSUER_SESSION))
    resp.set_cookie(ISSUER_COOKIE, token, max_age=int(ISSUER_SESSION.total_seconds()), httponly=True,
                    secure=ORIGIN.startswith("https://"), samesite="strict", path="/")


def current_issuer(conn, token: str | None) -> dict:
    if not token:
        fail(401, "login", "sign in as an issuer first")
    row = conn.execute("SELECT i.* FROM issuer_sessions s JOIN issuers i ON i.id=s.issuer_id "
                       "WHERE s.token_hash=%s AND s.expires_at > now()",
                       (crypto.b64u(crypto.sha256(token.encode())),)).fetchone()
    if not row:
        fail(401, "login", "sign in as an issuer first")
    return row


@app.post("/v0/issuer/signup/start")
def issuer_signup_start(body: dict):
    """Demo mode: anyone may open a test issuer with a passkey."""
    if not DEMO:
        fail(403, "demo_disabled", "issuer self-service is only available in demo mode")
    name = str(body.get("name") or "").strip()[:120]
    if not name:
        fail(422, "schema", "name is required")
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        if conn.execute("SELECT count(*) AS n FROM issuers").fetchone()["n"] >= 200:
            fail(429, "demo_full", "demo issuer limit reached")
        iid = new_id("urn:l-euro:demo:issuer:")
        opts = generate_registration_options(
            rp_id=DOMAIN, rp_name="L-euro (тест)", user_id=iid.encode(), user_name=f"Издател: {name}",
            user_display_name=f"L-euro издател · {name}", timeout=120000,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED))
        sid = new_id("ses_")
        conn.execute("INSERT INTO sessions (id, kind, account_ref, challenge, data, expires_at) "
                     "VALUES (%s,'issuer-signup',%s,%s,%s,%s)",
                     (sid, iid, opts.challenge, Jsonb({"name": name}), now() + CEREMONY))
    return {"session": sid, "options": json.loads(options_to_json(opts))}


@app.post("/v0/issuer/signup/finish")
def issuer_signup_finish(body: dict, response: Response):
    with db() as conn, conn.cursor() as cur:
        s = cur.execute("DELETE FROM sessions WHERE id=%s AND kind='issuer-signup' AND expires_at > now() "
                        "RETURNING *", (body.get("session"),)).fetchone()
        if not s:
            fail(400, "session", "unknown or expired session")
        try:
            v = verify_registration_response(credential=body["credential"], expected_challenge=s["challenge"],
                                             expected_rp_id=DOMAIN, expected_origin=ORIGIN,
                                             require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey registration failed: {e}")
        iid = s["account_ref"]
        cur.execute("INSERT INTO issuers (id, name) VALUES (%s,%s)", (iid, s["data"]["name"]))
        cur.execute("INSERT INTO issuer_credentials (id, issuer_id, public_key, sign_count) VALUES (%s,%s,%s,%s)",
                    (crypto.b64u(v.credential_id), iid, v.credential_public_key, v.sign_count))
        set_issuer_cookie(cur, response, iid)
    return {"issuer": iid, "name": s["data"]["name"]}


@app.post("/v0/issuer/login/start")
def issuer_login_start():
    opts = generate_authentication_options(rp_id=DOMAIN, timeout=120000,
                                           user_verification=UserVerificationRequirement.REQUIRED)
    sid = new_id("ses_")
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        conn.execute("INSERT INTO sessions (id, kind, challenge, expires_at) VALUES (%s,'issuer-login',%s,%s)",
                     (sid, opts.challenge, now() + CEREMONY))
    return {"session": sid, "options": json.loads(options_to_json(opts))}


@app.post("/v0/issuer/login/finish")
def issuer_login_finish(body: dict, response: Response):
    cred = body.get("credential") or {}
    with db() as conn, conn.cursor() as cur:
        s = cur.execute("DELETE FROM sessions WHERE id=%s AND kind='issuer-login' AND expires_at > now() "
                        "RETURNING *", (body.get("session"),)).fetchone()
        if not s:
            fail(400, "session", "unknown or expired session")
        c = cur.execute("SELECT c.*, i.name FROM issuer_credentials c JOIN issuers i ON i.id=c.issuer_id "
                        "WHERE c.id=%s", (cred.get("id"),)).fetchone()
        if not c:
            fail(400, "credential", "this passkey does not belong to an issuer on this node")
        try:
            v = verify_authentication_response(
                credential=cred, expected_challenge=s["challenge"], expected_rp_id=DOMAIN,
                expected_origin=ORIGIN, credential_public_key=bytes(c["public_key"]),
                credential_current_sign_count=c["sign_count"], require_user_verification=True)
        except Exception as e:
            fail(400, "webauthn", f"passkey check failed: {e}")
        cur.execute("UPDATE issuer_credentials SET sign_count=%s WHERE id=%s", (v.new_sign_count, c["id"]))
        set_issuer_cookie(cur, response, c["issuer_id"])
    return {"issuer": c["issuer_id"], "name": c["name"]}


@app.post("/v0/issuer/logout")
def issuer_logout(response: Response, leuro_issuer: str | None = Cookie(None)):
    if leuro_issuer:
        with db() as conn:
            conn.execute("DELETE FROM issuer_sessions WHERE token_hash=%s",
                         (crypto.b64u(crypto.sha256(leuro_issuer.encode())),))
    response.delete_cookie(ISSUER_COOKIE, path="/")
    return {"ok": True}


@app.get("/v0/issuer/me")
def issuer_me(leuro_issuer: str | None = Cookie(None)):
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
    return {"issuer": i["id"], "name": i["name"]}


@app.get("/v0/issuer/acceptors")
def issuer_acceptors(leuro_issuer: str | None = Cookie(None)):
    """Acceptors registered at this node, to restrict where a batch may be used."""
    with db() as conn:
        current_issuer(conn, leuro_issuer)
        rows = conn.execute("SELECT id, name FROM acceptors ORDER BY name").fetchall()
    return {"acceptors": rows}


KINDS = {"amount": "voucher", "coupon": "coupon", "ticket": "ticket"}


def opt_time(body: dict, key: str) -> datetime | None:
    if not body.get(key):
        return None
    try:
        return parse_time(str(body[key]))
    except ValueError:
        fail(422, "schema", f"{key} must be an ISO 8601 date-time")


def batch_template(issuer: dict, batch_id: str, body: dict) -> tuple[dict, datetime | None]:
    """Entitlement template of a batch. Kinds (spec 3.2): amount = voucher in EUR,
    coupon = N portions (count), ticket = one entry in a fixed time window (count 1)."""
    title = str(body.get("title") or "").strip()[:120]
    kind = body.get("kind", "amount")
    if kind not in KINDS:
        fail(422, "schema", "kind must be amount, coupon or ticket")
    days, count = body.get("validDays", 30), body.get("count")
    code = str(body.get("goodsCode") or DEMO_GOODS["code"])
    acceptors = body.get("acceptors") or []
    start, end = opt_time(body, "validFrom"), opt_time(body, "validTo")
    if not title:
        fail(422, "schema", "title is required")
    if kind == "amount":
        try:
            amount = Decimal(str(body.get("amount"))).quantize(Decimal("0.01"))
        except Exception:
            fail(422, "schema", "amount must be a number")
        if not (Decimal("0.01") <= amount <= Decimal("500")):
            fail(422, "schema", "amount must be between 0.01 and 500")
        unit, divisible = "EUR", bool(body.get("divisible", True))
    else:
        amount = body.get("portions", 1) if kind == "coupon" else 1
        if not isinstance(amount, int) or not 1 <= amount <= 60:
            fail(422, "schema", "portions must be between 1 and 60")
        unit, divisible = "count", False
        if kind == "ticket" and not (start and end):
            fail(422, "schema", "a ticket needs validFrom and validTo")
    if not isinstance(count, int) or not 1 <= count <= MAX_BATCH:
        fail(422, "schema", f"count must be between 1 and {MAX_BATCH}")
    if not end and (not isinstance(days, int) or not 1 <= days <= 366):
        fail(422, "schema", "validDays must be between 1 and 366")
    if end and (end <= now() or (start and end <= start)):
        fail(422, "schema", "validTo must be in the future and after validFrom")
    if not re.fullmatch(r"\d{2}(\.\d{1,2}){0,3}", code):
        fail(422, "schema", "goodsCode must be a COICOP-2018 code such as 11.1")
    if not isinstance(acceptors, list) or not all(isinstance(a, str) for a in acceptors):
        fail(422, "schema", "acceptors must be a list of acceptor ids")
    claim_until = None
    if body.get("claimUntil"):
        try:
            claim_until = datetime.fromisoformat(str(body["claimUntil"])[:10]).replace(
                tzinfo=timezone.utc) + timedelta(days=1, seconds=-1)
        except ValueError:
            fail(422, "schema", "claimUntil must be a date YYYY-MM-DD")
        if claim_until < now():
            fail(422, "schema", "claimUntil is in the past")
    if end:  # nothing to claim once the window has closed
        claim_until = min(claim_until, end) if claim_until else end
    network = {"category": "catering", **({"acceptors": acceptors} if acceptors else {})}
    t = {"form": KINDS[kind], "programme": f"urn:l-euro:programme:{batch_id}",
         "issuer": {"id": issuer["id"]},
         "payers": [{"party": {"id": issuer["id"]}, "share": 1}],
         "acceptanceNetwork": network, "unit": unit, "nominal": num(amount),
         "goodsClass": {"scheme": "COICOP-2018", "code": code}, "divisible": divisible,
         "validFrom": iso(start) if start else "load", "validUntil": iso(end) if end else f"P{days}D",
         "transferable": False, "convertible": False,
         "coverMode": "prepaid", "remainderRule": "extinguish",
         "signature": "DEMO-UNSIGNED", "revocationUri": f"{ORIGIN}/v0/revocation"}
    ENTITLEMENT_SCHEMA.validate({**t, "id": "urn:l-euro:entitlement:check", "holder": {"ref": "acct_check"},
                                 "balance": t["nominal"], "status": "loaded"})
    return t, claim_until


BATCH_TOTALS = """
SELECT b.id, b.title, b.nominal, b.unit, b.claim_until, b.created_at, b.template,
  count(v.code) AS total,
  count(*) FILTER (WHERE v.status='issued' AND (b.claim_until IS NULL OR b.claim_until > now())) AS issued,
  count(*) FILTER (WHERE v.status='claimed') AS claimed,
  count(*) FILTER (WHERE v.status='revoked') AS revoked,
  count(*) FILTER (WHERE v.status='issued' AND b.claim_until <= now()) AS unclaimed_expired,
  count(*) FILTER (WHERE v.status='claimed' AND e.balance = 0) AS used_up,
  coalesce(sum(b.nominal - e.balance) FILTER (WHERE v.status='claimed'), 0) AS redeemed,
  coalesce(sum(e.balance) FILTER (WHERE v.status='claimed' AND e.valid_until > now()), 0) AS outstanding,
  coalesce(sum(e.balance) FILTER (WHERE v.status='claimed' AND e.valid_until <= now()), 0) AS lapsed
FROM voucher_batches b LEFT JOIN vouchers v ON v.batch_id=b.id LEFT JOIN entitlements e ON e.id=v.entitlement_id
WHERE b.issuer_id=%s {extra} GROUP BY b.id ORDER BY b.created_at DESC
"""


def batch_view(r: dict) -> dict:
    t = r["template"]
    return {"id": r["id"], "title": r["title"], "amount": num(r["nominal"]), "unit": r["unit"],
            "kind": next(k for k, f in KINDS.items() if f == t["form"]),
            "goodsClass": t["goodsClass"], "validFrom": t["validFrom"], "validUntil": t["validUntil"],
            "acceptors": (t.get("acceptanceNetwork") or {}).get("acceptors") or [],
            "claimUntil": iso(r["claim_until"]) if r["claim_until"] else None, "createdAt": iso(r["created_at"]),
            "counts": {k: r[k] for k in ("total", "issued", "claimed", "revoked", "unclaimed_expired", "used_up")},
            "totals": {"issued": num(r["nominal"] * r["total"]), "redeemed": num(r["redeemed"]),
                       "outstanding": num(r["outstanding"]), "lapsed": num(r["lapsed"])}}


@app.get("/v0/issuer/batches")
def issuer_batches(leuro_issuer: str | None = Cookie(None)):
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
        rows = conn.execute(BATCH_TOTALS.format(extra=""), (i["id"],)).fetchall()
    return {"batches": [batch_view(r) for r in rows]}


@app.post("/v0/issuer/batches")
def issuer_create_batch(body: dict, leuro_issuer: str | None = Cookie(None)):
    with db() as conn, conn.cursor() as cur:
        i = current_issuer(cur, leuro_issuer)
        n = cur.execute("SELECT count(*) AS n FROM vouchers v JOIN voucher_batches b ON b.id=v.batch_id "
                        "WHERE b.issuer_id=%s", (i["id"],)).fetchone()["n"]
        if DEMO and n + int(body.get("count") or 0) > 2000:
            fail(429, "demo_full", "demo limit of 2000 vouchers per issuer reached")
        bid = new_id("batch_")
        t, claim_until = batch_template(i, bid, body)
        cur.execute("INSERT INTO voucher_batches (id, issuer_id, title, template, nominal, unit, claim_until) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)", (bid, i["id"], t_title(body), Jsonb(t),
                                                     Decimal(str(t["nominal"])), t["unit"], claim_until))
        for k in range(body["count"]):
            cur.execute("INSERT INTO vouchers (code, batch_id, seq, status) VALUES (%s,%s,%s,'issued')",
                        (crypto.b64u(secrets.token_bytes(12)), bid, k + 1))
    return issuer_batch(bid, leuro_issuer=leuro_issuer)


def t_title(body: dict) -> str:
    return str(body["title"]).strip()[:120]


BY_ACCEPTOR = """
SELECT r.acceptor_id AS acceptor, a.name, count(*) AS redemptions,
  sum((r.result->>'amount')::numeric) AS amount, min(r.created_at) AS first, max(r.created_at) AS last
FROM redemptions r JOIN events ev ON ev.event_id=r.event_id
JOIN vouchers v ON v.entitlement_id = ev.doc->>'entitlement' JOIN acceptors a ON a.id=r.acceptor_id
WHERE v.batch_id=%s GROUP BY r.acceptor_id, a.name ORDER BY amount DESC
"""


def by_acceptor(conn, batch_id: str) -> list[dict]:
    """Redemptions of a batch per acceptor (till): totals only, never per holder or voucher."""
    return [{"acceptor": r["acceptor"], "name": r["name"], "redemptions": r["redemptions"],
             "amount": num(r["amount"]), "first": iso(r["first"]), "last": iso(r["last"])}
            for r in conn.execute(BY_ACCEPTOR, (batch_id,)).fetchall()]


def own_batch(conn, issuer: dict, batch_id: str) -> dict:
    r = conn.execute(BATCH_TOTALS.format(extra="AND b.id=%s"), (issuer["id"], batch_id)).fetchone()
    if not r:
        fail(404, "not_found", "unknown batch")
    return r


def batch_vouchers(conn, batch_id: str) -> list[dict]:
    return conn.execute("SELECT v.code, v.seq, v.status, v.claimed_at, b.claim_until, e.valid_until "
                        "FROM vouchers v JOIN voucher_batches b ON b.id=v.batch_id "
                        "LEFT JOIN entitlements e ON e.id=v.entitlement_id WHERE v.batch_id=%s ORDER BY v.seq",
                        (batch_id,)).fetchall()


@app.get("/v0/issuer/batches/{batch_id}")
def issuer_batch(batch_id: str, qr: int = 0, leuro_issuer: str | None = Cookie(None)):
    """Batch detail. Per voucher: link and whether it was claimed, never its balance or use."""
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
        b = batch_view(own_batch(conn, i, batch_id))
        b["byAcceptor"] = by_acceptor(conn, batch_id)
        vs = batch_vouchers(conn, batch_id)
    out = []
    for v in vs:
        item = {"seq": v["seq"], "code": v["code"], "link": voucher_link(v["code"]), "status": voucher_state(v),
                "claimedOn": v["claimed_at"].date().isoformat() if v["claimed_at"] else None}
        if qr:
            item["qrSvg"] = segno.make(item["link"], error="m").svg_inline(scale=4, border=2, omitsize=True)
        out.append(item)
    return {**b, "vouchers": out}


@app.get("/v0/issuer/batches/{batch_id}/csv")
def issuer_batch_csv(batch_id: str, leuro_issuer: str | None = Cookie(None)):
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
        b = own_batch(conn, i, batch_id)
        vs = batch_vouchers(conn, batch_id)
    lines = ["seq,code,link,amount,unit,status"] + [
        f"{v['seq']},{v['code']},{voucher_link(v['code'])},{num(b['nominal'])},{b['unit']},{voucher_state(v)}"
        for v in vs]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="l-euro-{batch_id}.csv"'})


@app.get("/v0/issuer/batches/{batch_id}/report.csv")
def issuer_batch_report(batch_id: str, leuro_issuer: str | None = Cookie(None)):
    """Accounting report of a batch: totals, and redemptions per acceptor (till)."""
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
        b = batch_view(own_batch(conn, i, batch_id))
        rows = by_acceptor(conn, batch_id)
    c, t = b["counts"], b["totals"]
    lines = ["section,key,value",
             f"batch,id,{b['id']}", f"batch,title,\"{b['title'].replace(chr(34), chr(39))}\"",
             f"batch,unit,{b['unit']}", f"batch,nominal,{b['amount']}"]
    lines += [f"counts,{k},{v}" for k, v in c.items()] + [f"totals,{k},{v}" for k, v in t.items()]
    lines += ["", "acceptor,name,redemptions,amount,first,last"]
    lines += [f"{r['acceptor']},\"{r['name'].replace(chr(34), chr(39))}\",{r['redemptions']},{r['amount']},"
              f"{r['first']},{r['last']}" for r in rows]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="l-euro-{batch_id}-report.csv"'})


@app.post("/v0/issuer/batches/{batch_id}/revoke")
def issuer_revoke(batch_id: str, body: dict, leuro_issuer: str | None = Cookie(None)):
    """Revoke unclaimed vouchers: all of the batch, or the listed codes. Claimed ones stay with their holders."""
    codes = body.get("codes")
    with db() as conn:
        i = current_issuer(conn, leuro_issuer)
        own_batch(conn, i, batch_id)
        if codes is None:
            rows = conn.execute("UPDATE vouchers SET status='revoked', revoked_at=now() "
                                "WHERE batch_id=%s AND status='issued' RETURNING code", (batch_id,)).fetchall()
        else:
            rows = conn.execute("UPDATE vouchers SET status='revoked', revoked_at=now() WHERE batch_id=%s "
                                "AND status='issued' AND code = ANY(%s) RETURNING code",
                                (batch_id, [str(c) for c in codes])).fetchall()
    return {"revoked": [r["code"] for r in rows]}


# --- pages ------------------------------------------------------------------

@app.get("/app/")
def holder_page():
    return FileResponse(HERE / "static" / "holder.html", headers={"Cache-Control": "no-store"})


@app.get("/app/acceptor")
def acceptor_page():
    return FileResponse(HERE / "static" / "acceptor.html", headers={"Cache-Control": "no-store"})


@app.get("/v/{code}")
def voucher_page(code: str):
    """A voucher link opens the holder app in claim mode."""
    return FileResponse(HERE / "static" / "holder.html", headers={"Cache-Control": "no-store"})


@app.get("/issuer/")
def issuer_page():
    return FileResponse(HERE / "static" / "issuer.html", headers={"Cache-Control": "no-store"})
