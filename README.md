# TraceAtlas

**Global company intelligence you can trace back to the source.**

TraceAtlas is a hybrid AI company research agent built on a single guarantee:
every published fact — whether from an official registry, a deterministic web
parser, or an LLM agent — must link back to an immutable, content-addressed
source snapshot and pass offline deterministic auditing.

Accept a company name, website domain, ticker symbol, LEI, CIK, UK company
number, or Norwegian organisation number and get back a structured profile,
verbatim source quotes, change history, and a standalone HTML explorer.

## Key Capabilities

- **Global entity resolution:** accepts company names (`"Stripe"`), domains
  (`stripe.com`), URLs, tickers (`ticker:AAPL`), LEIs (`lei:...`), US CIKs
  (`sec:0000320193`), UK company numbers (`gb:07209813`), Norwegian org numbers
  (`923609016`), and batch CSV/JSONL/text files (gzip auto-detected).
- **Pluggable public registries:**
  - **US SEC EDGAR** (submissions + XBRL `companyfacts` multi-year financials, no key required)
  - **GLEIF Global LEI Registry** (200+ jurisdictions, no key required)
  - **UK Companies House** (profiles + active officers when `COMPANIES_HOUSE_API_KEY` is set)
  - **Norwegian Brønnøysundregistrene** (entities, annual accounts, roles, sub-units, no key required)
  - **Wikidata** (inception dates, identifiers, websites, descriptions, no key required)
- **Hybrid AI evidence agent:** bounded tool-calling research loop
  (`search_web` → `fetch_page` → `read_snapshot_section` → `submit_claims` →
  `finish`) where every LLM-proposed claim is deterministically checked by
  `traceatlas.verifier`: exact quote anchoring to `[start, end]` character
  offsets, entity attribution checks, and value-to-quote grounding for years,
  figures, people, funding rounds, investors, and identifiers.
- **Provider-agnostic LLMs & search:**
  - LLMs: OpenAI, Anthropic, Google Gemini, OpenRouter, Ollama, or any
    OpenAI-compatible endpoint.
  - Search: zero-key DuckDuckGo HTML default, plus optional SearXNG, Brave,
    Tavily, or Exa.
- **PDF & web snapshotting:** archives raw JSON, HTML, and PDF snapshots under
  SHA-256 content hashes (optional `pip install 'traceatlas[pdf]'` enables
  page-indexed PDF text extraction).
- **Offline deterministic auditing:** `python -O -m traceatlas.audit <run-dir>`
  re-verifies every claim with zero network calls and zero LLM calls.
- **Quantitative eval harness:** `python -m traceatlas.evals.runner` scores
  audit pass rate, field coverage, ground-truth accuracy, abstention accuracy,
  quote acceptance rate, latency, and cost across `benchmarks/global_companies.jsonl`.
- **Change tracking, resume & standalone explorer:** SQLite observation history,
  crash-safe checkpoints, supervised worker deadlines, and a dependency-free
  HTML explorer with search and side-by-side comparison.

## Quick Start

Requires Python 3.11+ with SQLite and HTTPS support. Core runtime has zero
mandatory third-party dependencies.

```bash
git clone https://github.com/tanish19078/traceatlas.git
cd traceatlas

# 1. Offline global synthetic demo
python -m examples.demo
python -O -m traceatlas.audit runs/demo --expected-count 4
# Open runs/demo/index.html
```

### Research any company live

```bash
# Deterministic registry + structured data (no LLM key required)
python -m traceatlas --company "ticker:AAPL" --output runs/apple

# Hybrid AI evidence agent (uses whichever API key is set: OpenAI, Anthropic, Gemini, OpenRouter, or Ollama)
python -m traceatlas --company "Stripe" --domain stripe.com --country US --mode hybrid --output runs/stripe
python -O -m traceatlas.audit runs/stripe

# Batch mode from CSV, JSONL, or plain text
python -m traceatlas --input companies.csv --mode hybrid --workers 4 --output runs/batch
```

### Install as CLI commands

```bash
python -m pip install .
# Optional PDF extraction support:
python -m pip install ".[pdf]"

traceatlas --help
traceatlas-audit --help
```

## Configuration

| Environment Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | OpenAI LLM provider (`gpt-4o-mini` default) |
| `ANTHROPIC_API_KEY` | Anthropic LLM provider (`claude-3-5-haiku-latest` default) |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | Google Gemini provider (`gemini-2.5-flash` default) |
| `OPENROUTER_API_KEY` | OpenRouter provider (`google/gemini-2.5-flash` default) |
| `OLLAMA_HOST` | Local Ollama server (`http://localhost:11434`) |
| `TRACEATLAS_LLM_BASE_URL` / `TRACEATLAS_LLM_API_KEY` / `TRACEATLAS_LLM_MODEL` | Any OpenAI-compatible LLM endpoint |
| `TAVILY_API_KEY`, `EXA_API_KEY`, `BRAVE_SEARCH_API_KEY`, `SEARXNG_BASE_URL` | Optional search backends (otherwise defaults to zero-key DuckDuckGo HTML) |
| `COMPANIES_HOUSE_API_KEY` | Enables UK Companies House official registry connector |

