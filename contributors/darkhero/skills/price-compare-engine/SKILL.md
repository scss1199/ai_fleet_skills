---
name: price-compare-engine
description: >-
  How to build a zero-model-cost shopping/price comparison engine: effective (paid) price from stacked promos,
  trust-weighted ranking, snapshot-first retrieval with a hybrid keyword + character-bigram matcher that refuses
  mismatched numbers, config-driven platform routing, and landed-cost estimation for cross-border buys. Use when a
  seat compares prices across stores, ranks offers, or must match a free-text query to a stored product snapshot.
  Reverse-learned from the retired ai_search seat.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
---

# price-compare-engine

All pieces are pure functions + JSON config: no model call, no network at query time. Verify them with skill
`ts-engine-node-harness`.

## 1. Effective price (BigGo / Feebee style)
Listing = `{list_price, shipping?, promos[], trust, in_stock}`; promo types `instant | coupon | bundle_gift | cashback | shipping`.
- `applicable = promo.applicable ?? (min_spend == null || price >= min_spend)`.
- `effective = max(0, price - instant - coupon)`; `adjusted = max(0, effective - gift_value)`;
  cashback is reported separately ("after cashback about X, not an instant discount").
- **Clamp every promo amount** with `amount(x) = x > 0 ? x : 0`: a negative, missing or NaN discount/gift must never
  raise the price (regression class found by testing). A coupon below its threshold adds a note, not a discount.
- Keep the notes array: each applied or skipped promo explains itself to the user.

## 2. Ranking
Order: in-stock first, then `adjusted_effective - trust_weight/1000` (the bonus is below 0.1 TWD so it only breaks
ties). Trust tiers (`official 100 > authorized 80 > mall 70 > parallel 50 > unknown 20`) live in config. Output
`best_by_price`, `best_by_value` (adjusted), `best_official`, plus operator-curated `featured_picks`.

## 3. Snapshot-first, connector-later
Store one JSON snapshot per product (`query, query_aliases, compared_at, listings[]`), mark connectors as
`status: stub|live` in a `connectors_status.json` with `verified_at`. Serve snapshots with the `compared_at` date
and a disclaimer until a live connector is verified; never present a snapshot as live price.

## 4. Hybrid retrieval of the right snapshot (no vector DB)
- keyword arm: bidirectional substring over aliases (instant exact hit).
- vector arm: cosine of character-bigram counts after `NFKC + lowercase + strip non letters/digits`.
- hybrid score = `0.5 * term_coverage + 0.5 * cosine`, threshold about 0.6; terms = latin words, numbers, CJK
  bigrams (single Han char kept).
- **Number guard**: if the query names a number (size, model, pack count) that the document lacks, score = 0.
  This is what stops "3.5L" matching a "2.4L" product.

## 5. Platform routing and landed cost
- Routing is data, not LLM guesses: `platform_routing.json` rules `{if:{category|urgency}, prefer|consider, weight}`;
  `consider` rules contribute `floor(weight/2)`.
- Landed cost = `round(price_foreign * fx)` + forwarder fee (first weight step, then `ceil(extra_kg / 0.5)` steps) +
  business tax `round(base * rate)` only when over the duty-free allowance (a cliff: test both sides of it).
  Rates in `shipping_tax_rules.json`; unknown rates stay `null` and the UI says "deferred", not 0.
- Bind arithmetic to a Lean model (`lean-math-prover`) only after the numeric tests pass; hash-bind the receipt to
  the source files so an edit forces a re-run.

## 6. Auth shape reused from the seat
Next.js Google SSO with email allowlist (`SSO_ALLOWED_EMAILS`), HMAC-signed 7-day cookie, unknown emails get a
404-style existence gate, plus a `SITE_PASSCODE` escape hatch while the OAuth redirect URI is not registered yet
(see `ztm-oauth-redirect-fleet`).
