<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/banner-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/banner-light.webp">
    <img alt="StateGov Platform: Workspace API, state scrapers and local dockets" src="docs/images/banner-light.webp" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/naturalstateintel/stategov-platform/actions/workflows/oss-ci.yml"><img alt="CI" src="https://github.com/naturalstateintel/stategov-platform/actions/workflows/oss-ci.yml/badge.svg"></a>
  <a href="https://github.com/naturalstateintel/stategov-platform/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/naturalstateintel/stategov-platform?style=flat-square&color=D9A23C"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-18181B?style=flat-square"></a>
  <img alt="FastAPI + pgvector" src="https://img.shields.io/badge/stack-FastAPI%20%2B%20pgvector-D9A23C?style=flat-square">
  <img alt="Pytest Suite" src="https://img.shields.io/badge/pytest-2%2C978%20passing-18181B?style=flat-square">
</p>

<p align="center">
  <a href="#quickstart"><b>Quickstart</b></a> ·
  <a href="#components"><b>Components</b></a> ·
  <a href="#architecture"><b>Architecture</b></a> ·
  <a href="#local-verification"><b>Verification</b></a> ·
  <a href="#ecosystem"><b>Ecosystem</b></a> ·
  <a href="https://stategov.io"><b>StateGov Cloud</b></a>
</p>

---

**StateGov Platform** is the self-hosted FastAPI + PostgreSQL/pgvector workspace backend, state legislative scraper suite (Arkansas and Mississippi), bill version differ, and local-government Docket collector powering the StateGov stack.

Licensed under **GNU AGPLv3** ([LICENSE](LICENSE)) by [Natural State Intelligence](https://github.com/naturalstateintel).

---

## Architecture

```mermaid
flowchart LR
  subgraph ingest["Scrapers &amp; Collectors"]
    AR["Arkansas Ingesters<br/>Bills · Votes · PDFs"]
    MS["Mississippi Ingester<br/>LegiScan Feed"]
    DK["Docket Collectors<br/>BoardBook · CivicPlus · Diligent"]
  end

  subgraph core["stategov-platform (FastAPI + PostgreSQL/pgvector)"]
    DB["PostgreSQL 16<br/>+ pgvector HNSW"]
    API["Async REST API<br/>Bills · Votes · Search · Alerts"]
  end

  subgraph downstream["Consumers"]
    WEB["stategov Web App"]
    MCP["stategov-mcp Server"]
  end

  AR --> DB
  MS --> DB
  DK --> DB
  DB <--> API
  API --> WEB
  API --> MCP
```

---

## Components

| Component | Module | Details |
|---|---|---|
| **Workspace & Legislative API** | `legtrack_platform.main` | FastAPI + SQLAlchemy Async + PostgreSQL/pgvector serving bills, roll-call votes, actions, committees, calendars, global semantic search, watch lists, follows, and alert digests |
| **Arkansas Scrapers** | `legtrack_platform.workers` | `arkleg_ingester`, `arkleg_vote_ingester`, `arkleg_versions_ingester`, and `arkleg_bill_pdf` |
| **Mississippi Scraper** | `legtrack_platform.workers` | `ms_legiscan_ingester` for Mississippi legislative sessions |
| **Bill Version Diffing** | `legtrack_platform.workers` | `version_text_ingester` and `version_followups` for structured bill text extraction and line-level diffs |
| **Local Docket Collectors** | `legtrack_platform.docket` | Polite, rate-limited collectors for civic platforms (BoardBook, CivicPlus, Diligent, Apptegy/Thrillshare, municipal councils) with SSRF protection |

---

## Quickstart

```bash
git clone https://github.com/naturalstateintel/stategov-platform.git
cd stategov-platform
cp .env.example .env
docker compose up --build
```

API runs at **http://localhost:8000** (health check: `GET /api/health`).

To connect the `stategov` web app to this backend, set `SG_PLATFORM_API=http://localhost:8000/api` in the web app's `.env`.

To enable the Arkansas legislative scraper worker:

```bash
docker compose --profile scrapers up --build
```

---

## Local Verification

```bash
uv sync --dev
uv run ruff check --select E9,F63,F7,F82 src tests
uv run pytest -m "not integration"
```

---

## Ecosystem

| Repository | Role |
|---|---|
| [**`stategov`**](https://github.com/naturalstateintel/stategov) | Zero-build legislative web app + Bring Your State adapters |
| [**`stategov-mcp`**](https://github.com/naturalstateintel/stategov-mcp) | 52-tool Streamable HTTP MCP server for AI assistants |
| [**`stategov-asr`**](https://github.com/naturalstateintel/stategov-asr) | Local hearing transcription, diarization, and media API |
| **`stategov-platform`** *(this repo)* | FastAPI + PostgreSQL/pgvector workspace backend, scrapers, and Docket collectors |

---

## License, Trademark & Security

- **License:** GNU AGPLv3 ([LICENSE](LICENSE)). All Python dependencies are MIT, BSD, Apache-2.0, or LGPLv3.
- **Trademark:** See [TRADEMARK.md](TRADEMARK.md).
- **Contributing:** DCO sign-off (`git commit -s`) under [CLA.md](CLA.md) and [CONTRIBUTING.md](CONTRIBUTING.md).
- **Security:** See [SECURITY.md](SECURITY.md) or email `security@naturalstateintel.com`.

<p align="center"><sub>Made in Arkansas by <a href="https://stategov.io">Natural State Intelligence</a>.</sub></p>