Pass `--llm-provider` / `--llm-model` / `--search-provider` to override auto-detection.

## How Verification Works

Every claim in `profiles.jsonl` and `envelopes.jsonl` carries:

1. **Snapshot reference** (`evidence_id` = SHA-256 of archived raw `.json`, `.html`, or `.pdf`).
2. **Exact locator:** RFC 6901 `json_pointer` for structured registry records,
   `json_ld_block` + `json_pointer` for Schema.org records, or `[start, end]`
   `text_span` + verbatim `evidence_quote` for web/PDF claims.
3. **Attribution check:** official registry ID match, verified company domain,
   or normalized legal-name/suffix boundary match.
4. **Value-to-quote grounding:** years, financial amounts (with scale
   normalization such as `$50M` / `50 million`), leadership names & roles,
   funding rounds, investors, and identifiers are deterministically verified
   against the quoted span before publication — and re-checked offline during audit.

Missing facts remain explicitly `not_available` (never coerced to zero or
guessed). Unverifiable companies abstain with zero claims.

## Benchmarks & Evaluation

```bash
python -m traceatlas.evals.runner --benchmark benchmarks/global_companies.jsonl --limit 5 --output runs/eval-baseline
```

The runner emits `eval_report.json` and `eval_summary.md` with:
- Audit pass rate (offline verification)
- Core field coverage (across 10 intelligence fields)
- Ground-truth accuracy (domain, country, identifiers, leadership, industry)
- Abstention accuracy on non-existent synthetic entities
- Quote acceptance rate and top verifier rejection reasons
- Per-company latency, request count, LLM token usage, and estimated cost

### Verified Benchmark Progression

Evaluated live against `benchmarks/global_companies.jsonl` (public US/EU/UK/NO/APAC
companies plus a synthetic non-existent entity for abstention) using
OpenRouter `google/gemini-3.1-flash-lite` + free public registries + Wikimedia
API extracts:

| Run | Scope | Audit Pass Rate | Avg Core Field Coverage | Ground-Truth Accuracy | Abstention | Quote Acceptance | Total Cost |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline (deterministic only, LLM 404) | 5 companies | 100.0% (140/140) | 40.0% | 47.4% (9/19) | 100% (1/1) | — | $0.000 |
| Round 1 (SEC UA + Wikimedia API) | 5 companies | 100.0% (197/197) | 65.0% | 79.0% (15/19) | 100% (1/1) | 22.2% (8/36) | $0.040 |
| Round 2 (typed tool schema + auto site ID) | 5 companies | 100.0% (215/215) | **90.0%** | **100.0% (19/19)** | 100% (1/1) | 54.8% (23/42) | $0.032 |
| Round 3 (founder grounding + 2.5 MB HTML) | 12 companies | 100.0% (360/360) | 78.2% | 85.7% (42/49) | 100% (1/1) | **81.0% (47/58)** | $0.065 |

In the 12-company Round 3 run, **11/11 real companies matched both `domain` and
`industry`**, `stripe`, `equinor`, and `adyen` achieved **10/10 core fields**,
and average runtime was **21.5s / company** (~$0.0054 / company). Several
accounts (`anthropic`, `spotify`, `mistral`, `zerodha`) stopped early due to
transient OpenRouter account-credit `402` limits; the offline auditor verified
**100% of emitted claims** (`360/360`) with zero errors.

Reproduce the full 12-company run:

```bash
python -m traceatlas.evals.runner --benchmark benchmarks/global_companies.jsonl --output runs/eval-final --workers 1 --timeout 15 --budget-seconds 600
python -O -m traceatlas.audit runs/eval-final
```

## Output Files

| File | Purpose |
| --- | --- |
| `index.html` | Standalone HTML explorer with search, comparison, evidence quotes, and gaps |
| `envelopes.jsonl` | Standardized interchange envelopes with availability, confidence, and evidence links |
| `profiles.jsonl` | Native auditable company profiles in input order |
| `snapshots/` | Content-addressed `.json`, `.html`, and `.pdf` source snapshots |
| `history.sqlite3` | Observation history and latest supported snapshots |
| `completion.jsonl` | Crash-safe journal for `--resume` and `--supervised` recovery |
| `run.json` | Input and configuration fingerprints |
| `report.json` | Run summary, request/token counts, cost estimates, and limitations |

## Development

```bash
python -m unittest -v
python -m examples.demo
python -m examples.publish_site
python -O -m traceatlas.audit runs/demo --expected-count 4
python -m compileall -q traceatlas tests examples
```

See [OUTPUT_CONTRACT.md](OUTPUT_CONTRACT.md) for the interchange schema.
