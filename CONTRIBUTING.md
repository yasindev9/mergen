# Contributing to `mergen`

Thanks for your interest in improving `mergen`. Bug reports, new adapters, documentation fixes, and focused pull requests are welcome.

## Ways to Contribute

- **Bug reports:** Open an issue with steps to reproduce, your OS and Python version, and relevant redacted output. Never paste `.env` files, API keys, or personal database contents.
- **Feature & adapter proposals:** Open an issue first to discuss scope before investing time in large changes or new external data adapters.
- **Pull requests:** Keep changes focused, small, and easy to review.

## Development Setup

Prerequisites: Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/yasindev9/mergen.git
cd mergen
uv sync --locked --extra dev --extra parse-html --extra parse-pdf --extra parse-xlsx --extra parse-ocr --extra ml
```

To test CLI and MCP workflows offline without live API keys, generate a synthetic workspace:

```bash
uv run mergen demo --out ./demo_ws
uv run mergen analyze DEMO1 --workspace ./demo_ws
```

## Checks Before Opening a PR

All pull requests must pass the same checks run by CI:

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest -q
```

Additional guidelines:

- **Offline tests only:** Never make live HTTP requests to TEFAS, KAP, SPK, or TCMB inside `pytest`. Mock external responses and use synthetic fixtures.
- **i18n parity:** Any new UI string must be added to both `src/mergen/i18n/locales/en.json` and `src/mergen/i18n/locales/tr.json` with identical keys.
- **Lockfile hygiene:** If you add or change dependencies, update `uv.lock` and verify `uv lock --check` passes.

## Core Design Invariants

Please preserve these invariants in all changes:

1. **Deterministic, LLM-free core:** Analytics remain reproducible Python/NumPy/SciPy code. Statistical and ML anomaly outputs are never written into factual `edges`.
2. **Bitemporal 3-date model:** Keep `effective_date`, `published_at`, and `fetched_at` separate, and keep historical queries defaulting to `published_at <= as_of`.
3. **Source priority:** Preserve `manual_review > tr_kap_oda > digital/pdfplumber > rapidocr`.
4. **MCP safety boundaries:** `mergen mcp` stays read-only (`mode=ro`, `PRAGMA query_only = ON`) by default, and destructive `clear` operations are never exposed over MCP.
5. **Neutral research scope:** Do not add investment advice, buy/sell signals, point price forecasts, risk scores, or causal accusations.

## Licensing & Contributor License Agreement (CLA)

`mergen` is distributed under the [GNU Affero General Public License v3.0](LICENSE).

To keep the project legally sustainable (including optional commercial licensing or relicensing in the future), all contributions are accepted under the following inbound license terms:

- By submitting a pull request, patch, or other contribution to this repository, you confirm that the contribution is your original work (or that you have the legal right to submit it).
- You retain copyright ownership of your contribution.
- You grant the project maintainer (**Yasin Durak**) a perpetual, worldwide, non-exclusive, royalty-free, irrevocable copyright and patent license to use, reproduce, modify, distribute, and **relicense** your contribution under GNU AGPL v3.0 or any other open-source or commercial license (including dual-licensing).

If you have questions about contributing, licensing, or commercial use, reach out via GitHub ([yasindev9/mergen](https://github.com/yasindev9/mergen)) or email [ydurak328@gmail.com](mailto:ydurak328@gmail.com).
