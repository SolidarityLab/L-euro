# L-euro reference depositary (prototype)

A minimal register that implements the core of the
[L-euro specification v0.1](../../spec/l-euro-spec-v0.1.md) for a test pilot.
It is **not production software** and demo entitlements have no monetary value.

## What it implements

| Spec | Implemented |
|---|---|
| §5 Data model | Entitlements are validated against `schemas/entitlement.schema.json`. |
| §6.1 Event log | Append-only (enforced by a database trigger), one hash chain per holder account (`seq`, `prevHash`), events validated against `schemas/event.schema.json`. `GET /v0/accounts/{ref}/verify` recomputes the chain. |
| §7.2 Passkey | WebAuthn registration with `userVerification: required`. Only the public key, the credential ID and the counter are stored. |
| §7.3 Channel A | The acceptor's request is validated against `schemas/redemption-request.schema.json`. The depositary checks the detached JWS (ES256 over JCS, RFC 7515 App. F + RFC 8785), the time window (≤ 300 s), the nonce and the goods class. The WebAuthn challenge is `SHA-256(JCS(request) ‖ entitlement id ‖ depositary nonce)`. The debit is atomic, and the nonce is the idempotency key. |
| §7.6 Evidence | A `redeem` event records `offerHash`, `acceptorSignature`, credential ID, `authenticatorData`, `clientDataJSON` and the signature, the amount and the balance after. |
| Offer registry (draft v0.4 §6) | `POST /v0/offer-versions` stores the signed hash of an offer version with optional validity and `available` count, never the text. Acceptors flagged registered-offers-only (all registered through `POST /v0/demo/acceptors`) must register each version first. Each redemption decrements `available`, and the depositary answers `sold_out` at zero. |
| Request relay | `POST /v0/requests` checks a signed request and keeps it for its validity, so that a QR code can carry the short link `/app/#q=<nonce>`. |
| Vouchers as links | An issuer creates a batch of vouchers; each voucher is a one-time code with the link `/v/<code>`. Opening the link (for example with the phone camera from a printed QR code) shows the voucher; confirming with a passkey loads it into the holder's account as an entitlement (`issue` and `load` events, actor = issuer). A new holder creates the account and claims the voucher in one passkey step. Claiming is atomic; unclaimed vouchers can be revoked. `acceptanceNetwork.acceptors`, when set, limits where the entitlement is accepted. |
| Kinds and time windows (§3.2, §5) | A batch is a `voucher` (amount in EUR, optionally divisible), a `coupon` (N portions, unit `count`) or a `ticket` (one use, unit `count`, fixed `validFrom`–`validUntil` window). Redemption is refused before `validFrom` and after `validUntil`; a used coupon or ticket ends at balance 0. |
| Accounting | The issuer sees per batch the totals (issued, claimed, spent, outstanding, lapsed) and redemptions per acceptor (`/v0/issuer/batches/{id}/report.csv`). The demo till shows its own redemptions of the day per offer (`/v0/demo/acceptor/report`). Neither names holders. |
| §7 Disclosure | The acceptor's status endpoint returns the confirmation only, not the holder's balance. The issuer sees per voucher only whether it was claimed, and spending only as totals per batch. |

Not yet implemented:
- channels B–D and the acceptor webhook (the demo till polls `GET /v0/redeem/status/{nonce}` instead);
- `request`, `present`, `settle`, `expire`, `revoke` and `remainder` events;
- settlement aggregates (§9), issuer signatures on entitlements, and passkey enrolment for accounts created through the admin API;
- issuer signatures on voucher batches and issuer onboarding outside demo mode; voucher codes are stored in clear so that the issuer can print them again;
- authentication of holder reads (the account reference is an unguessable bearer reference), rate limiting beyond a cap on demo accounts.

## Demo mode

With `DEMO=1` (the default) the node also offers:
- `/app/`: holder web app. It creates a holder account with a passkey and loads a €50 test voucher (goods class COICOP-2018 11.1, 30 days).
- `POST /v0/demo/acceptors`: a supplier system (for example Syndical) registers a supplier's public key here.
- `/issuer/`: issuer dashboard. A test issuer signs up and in with a passkey, creates batches of vouchers (value, count, goods class, validity after claim, claim deadline, optional acceptors), and gets the links, a print file of QR cards (saved as PDF from the print dialog), a CSV of links and an accounting report. It shows statuses (free, claimed, revoked, expired) and batch totals (issued, spent, outstanding), and revokes unclaimed vouchers. Products and menus are not managed here: they stay in supplier systems such as Syndical, which reference offers by hash.
- `/app/acceptor`: demo till of a test kitchen. It signs redemption requests with a key that the node generates for this test acceptor. Its QR code carries a short reference (`/app/#q=<nonce>`) that the holder app resolves through `GET /v0/demo/request/{nonce}`, because the full signed request (`/app/#r=…`, also accepted) is too dense for many phone cameras.

Scan the QR code with the phone camera, confirm with the passkey, and the till shows the payment as confirmed.

## API

The OpenAPI description is served at `/v0/docs`. The admin endpoints (`POST /v0/acceptors`, `POST /v0/accounts`,
`POST /v0/accounts/{ref}/entitlements`) need `Authorization: Bearer $ADMIN_TOKEN` and are disabled when
`ADMIN_TOKEN` is empty.

## Configuration

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string. The schema is created at start-up. |
| `DOMAIN` | WebAuthn relying-party ID: the host name the app is served on. |
| `ORIGIN` | Expected WebAuthn origin, default `https://$DOMAIN`. |
| `ADMIN_TOKEN` | Enables the admin API. |
| `DEMO` | `1` enables self-service enrolment and the demo till. |

## Run and test

```sh
docker build -f reference/depositary/Dockerfile -t leuro-depositary .   # from the repository root
```

The tests run a software passkey through enrolment and redemption against a scratch database:

```sh
cd reference/depositary
pip install -r requirements.txt pytest httpx cbor2
DATABASE_URL=postgresql:///leuro_test LEURO_SCHEMAS=../../schemas pytest -q tests
```

The test node of the pilot is deployed from
[SolidarityLab/infra](https://github.com/SolidarityLab/infra), which pins a commit of this repository.

Licence: EUPL 1.2.
