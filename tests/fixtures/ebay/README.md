# eBay fixtures

**Synthetic, not recorded.** Written 2026-11-28, before the production keyset was active, to the
shapes in eBay's published Browse OpenAPI contract (buy_browse_v1_oas3.json v1.20.4): string
`price.value` and `feedbackPercentage`, integer `feedbackScore`, `shippingOptions[].shippingCostType`
FIXED/CALCULATED, `estimatedAvailabilities[].estimatedAvailabilityStatus`. Item ids, titles and
numbers are made up.

Replace them with sanitized real responses after the first live call (strip seller usernames,
which the app never stores anyway), then move the adapter from fixture_tested to supported.
