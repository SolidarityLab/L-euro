-- SPDX-License-Identifier: EUPL-1.2
-- Register of the reference depositary (prototype). Idempotent.

CREATE TABLE IF NOT EXISTS acceptors (
  id          text PRIMARY KEY,
  name        text NOT NULL,
  jwk         jsonb NOT NULL,
  kid         text NOT NULL UNIQUE,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- Demo only: private key of the built-in demo acceptor. A real acceptor keeps
-- its private key in its own system; the depositary never sees it.
CREATE TABLE IF NOT EXISTS demo_keys (
  acceptor_id text PRIMARY KEY REFERENCES acceptors(id),
  private_pem text NOT NULL
);

-- Holder account (партида): pseudonymous, no personal data.
CREATE TABLE IF NOT EXISTS accounts (
  ref         text PRIMARY KEY,
  last_seq    integer NOT NULL DEFAULT -1,
  last_hash   text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- Passkeys: only public key, credential id and counter (spec 7.2).
CREATE TABLE IF NOT EXISTS credentials (
  id          text PRIMARY KEY,
  account_ref text NOT NULL REFERENCES accounts(ref),
  public_key  bytea NOT NULL,
  sign_count  bigint NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS entitlements (
  id          text PRIMARY KEY,
  account_ref text NOT NULL REFERENCES accounts(ref),
  doc         jsonb NOT NULL,
  form        text NOT NULL,
  unit        text NOT NULL,
  balance     numeric(14,2) NOT NULL CHECK (balance >= 0),
  divisible   boolean NOT NULL,
  goods_scheme text NOT NULL,
  goods_code  text NOT NULL,
  valid_until timestamptz,
  status      text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS entitlements_account ON entitlements(account_ref);
-- Start of validity when it is a fixed time (tickets, time windows); NULL = from loading.
ALTER TABLE entitlements ADD COLUMN IF NOT EXISTS valid_from timestamptz;

-- Append-only event log; per account a hash chain (spec 6.1).
CREATE TABLE IF NOT EXISTS events (
  event_id    text PRIMARY KEY,
  account_ref text NOT NULL REFERENCES accounts(ref),
  seq         integer NOT NULL,
  doc         jsonb NOT NULL,
  hash        text NOT NULL,
  UNIQUE (account_ref, seq)
);

-- Idempotency of redeem: one row per redemption-request nonce.
CREATE TABLE IF NOT EXISTS redemptions (
  nonce       text PRIMARY KEY,
  event_id    text NOT NULL REFERENCES events(event_id),
  acceptor_id text NOT NULL,
  result      jsonb NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- Signed redemption requests relayed for a short QR reference (/app/#q=<nonce>).
DROP TABLE IF EXISTS demo_requests;
CREATE TABLE IF NOT EXISTS relayed_requests (
  nonce       text PRIMARY KEY,
  acceptor_id text NOT NULL REFERENCES acceptors(id),
  request     jsonb NOT NULL,
  expires_at  timestamptz NOT NULL
);

-- Registry of offer-version hashes (supplier interface draft v0.4, section 6).
-- Only the hash, the reference and the promised availability: never the offer text.
ALTER TABLE acceptors ADD COLUMN IF NOT EXISTS registered_offers_only boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS offer_versions (
  acceptor_id text NOT NULL REFERENCES acceptors(id),
  offer_hash  text NOT NULL,
  offer       text NOT NULL,
  version     text NOT NULL,
  valid_from  timestamptz,
  valid_until timestamptz,
  available   integer CHECK (available >= 0),
  record      jsonb NOT NULL,
  signature   text NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (acceptor_id, offer_hash)
);

-- Issuers and vouchers as links (/v/<code>). A voucher is a one-time claim code
-- that loads an entitlement into the account of whoever claims it with a passkey.
CREATE TABLE IF NOT EXISTS issuers (
  id          text PRIMARY KEY,
  name        text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS issuer_credentials (
  id          text PRIMARY KEY,
  issuer_id   text NOT NULL REFERENCES issuers(id),
  public_key  bytea NOT NULL,
  sign_count  bigint NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now()
);
-- Login sessions of issuers: only the SHA-256 of the cookie token is stored.
CREATE TABLE IF NOT EXISTS issuer_sessions (
  token_hash  text PRIMARY KEY,
  issuer_id   text NOT NULL REFERENCES issuers(id),
  expires_at  timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS voucher_batches (
  id          text PRIMARY KEY,
  issuer_id   text NOT NULL REFERENCES issuers(id),
  title       text NOT NULL,
  template    jsonb NOT NULL,
  nominal     numeric(14,2) NOT NULL,
  unit        text NOT NULL,
  claim_until timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS vouchers (
  code        text PRIMARY KEY,
  batch_id    text NOT NULL REFERENCES voucher_batches(id),
  seq         integer NOT NULL,
  status      text NOT NULL CHECK (status IN ('issued','claimed','revoked')),
  entitlement_id text REFERENCES entitlements(id),
  claimed_at  timestamptz,
  revoked_at  timestamptz,
  UNIQUE (batch_id, seq)
);
CREATE INDEX IF NOT EXISTS vouchers_batch ON vouchers(batch_id);

-- Short-lived WebAuthn ceremonies.
CREATE TABLE IF NOT EXISTS sessions (
  id          text PRIMARY KEY,
  kind        text NOT NULL,
  account_ref text,
  challenge   bytea NOT NULL,
  data        jsonb NOT NULL DEFAULT '{}'::jsonb,
  expires_at  timestamptz NOT NULL
);

CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'event log is append-only'; END $$;
DROP TRIGGER IF EXISTS events_append_only ON events;
CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE ON events
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
