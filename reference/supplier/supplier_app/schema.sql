-- SPDX-License-Identifier: EUPL-1.2
-- Reference supplier app: the supplier's own system. Catalogue, offers and keys
-- live here, not at the depositary (supplier interface draft v0.4, section 3).

CREATE TABLE IF NOT EXISTS suppliers (
  id          text PRIMARY KEY,           -- acceptor id registered at the depositary
  name        text NOT NULL,
  legal_id    text,
  private_pem text NOT NULL,              -- the supplier's signing key; never leaves this system
  kid         text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS staff_credentials (
  id          text PRIMARY KEY,
  supplier_id text NOT NULL REFERENCES suppliers(id),
  public_key  bytea NOT NULL,
  sign_count  bigint NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS auth_sessions (
  token       text PRIMARY KEY,
  supplier_id text NOT NULL REFERENCES suppliers(id),
  expires_at  timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS ceremonies (
  id          text PRIMARY KEY,
  kind        text NOT NULL,
  challenge   bytea NOT NULL,
  data        jsonb NOT NULL DEFAULT '{}'::jsonb,
  expires_at  timestamptz NOT NULL
);

-- Offer: identity of an offer. OfferVersion: immutable signed text with offerHash.
CREATE TABLE IF NOT EXISTS offers (
  id          text PRIMARY KEY,
  supplier_id text NOT NULL REFERENCES suppliers(id),
  active      boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS offer_versions (
  offer_id    text NOT NULL REFERENCES offers(id),
  version     integer NOT NULL,
  record      jsonb NOT NULL,
  offer_hash  text NOT NULL,
  signature   text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (offer_id, version)
);

-- Till log: redemption requests this supplier has signed.
CREATE TABLE IF NOT EXISTS till_requests (
  nonce       text PRIMARY KEY,
  supplier_id text NOT NULL REFERENCES suppliers(id),
  offer_id    text NOT NULL,
  version     integer NOT NULL,
  request     jsonb NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
