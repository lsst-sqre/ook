# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Ook is the librarian indexing the Vera C. Rubin Observatory's technical documentation. It's a FastAPI application that ingests documentation metadata from various sources (GitHub, Kafka events) and indexes content to Algolia for the [Rubin Observatory technical documentation website](https://www.lsst.io).

## Development Commands

### Environment Setup

```bash
uv venv
source .venv/bin/activate
make init
```

### Core Development Tasks

```bash
# Run tests
uv run --only-group=nox nox -s test

# Run linting
uv run --only-group=nox nox -s lint

# Run type checking
uv run --only-group=nox nox -s typing

# Run the application locally
uv run --only-group=nox nox -s run

# Run Ook CLI commands
uv run --only-group=nox nox -s cli -- <command_args>

# Build documentation
uv run --only-group=nox nox -s docs

# Create changelog fragment
uv run --only-group=nox nox -s scriv-create

# Collect changelog for release
uv run --only-group=nox nox -s scriv-collect -- X.Y.Z
```

### Updating dependencies

At the start of a new feature branch, update dependencies:

```bash
make update
```

Run nox lint, type checking, and tests to ensure everything is still working, then commit the changes with a comment "Update dependencies".

`make update` runs `make update-deps` and then `make init`. `make update-deps` upgrades `uv.lock` and the prek hooks to the newest releases that are at least seven days old, and sets `UV_VERSION` in the workflows and the uv image in the `Dockerfile` to the uv release that `uv.lock` then pins (`scripts/update-uv-version.sh`; don't edit them by hand).

- **Hooks:** prek runs the hooks in `.pre-commit-config.yaml` (`uv run --only-group=lint prek run --all-files`, or the `lint` nox session). Each hook repository is pinned to a commit SHA with a `# frozen: <tag>` comment. Update the pins with `make update-deps` (`prek autoupdate --freeze --cooldown-days 7`, with the `--exclude-tag` patterns in `PREK_EXCLUDE_TAGS` that skip pre-release tags); **never run a plain `prek autoupdate`**, which puts tags back and takes pre-releases. The pin covers the hook repository only: a hook still installs its tool from PyPI.
- **Dependabot:** monthly grouped pull requests for the GitHub Actions, the Docker base image, `uv` (the dependencies that `pyproject.toml` names, together with `uv.lock`) and `pre-commit` (the hook pins, where it updates the commit and the `# frozen:` comment together). Each of these updates waits seven days before it takes a release; security updates don't wait. A package that is only in `uv.lock` moves with `make update-deps` or a Dependabot security update. `UV_VERSION` in the workflows and the uv image in the `Dockerfile` move **only** with `make update-deps`; nothing compares them with the `uv` pin in `uv.lock` or the `uv-lock` hook, which Dependabot can raise on its own.
- **Seven-day wait:** `make update-deps` waits seven days for the packages in `uv.lock`, the hooks and uv itself, except for the packages in `UV_COOLDOWN_EXEMPT` in the `Makefile` (the ones Rubin publishes: documenteer, lsst-felis, lsst-resources, lsst-utils, safir, safir-logging; add a name there to exempt another). It moves a locked release that is less than seven days old back to an older one unless the package is exempt; `uv lock --upgrade-package <name>` takes it again. It fails with "No solution found" when `pyproject.toml` requires a release that is less than seven days old; for that, and to keep a newer locked release, follow "When the wait blocks a release you need" in `docs/dev/development.rst` (a temporary exemption with a pin). Don't set `exclude-newer` under `[tool.uv]`: it would also apply to Dependabot's uv runs.

### Database Migrations

```bash
# Create new migration
uv run --only-group=nox nox -s alembic -- revision --autogenerate -m "Description"

# Update schema dump after migration
uv run --only-group=nox nox -s dump-db-schema
```

## Architecture Overview

Ook is built using SQuaRE's [Safir](https://safir.lsst.io) framework for FastAPI applications. The architecture follows a layered approach:

### Core Layers

- **Handlers** (`src/ook/handlers/`): FastAPI route handlers organized by domain (authors, glossary, ingest, links, resources)
- **Services** (`src/ook/services/`): Business logic and orchestration layer
- **Storage** (`src/ook/storage/`): Data access layer with stores for different data types
- **Domain** (`src/ook/domain/`): Domain models and business entities
- **Database Schema** (`src/ook/dbschema/`): SQLAlchemy table definitions

### Key Components

#### Document Ingestion Pipeline

- **Ingest Services** (`src/ook/services/ingest/`): Process different document types (SDM schemas, technical notes)
- **GitHub Metadata Service** (`src/ook/services/githubmetadata/`): Extract metadata from GitHub repositories
- **LTD Integration**: Processes LSST the Docs platform content

#### Search Integration

- **Algolia Services** (`src/ook/services/algolia*.py`): Index documents to Algolia for search
- **Classification Service** (`src/ook/services/classification.py`): Categorize and tag documents

#### Data Domains

- **Authors**: Author information and affiliations from lsst-texmf
- **Glossary**: Technical terminology definitions
- **Links**: Cross-references and related documents
- **Resources**: Bibliographic resources and citations

### External Integrations

- **Kafka**: Receives events from SQuaRE Events system
- **Algolia**: Search index for www.lsst.io
- **GitHub API**: Metadata extraction from repositories
- **PostgreSQL**: Primary data store with full-text search

## Testing

The test suite uses pytest with testcontainers for integration testing. Database and Kafka containers are automatically managed during test runs.

Pytest cannot be run directly because nox is required to set up environment variables and test containers. Use the `nox -s test` command instead.
Prefer to test single files by passing the file path to pytest:

```bash
uv run --only-group=nox nox -s test -- tests/handlers/authors/authors_endpoints_test.py
```

Test structure mirrors the source code organization under `tests/`.

## Configuration

Application configuration is handled through Pydantic settings in `src/ook/config.py`. Use environment variables or the `square.env` file for local development with 1Password integration.

## Code Style

- Code style is determined by ruff linting (see `lint` nox session).
- Type checking is enforced using mypy (see `typing` nox session) using the `from __future__ import annotations` feature for forward references.
- Docstrings use the Numpydoc style, though types are omitted in docstrings as per project convention. Return and yield types are still specified by their type.
- Pytest tests use the functional style with fixtures for setup and teardown rather than class-based tests.

## API Conventions

Two conventions govern the Pydantic models under `src/ook/handlers`. Both are written up in the "HTTP API" style guide in `docs/dev/development.rst` and enforced by the guard test in `tests/api_field_naming_test.py`.

- **Date-valued fields carry a `date_` prefix** — `date_created`, `date_checked`, `date_next_check` — never an `_at` or `_timestamp` suffix.
- **Identifiers are Crockford Base32 IDs** from `ook.domain.base32id` (`Base32Id`), minted in-app with `autoincrement=False` on the column, never the database's autoincrement integer; autoincrement keys stay internal.
