# Shopify fixtures

Real `/search/suggest.json` responses, fetched 2026-11-28 with the app's user agent:

- `alta_suggest_rtx_a5000.json`: altatechnologies.com, `q=RTX A5000`. The first product is a
  generic "Video cards and accelerators" listing whose variants are the GPUs (one is an RTX A5000
  at $2,199.00); the others are quote-only ($0.00) RTX A2000s.
- `savemyserver_suggest_tesla.json`: savemyserver.com, `q=Tesla`. One server, no `variants`
  detail (the product-level price is used).

Trimmed: image fields dropped and `body` (description HTML) emptied. No personal data.
