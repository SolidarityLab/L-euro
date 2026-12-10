# Changelog

## Unreleased

- `reference/depositary/`: first reference implementation (prototype) of the
  depositary for the test pilot. It covers holder accounts with passkeys, the
  hash-chained event log and channel A redemption with the evidence of §7.6,
  plus a demo till and holder web app. The specification and schemas are
  unchanged.
- Vouchers as links: issuers create batches of vouchers in an issuer dashboard
  (`/issuer/`); each voucher is a one-time link (`/v/<code>`) that loads the
  voucher into the holder's account with a passkey. The depositary gains an
  offer-version registry with availability, for supplier systems that keep
  their own catalogues, and a request relay for short QR links. Batches can
  be vouchers (EUR), coupons (portions) or tickets (one use in a time
  window); issuers get a print file, a links CSV and an accounting report
  with redemptions per acceptor; the demo till shows its daily report.

- Long-term direction added to the README (EN, BG) and to the position paper
  (new section 4.11): L-euro is to evolve into an open-source European
  integration of the whole transactional layer (entitlements, credential
  wallets, later payment systems) that automates regulatory compliance for
  businesses and people. Framed as a roadmap, not a current capability; the
  existing positions are unchanged. The specification and schemas are
  unchanged.

## v0.1.1-draft — 2026-11-27

Position paper v0.2 (Bulgarian). The specification and schemas are unchanged.

- New section 5: how L-euro builds on existing standards. L-euro is framed as an
  interoperability profile with a small normative core (L-euro Core) and
  per-standard profiles, each implemented as an open-source module.
- Map of 26 elements against existing standards (annex A): 22 covered, four
  gaps (entitlement model, register semantics, channel A binding, settlement
  aggregate for e-invoicing).
- Section 4.10 extended: only the core is proposed for standardisation;
  sequence pilot → Rolling Plan via BDS → BDS SD or CWA; the specification
  stays under CC BY 4.0 / EUPL-1.2.
- Related initiatives (Rolling Plan, IETF SCITT, W3C SPC), open questions
  (PSR/PSD3) and next steps updated. Sections 5–9 are renumbered 6–10.

## v0.1.0-draft — 2026-11-26

First public draft for comment. Added:

- Specification v0.1: protocol layers P0–P5; four forms; six roles, with the
  depositary as a register (dispatcher) separate from the cover custodian;
  minimum attribute set (22 attributes in 7 groups); lifecycle and append-only,
  hash-chained event record; presentation channels (acceptor-presented QR or
  NFC request with holder passkey as primary, NFC card emulation, offline signed
  code, EUDI Wallet planned); principles for offers, settlement and invoicing;
  first security and privacy considerations.
- Three draft JSON Schemas (entitlement, redemption request, event) with
  examples.
- Position paper in Bulgarian; research note on emergency access.
- Governance and contribution rules (proposed), licences (CC BY 4.0 for text,
  EUPL-1.2 for schemas and code), REUSE metadata, citation metadata.
- `parents/`: the earlier DTEP-S and DTEP-F drafts, unchanged, for reference.
