# L-euro reference supplier app (prototype)

A light dashboard for suppliers that have no system of their own. They use it to
create products (offers) and to issue the signed QR codes that holders scan to pay
with an L-euro entitlement. This is the "reference interface for suppliers" from
supplier interface draft v0.4, section 8. It is **not production software**, and
demo entitlements have no monetary value.

It is a separate service from the [depositary](../depositary/). The catalogue, the
offers and the supplier's signing key live here, in the supplier's own system. The
depositary only learns what it must check (draft v0.4, section 3):

| Goes to the depositary | Stays in the supplier app |
|---|---|
| the supplier's public key (registered at sign-up) | the private signing key |
| the hash of each offer version, signed (`POST /v0/offer-versions`) | the offer text, price, portion, allergens, recipe hash |
| signed redemption requests (`POST /v0/requests`) | the catalogue and the till log |

## What a supplier can do

- **Sign up and sign in with a passkey.** There are no passwords, and staff credentials are separate from holder accounts.
- **Create and edit products.** Each product has a title, price in EUR, portion, the 14 allergens of Regulation (EU) 1169/2011, energy, an optional `recipeHash` from a recipe book, and a COICOP goods class.
  - Every change creates a new **OfferVersion**. The `canonicalText` is the text the holder sees, and the `offerHash` is SHA-256 over its JCS form. Each version is signed with the supplier's key.
  - Old versions are kept, because `redeem` events refer to them.
  - An edit that changes nothing is refused.
- **Issue a QR code for a product.** The app signs a redemption request for the current version (spec §7.3) and relays it to the depositary. The QR code shows the short link. The dashboard then shows the payment status live, plus the recent codes.
- **Hide or show a product.** Hidden products cannot be put on a QR code.
- **Publish a public catalogue.** It is available as JSON at `/supplier/api/catalogue/{supplier}`.

On the depositary side, suppliers registered through this app are *registered-offers-only*.
A request whose offer version was never registered is refused, and when a version carries
an `available` count, each redemption decrements it.

Not yet included: listings (menus for a period), locations, a management UI for availability,
several staff members per supplier, and the basket extension (draft §4.1).

## Configuration

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | PostgreSQL database of the supplier app. It is created at start-up if missing. |
| `DEPOSITARY_URL` | Base URL of the depositary API, for example `http://api:8000`. |
| `DOMAIN`, `ORIGIN` | WebAuthn relying party and origin. They are the same host as the depositary, so the QR link and the dashboard share one domain. |

The depositary must run with `DEMO=1`, because suppliers register their keys
through `POST /v0/demo/acceptors`.

## Test

```sh
cd reference/supplier
DEPOSITARY_DATABASE_URL=postgresql:///leuro_dep_test DATABASE_URL=postgresql:///supplier_test \
  pytest -q tests      # runs the depositary and this app in-process
```

Licence: EUPL 1.2.
