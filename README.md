# StateGov Platform API & Legislative Scrapers

**Self-hosted workspace backend, state legislative scrapers (Arkansas & Mississippi), bill version diffing, and local-government Docket collectors.**

Part of the [StateGov](https://stategov.io) open-source ecosystem, licensed under **GNU AGPLv3** ([LICENSE](LICENSE)) by Natural State Intelligence.

---

## Components Included

- **Workspace & Legislative API (`legtrack_platform.main`):** FastAPI + SQLAlchemy Async + PostgreSQL/pgvector serving bills, roll-call votes, actions, committees, calendars, global semantic search, watch lists, follows, and alert digests.
- **State Legislative Scrapers (`legtrack_platform.workers`):**
  - Arkansas Legislature (`arkleg_ingester`, `arkleg_vote_ingester`, `arkleg_versions_ingester`, `arkleg_bill_pdf`)
  - Mississippi Legislature (`ms_legiscan_ingester`)
  - Bill version text extraction & diffing (`version_text_ingester`, `version_followups`)
- **Local Government Docket Collectors (`legtrack_platform.docket`):** Polite, rate-limited collectors for civic platforms (BoardBook, CivicPlus, Diligent, Apptegy/Thrillshare, municipal councils) with SSRF protection.

---

## 30-Second Self-Host Quickstart

```bash
cp .env.example .env
docker compose up --build
```

API runs at `http://localhost:8000` (health check: `GET /api/health`).

To connect the `stategov` web app to this backend, set `SG_PLATFORM_API=http://localhost:8000/api` in the web app's `.env`.

To enable the Arkansas legislative scraper worker:
```bash
docker compose --profile scrapers up --build
```

---

## Local Verification

```bash
uv sync --dev
uv run ruff check src tests
uv run pytest
```

---

## License, Trademark & Security

- **License:** GNU AGPLv3 ([LICENSE](LICENSE)). All Python dependencies are MIT, BSD, Apache-2.0, or LGPLv3.
- **Trademark:** See [TRADEMARK.md](TRADEMARK.md).
- **Contributing:** DCO sign-off (`git commit -s`) under [CLA.md](CLA.md) and [CONTRIBUTING.md](CONTRIBUTING.md).
- **Security:** See [SECURITY.md](SECURITY.md) or email `security@naturalstateintel.com`.
