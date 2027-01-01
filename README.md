<p align="center">
  <img src="assets/logo.png" alt="mergen logo" width="88" />
</p>

<h1 align="center">mergen</h1>

<p align="center">
  <strong>English</strong> · <a href="README.tr.md">Türkçe</a>
</p>

<p align="center">
  <a href="https://github.com/yasindev9/mergen/actions/workflows/ci.yml"><img src="https://github.com/yasindev9/mergen/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-blue" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License AGPL-3.0" />
  <img src="https://img.shields.io/badge/MCP-16%20RO%20%2F%20%2B5%20Write-teal" alt="MCP" />
</p>

A local-first, adapter-based, deterministic, LLM-free research engine for investment funds and public capital-market disclosures. It consolidates fund, portfolio, macro, and regulatory records into a single SQLite file (`workspace.db`) and serves evidence-backed analysis through both a CLI and a two-mode MCP server.

## Demo

### MCP Server (AI Agent — recommended)

https://github.com/user-attachments/assets/c517d50a-f0b3-4232-8af7-dfd283d614e4

### CLI (`mergen>` interactive shell: `market`, `compare`, `analyze`)

https://github.com/user-attachments/assets/9101a4ba-e7e5-4d14-9fbc-37ed8073b008

> *All figures shown are fetched from public TEFAS/KAP/SPK/TCMB records; not investment advice. You can also run `mergen demo` right after install for an offline synthetic walkthrough.*

## Why `mergen`?

- **Local-first, single file:** Raw records, processed time series, portfolio transitions, and the event graph live in your local `workspace.db` (SQLite); no personal data is sent to the cloud.
- **Deterministic, LLM-free core:** All calculations (returns, Fisher real return, MAD z-score, IsolationForest/LOF consensus, HHI, cosine basket similarity) are reproducible Python/NumPy/SciPy code. Statistical and ML deviations are never merged into factual `edges`.
- **Point-in-time (`as_of`) integrity:** Every record stores `effective_date`, `published_at`, and `fetched_at` separately so historical queries (`--as-of`) never leak future disclosures or fee changes.
- **Evidence-backed output:** Every regulatory decision, bulletin item, or disclosure traces back to its `source_url`, `published_at`, `fetched_at`, and `raw_excerpt`.
- **AI agent ready (MCP):** Connects to Claude, Cursor, Antigravity, or other MCP clients in read-only mode (`mode=ro`) by default; bounded write access (`--allow-write`) is recommended for everyday research.

## Why Use `mergen` via MCP? (Recommended)

The **recommended way to use `mergen` is through its MCP server** — specifically with **`mergen mcp --allow-write`** for daily research workflows. Your AI agent can fetch and parse missing or stale data after brief confirmation, while destructive `clear` commands remain permanently blocked.

Standalone LLMs and web-search agents frequently hallucinate, cite wrong dates or figures, or make arithmetic errors on financial filings, dense tables, scanned disclosure PDFs, point-in-time (`as_of`) cuts, and multi-step financial math. Academic benchmarks document this consistently:

