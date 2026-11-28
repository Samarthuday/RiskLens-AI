---
title: RiskLens AI
sdk: docker
app_port: 7860
---

<div align="center">

# RiskLens AI

### Evidence-led transaction investigations for human review

RiskLens is a research demo for exploring unusual transaction activity. It brings point-in-time history, traceable evidence, optional model scoring, and analyst decisions into one workspace.

[Quick start](#quick-start) · [Features](#features) · [Architecture](#architecture) · [Evaluation](#evaluation) · [Security and limitations](#security-and-limitations)

[![CI](https://github.com/Samarthuday/RiskLens-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Samarthuday/RiskLens-AI/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)

**No public demo URL is currently verified.** Run the synthetic workspace locally using the instructions below.

</div>

---

## Overview

RiskLens helps an analyst answer a focused question: **does this activity warrant further review, and what evidence supports that decision?** The workflow opens a transaction, examines earlier activity, builds a source-linked investigation, and records a human disposition with an audit trail.

The research model target is suspicious activity in synthetic AML data. RiskLens is **not** a payment-fraud, chargeback, customer-abuse, or realized-loss model. The app runs without a model artifact or credentials; in that mode it displays evidence and uncertainty and returns no model probability. It does not invent scores.

The research foundation is [Quantitative Transaction Risk Modeling](https://github.com/Samarthuday/Quantitative-Transaction-Risk-Modeling), pinned to commit [`bbe7921`](https://github.com/Samarthuday/Quantitative-Transaction-Risk-Modeling/commit/bbe79212099c9d81c74c643362d52c228db7db08).

## Features

- **Guided synthetic investigations** with routine, burst, explainable, and insufficient-history scenarios.
- **Point-in-time account history** that excludes the current event, later events, and tied timestamps.
- **Evidence-linked reports** with supporting indicators, counter-evidence, missing information, and uncertainty.
- **Optional compatible model scoring** with local SHAP contributions when a trusted v2 artifact is configured.
- **Human-owned case decisions** with analyst notes, revision history, reopening, and workflow traces.
- **Full-store transaction queue** with server-side search, filters, sorting, and pagination.
- **Read-only investigation assistant** that selects backend-owned evidence for explain, challenge, and missing-information intents.
- **Signed Razorpay Test Mode webhook receiver** with durable event receipts and protected owner views; no live account verification is claimed.
- **Hypothetical policy simulation** and measured local request/investigation observability.

## Quick start

### Requirements

- Python 3.12
- Git
- Node.js 22+ only if you want to run the frontend checks

### Install and run

```bash
git clone https://github.com/Samarthuday/RiskLens-AI.git
cd RiskLens-AI

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -c requirements.lock .
python -m pip install --no-deps --no-build-isolation -e .

cp .env.example .env
uvicorn app.main:app --host 127.0.0.1 --port 7860
```

Open <http://127.0.0.1:7860>. The interactive API docs are at <http://127.0.0.1:7860/api/docs>.

No raw dataset, model, API key, or payment-provider credentials are needed for the local synthetic demo. The default SQLite database is `data/risklens.sqlite3` and is ignored by Git. To use the development launcher instead, run `python scripts/dev.py` (port 3000).

The normal install is runtime-only. For tests and training tools, install the full development lock with `python -m pip install -r requirements.lock`; for a compatible model artifact, install the `model` extra. The Docker image excludes training and model packages by default. On an amd64 Linux host, build model support with `docker compose build --build-arg INSTALL_MODEL_CPU=true`; this uses the CPU-only XGBoost distribution.

### Try the guided workflow

1. Choose **Burst pattern** on the overview and start the guided investigation. If the current workspace contains demo activity or cases, RiskLens asks before replacing them.
2. Inspect the selected synthetic transaction and run its investigation. The burst scenario focuses on a transaction with prior same-currency activity.
3. Review the evidence, source records, counter-evidence, and missing information.
4. Save a human decision and note, then reopen the case to inspect its saved history and trace.
5. Try the assistant intents if an LLM provider is configured. The assistant selects evidence IDs; the application renders the stored evidence and owns the factual wording.

All records created by the guided scenarios are synthetic. A simulation reset removes only simulated transaction records in the current workspace; the guided flow displays a confirmation before it replaces those records and their investigations.

## Model artifact

This checkout intentionally does not include a trained `risklens-causal-v2` model or the upstream dataset. The app remains usable in evidence-only mode. The historical source artifact is incompatible with the corrected HHI feature semantics and must not be used for live scoring.

After rights review and a compatible training run, place a **trusted** artifact at the configured path, calculate its digest, and set both `RISKLENS_MODEL_PATH` and `RISKLENS_MODEL_SHA256` in `.env`:

```bash
mkdir -p artifacts
cp /path/to/trusted/risk_model.joblib artifacts/risk_model.joblib
shasum -a 256 artifacts/risk_model.joblib
```

The artifact must declare the exact `risklens-causal-v2` contract and match [the manifest schema](docs/model-artifact-manifest.schema.json). Verify it before use:

```bash
python scripts/verify_artifact.py \
  --artifact artifacts/risk_model.joblib \
  --sha256 YOUR_TRUSTED_SHA256
```

Never load an untrusted joblib file: deserialization can execute code. See [the research foundation](docs/research-foundation.md) for feature compatibility, training steps, and data provenance.

## Architecture

```mermaid
flowchart LR
    Browser[Analyst dashboard] --> API[FastAPI]
    API --> Store[(SQLite store)]
    API --> Evidence[Bounded evidence tools]
    Evidence --> History[Point-in-time transaction history]
    API --> Model[Optional compatible model]
    API --> Assistant[Optional evidence selector]
    API --> Review[Human decision and audit trace]
```

The deterministic backend computes features and evidence, validates report claims against stored tool results and source records, and owns policy outcomes. The optional assistant cannot calculate risk, invent evidence, or take a payment action. Further detail is in [the architecture notes](docs/architecture.md) and [API guide](docs/api.md).

## Research metrics and evaluation

The values below are **historical results copied from the pinned source repository**. They are not RiskLens v2 results, live model outputs, or evidence of payment-fraud performance.

| Historical metric | Value | Scope |
| --- | ---: | --- |
| PR-AUC | 0.9859286 | Source model 2.1.0 · synthetic SAML-D · held-out test split |
| ROC-AUC | 0.9998338 | Source model 2.1.0 · synthetic SAML-D · held-out test split |
| Recall at top 0.1% alert budget | 83.8843% | Source model 2.1.0 · synthetic SAML-D · held-out test split |

RiskLens v2 model performance, assistant usefulness, human-study results, and hosted-service measurements have not been established. The existing 18-case investigation evaluation checks deterministic report integrity and prompt-text isolation; it does not measure model accuracy, assistant usefulness, or analyst productivity. See [the research foundation](docs/research-foundation.md) for metric provenance and limitations.

## Development and checks

```bash
# Python quality and behavior
ruff check app scripts tests src
pytest -q
python scripts/run_investigation_eval.py

# Frontend syntax and queue pagination regressions (Node.js 22+)
npm run check
```

GitHub Actions runs Ruff, pytest, frontend checks, and an application import check on pushes to `main` and pull requests.

## API overview

| Endpoint | Description |
| --- | --- |
| `GET /health`, `GET /ready` | Liveness and readiness |
| `GET /api/v1/model/metadata` | Loaded artifact state and separately attributed research results |
| `GET/POST /api/v1/transactions` | Search the transaction store or ingest a transaction |
| `POST /api/v1/risk/score` | Score a stored transaction if a compatible model is loaded |
| `POST/GET /api/v1/investigations` | Create or list evidence reports |
| `GET /api/v1/investigations/{id}` | Reopen a saved investigation |
| `POST /api/v1/investigations/{id}/assistant` | Optional intent-specific evidence selection |
| `GET /api/v1/investigations/{id}/trace` | Inspect workflow and tool events |
| `POST /api/v1/cases/{id}/review` | Save a human disposition and note |
| `GET /api/v1/monitoring/metrics` | Measured local service and investigation metrics |
| `POST /api/v1/policies/simulate` | Compare hypothetical policy costs |
| `POST /api/v1/webhooks/razorpay` | Receive signature-verified Test Mode events |

OpenAPI documentation is available at `/api/docs`. For the full route list and payload examples, see [docs/api.md](docs/api.md).

## Docker

```bash
cp .env.example .env
docker compose up --build
```

The application listens on port 7860. Without a trusted artifact, it starts in evidence-only mode. Docker Compose persists `/app/data` in `./data`. Use a single backend instance while the app uses SQLite and per-process rate limits. See [deployment guidance](docs/deployment.md) before exposing an instance publicly.

## Security and limitations

- This is a simulated financial research demonstration. It does not approve, reject, hold, refund, or move real money.
- Analyst dispositions remain human-owned. Assistant output is optional, bounded, and read-only.
- The default local configuration is intended for development. SQLite needs a persistent volume and a single backend instance; per-process rate limits and disposable browser sessions are not production authentication, distributed controls, or managed persistence. A PostgreSQL URL is rejected because no PostgreSQL adapter is implemented.
- No public deployment URL or live Razorpay Test Mode validation is claimed.
- Synthetic SAML-D results do not establish performance on institution data. Score-distribution drift does not establish a drop in predictive performance.
- SAML-D is identified upstream as CC BY-NC-SA 4.0. Confirm that the intended use and artifact distribution are permitted before training or publishing a derived model.
- The optional LLM integration excludes free-text transaction descriptions, but lexical output checks do not prove semantic correctness.

## Project documents

- [Architecture](docs/architecture.md)
- [API guide](docs/api.md)
- [Research foundation and metric provenance](docs/research-foundation.md)
- [Deployment guidance](docs/deployment.md)
- [Razorpay readiness implementation ledger](docs/razorpay-readiness-implementation.md)

## Licensing

This repository currently has no `LICENSE` file, so its code is not presented here as open source under a specific license. Dataset and derived-model rights are separate and must be reviewed independently. Add an explicit project license before inviting external reuse or contributions.
