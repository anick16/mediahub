# Contributing to MediaHub

Thank you for your interest in contributing to MediaHub!

## Design Principles

- Keep runtime dependencies minimal and avoid adding a Node/JS build pipeline (`src/mediahub/web/` uses plain HTML, CSS, and vanilla JS).
- Keep all external providers behind explicit adapters (`MetadataProvider`, `IndexerProvider`, `JellyfinClient`, `QBittorrentClient`) with offline/mock tests.
- Never weaken filesystem path containment (`validate_source_path`, `validate_destination_path`) or log/expose secrets in API responses.

## Local Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run MediaHub locally with zero external dependencies using mock providers:

```bash
METADATA_PROVIDER=mock INDEXER_PROVIDER=mock \
DATABASE_URL=sqlite:///./local.db \
DOWNLOADS_ROOT=./data/downloads MOVIES_ROOT=./data/movies TV_ROOT=./data/tv \
uvicorn mediahub.main:app --reload --port 8080
```

## Verification Before Opening a PR

Run the full test suite and verify frontend JS syntax before pushing:

```bash
ruff check src tests
pytest -v
node --check src/mediahub/web/app.js
```

To also run the suite against PostgreSQL (this **drops and recreates** the database's `public` schema
for every test, so use a throwaway database):

```bash
pip install -e ".[dev,postgres]"
MEDIAHUB_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/mediahub_test pytest -v
```

## AI-assisted contributions

AI tools are welcome. Please read, run and understand every change you submit, note in the pull
request that a tool helped, and keep its `Co-Authored-By` trailer on the commit. Add or update tests for
behaviour changes, and update `CHANGELOG.md` for anything users will notice.

## Reporting security problems

Please use private reporting, not a public issue. See [SECURITY.md](SECURITY.md).

Note: Do not commit `.env`, `config/`, `data/`, or any `*.db*` files.