- **FinanceBench** (*Islam et al.*, [arXiv:2311.11944](https://arxiv.org/abs/2311.11944)): Found that on real-world corporate filings with standard RAG + LLM pipelines, even frontier models answered incorrectly, refused, or hallucinated on up to **81%** of questions.
- **DocFinQA** (*Reddy et al.*, [arXiv:2401.06915](https://arxiv.org/abs/2401.06915)): Showed that moving from short excerpts to full multi-page financial reports causes sharp drops in LLM extraction and numerical reasoning accuracy.

`mergen` MCP flips that division of labor: PDF/OCR parsing, bitemporal (`as_of`) filtering, real-return/withholding-tax/anomaly math, and evidence attribution run deterministically in Python and SQLite. The LLM never guesses numbers — it interprets verifiable records.

## Quick Start

**Prerequisites:** Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/yasindev9/mergen.git
cd mergen
```

One-command install (includes all optional extras: `parse-html`, `parse-pdf`, `parse-xlsx`, `parse-ocr`, `ml`):

- **Windows (PowerShell):**
  ```powershell
  .\install.ps1
  ```
- **macOS / Linux:**
  ```bash
  ./install.sh
  ```

This installs `mergen` globally via `uv tool`.

### EVDS3 API Key (Recommended)

> [!IMPORTANT]
> Getting a free API key from [TCMB EVDS3](https://evds3.tcmb.gov.tr/) takes ~2 minutes and unlocks the full benchmark & macro suite: BIST 100 / BIST All indices, USD/EUR, gram gold, policy/AOFM rates, and `TÜFE 2025=100` CPI for real-return calculations.

Copy `.env.example` to `.env` at the repo root and paste your key:

```dotenv
TCMB_EVDS_API_KEY=your_evds_api_key
```

*(Without a key, TEFAS, KAP, SPK, and PPK adapters still work normally; only EVDS3 series are skipped.)*

### Interface Language

The default interface language is English (`en`). Switch to Turkish with one command (source data is never translated):

```bash
mergen language --set tr
```

### Try It Offline in 10 Seconds

Generate a fictional synthetic workspace with zero network calls and explore both the CLI and MCP workflows:

```bash
mergen demo --out ./demo_ws
mergen analyze DEMO1 --workspace ./demo_ws
mergen compare DEMO1 DEMO2 DEMOPP --workspace ./demo_ws
```

## CLI Usage

Running bare `mergen` opens the interactive `mergen>` shell; run `mergen help` for the categorized command list.

Example end-to-end flow:

```bash
mergen init                         # Creates workspace.db and config.toml
mergen sync 2026/01 --fund RBH      # Fetches fund + market records
mergen parse                        # Parses raw records into the processed graph
mergen market --sync                # 14 EVDS3 series + TCMB PPK calendar
mergen analyze RBH 6m               # 80-col summary, portfolio diff, SPK/KAP events
mergen compare RBH IIH 6m           # 2-fund basket similarity & correlation
mergen compare RBH IIH MMH 6m       # 3+ fund common-window comparison matrix
```

Other core commands:

| Command | Description |
| :--- | :--- |
| `mergen funds` | Lists processed funds and coverage windows |
| `mergen import <adapter_id>` | Imports local files dropped into `<workspace>/imports/<adapter_id>/` |
| `mergen review list\|approve\|reject\|alias\|unmerge` | Manages ambiguous entity matches and manual ticker aliases |
| `mergen clear [--parse \| --fund <CODE>]` | Partially or fully resets the database (CLI-only) |
| `mergen language [--list] [--set tr\|en]` | Switches the interface language |
| `mergen shell` | Opens the interactive `mergen>` shell |
| `cls` | Clears the terminal screen inside the shell (does not touch the database) |

## MCP Server (AI Agent Integration)

`mergen` exposes a two-mode local `stdio` MCP server:

| Mode | Command | Permissions & Scope |
| :--- | :--- | :--- |
| **Read-only (default)** | `mergen mcp` | SQLite `mode=ro`, `PRAGMA query_only = ON`, no network access. **16 research tools** enabled (for users managing syncs manually from the CLI). |
| **Bounded write (recommended)** | `mergen mcp --allow-write` | Adds **5 controlled workflow tools** to the 16 read-only tools; recommended for daily AI-assisted research. |
| **Destructive actions** | *CLI-only* | `mergen clear` is **never** exposed over MCP, even with `--allow-write`. |

**Read-only tools (16):** `get_workspace_status`, `list_funds`, `search_entities`, `get_market_snapshot`, `get_holdings`, `get_series`, `diff_snapshots`, `get_metrics`, `compare_funds`, `compare_many`, `simulate_portfolio`, `get_entity_timeline`, `trace_connections`, `find_co_occurrences`, `get_evidence`, `list_review_items`.

**Added with `--allow-write` (5):**
- `sync_fund` — single fund, max `366` days, rate-limited (includes KAP fees/benchmark and official BIST titles).
- `sync_market` — `tr_evds`, `tr_spk`, `tr_tcmb_ppk`, max `366` days (includes `TÜFE 2025=100` and PPK dates).
- `parse_workspace` — offline raw-to-graph processing.
- `import_file_drop` — restricted to `<workspace>/imports/<adapter_id>/` (path traversal blocked).
- `manage_review` — reversible `scan`, `approve`, `reject`, `unmerge`, and `alias` actions.

### Client Configuration

Register `mergen` with one command (no hardcoded folder paths required):

```bash
mergen mcp --setup antigravity --allow-write       # Antigravity (~/.gemini/config/mcp_config.json)
mergen mcp --setup claude --allow-write            # Claude Desktop
mergen mcp --setup cursor --allow-write            # Cursor (~/.cursor/mcp.json)
mergen mcp --setup windsurf --allow-write          # Windsurf (~/.codeium/windsurf/mcp_config.json)
claude mcp add mergen -- mergen mcp --allow-write  # Claude Code
```

`--setup` preserves all existing MCP servers (creating a `.bak` backup before editing). Omit `--allow-write` to register strictly read-only mode (`mode=ro`).

For any other MCP client, add this block manually:

```json
{
  "mcpServers": {
    "mergen": {
      "command": "mergen",
      "args": ["mcp", "--allow-write"]
    }
  }
}
```

Recommended research and safety rules for AI agents are documented in [AGENTS.md](AGENTS.md).

## Supported Markets & Data Sources

- **Built-in market:** **Turkey (`tr_*`)** — ships with ready-to-use adapters for TEFAS, KAP, SPK, and TCMB (EVDS3 & PPK).
- **Extensible by design:** Data ingestion is decoupled behind a pluggable adapter architecture (`src/mergen/adapters/<market>/`) on top of an ISIN-keyed SQLite core, so additional markets can be added by implementing new adapters.

| Adapter | Source / Content |
| :--- | :--- |
| `tr_tefas` | TEFAS daily unit NAV price, AUM, investor count, and asset allocation |
| `tr_kap` | KAP Portfolio Distribution Reports (digital PDF + local RapidOCR for scans) and management fees / official benchmarks |
| `tr_kap_oda` | KAP Material Disclosures (ÖDA) and official BIST company titles |
| `tr_spk` | SPK weekly bulletins (decisions, fines/measures, and math-verified structured tables) |
| `tr_evds` | TCMB EVDS3 — 14 series (BIST 100/All, USD/EUR, gram gold, weighted avg. funding rate, `TÜFE 2025=100`, etc.) |
| `tr_tcmb_ppk` | TCMB Monetary Policy Committee (PPK) rate decision and summary calendar |
| `file_drop` | Local CSV/JSON/XLSX files placed under `<workspace>/imports/<adapter_id>/` |

## Design Principles & Limits

- **3-date model:** Every observation and event stores `effective_date`, `published_at`, and `fetched_at` separately. Historical queries default to `published_at <= as_of`.
- **Source priority:** Conflicting entity/data records preserve `manual_review > tr_kap_oda > digital/pdfplumber > rapidocr`.
- **Explicit non-goals:** `mergen` does not emit investment advice, buy/sell signals, point price forecasts, risk scores, or causal accusations, and does not fetch unlicensed intraday/EOD per-stock prices.

## Development

```bash
uv sync --locked --extra dev --extra parse-html --extra parse-pdf --extra parse-xlsx --extra parse-ocr --extra ml
uv run ruff check src tests
uv run mypy src
uv run pytest -q
```

## License, Commercial Use & Disclaimer

- **License:** `mergen` is licensed under the [GNU AGPL v3.0](LICENSE). Personal use, inspection, local execution, and open-source development are completely free. If you modify the code and offer it as a network service (SaaS / web application), you must share your changes under AGPL-3.0 as well.
- **Commercial Licensing & Collaboration:** I am open to discussing commercial or custom licensing for enterprise use cases or closed-source integrations where AGPL-3.0 is not a good fit. Feel free to reach out on GitHub ([yasindev9/mergen](https://github.com/yasindev9/mergen)) or via email at [ydurak328@gmail.com](mailto:ydurak328@gmail.com).
- **Related Documentation:**
  - Full license text: [LICENSE](LICENSE) (GNU AGPL v3.0)
  - Contribution guide & CLA terms: [CONTRIBUTING.md](CONTRIBUTING.md)
  - Security model & MCP boundaries: [SECURITY.md](SECURITY.md)
  - AI agent usage rules: [AGENTS.md](AGENTS.md)
- **Disclaimer:** `mergen` only compiles publicly available records and deterministic numerical summaries; it does not constitute investment advice or portfolio advisory under applicable securities laws. Users are responsible for complying with the terms of third-party data sources (TEFAS, KAP, SPK, TCMB).

**Yasin Durak** · [github.com/yasindev9/mergen](https://github.com/yasindev9/mergen) · [ydurak328@gmail.com](mailto:ydurak328@gmail.com)
