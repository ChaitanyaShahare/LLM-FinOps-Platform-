# Prices and the public catalogue

Usage is rated per token class (uncached input, cache read, 5-minute and 1-hour cache
writes, output) with exact decimals.

1. **Your price book** for a provider and platform, when one is approved, always wins.
   Publish one with `POST /v1/price-books` (finance or admin). Each publication is a new
   version; earlier versions are kept, so re-rating "as of" an earlier date reproduces
   earlier figures. You may hold several books for one provider and platform (say an
   enterprise agreement and a separate commitment): each model is priced from the newest
   current book that lists it.
2. **The public list-price catalogue** (`services/control-plane/src/app/pricing/catalogue.yaml`)
   prices everything else at list price. Every block names its source page and the date
   it was checked; CI validates the file. Prompt-length tiers, fast or priority modes and
   regional uplifts are not modelled: add a price book if they matter to you.

When rates change, re-rate a period: `POST /v1/rating/runs`
`{"period_start": "2026-12-01", "period_end": "2026-12-31"}`. The run records the
restatement amount; usage events themselves never change.

FX rates (`POST /v1/fx-rates`) convert pricing currency to the reporting currency.
