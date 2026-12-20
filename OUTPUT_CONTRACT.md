# Output Contract

TraceAtlas emits one JSON object per researched entity in `envelopes.jsonl` (and
its native auditable representation in `profiles.jsonl`).

```json
{
  "entity_id": "domain:stripe.com",
  "organisation_number": "domain:stripe.com",
  "run": {
    "run_id": "traceatlas-a1b2c3d4",
    "started_at": "2026-12-20T06:00:00+00:00",
    "completed_at": "2026-12-20T06:00:08+00:00",
    "terminal_status": "completed"
  },
  "claims": [
    {
      "field": "official_website",
      "value": "https://stripe.com/",
      "availability": "available",
      "confidence": 0.85,
      "evidence_ids": ["ev-1"],
      "evidence_quote": "Stripe — Financial infrastructure to grow your revenue",
      "text_span": [0, 54]
    }
  ],
  "evidence": [
    {
      "id": "ev-1",
      "source_url": "https://stripe.com/",
      "source_class": "company_owned",
      "retrieved_at": "2026-12-20T06:00:04+00:00",
      "content_sha256": "...",
      "snapshot_path": "snapshots/....html",
      "claim_span": "Stripe — Financial infrastructure to grow your revenue"
    }
  ],
  "changes": [],
  "errors": [],
  "operations": {
    "requests": 4,
    "runtime_ms": 8120,
    "llm_tokens": 1850,
    "third_party_cost_usd": 0.0012
  }
}
```

## Availability States

Allowed availability states are `available`, `not_available`, `blocked`,
`not_applicable`, `ambiguous`, and `failed`. A checked source with zero jobs,
filings, or locations is distinguished from a source that was not checked.

## Verification Locators

- Structured registry JSON records (`official_registry`, `gleif_registry`,
  `sec_edgar`, `sec_edgar_facts`, `uk_companies_house`, `wikidata_entity`) carry
  an exact RFC 6901 `json_pointer`.
- Deterministic HTML extractions carry a `text_span` or `json_ld_block` +
  `json_pointer`.
- LLM-assisted extractions (`llm_verified_span_v1`) carry exact character
  offsets (`text_span`) and a verbatim `evidence_quote` anchored in the archived
  HTML or PDF snapshot (with `page_number` for PDFs).

Every published claim can be re-verified offline with zero network or LLM calls
via `python -O -m traceatlas.audit <run-dir>`.
