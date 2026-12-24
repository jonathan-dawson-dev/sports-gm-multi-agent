# Multi-Agent Sports GM & Trade Simulator

[![CI](https://github.com/jonathan-dawson-dev/sports-gm-multi-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/jonathan-dawson-dev/sports-gm-multi-agent/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/jonathan-dawson-dev/sports-gm-multi-agent)](https://github.com/jonathan-dawson-dev/sports-gm-multi-agent/releases)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff/blob/main/README.md)

A production-hardened, multi-cloud NBA Front Office trade simulator built with **LangGraph**, **FastAPI**, **Pydantic v2**, and **OpenTelemetry**. It pairs an interactive War-Room UI and bounded Win-Now Coach vs. Rebuild GM debate loop with a **deterministic 2026-27 NBA CBA Cap Arbiter** (2-team & 3-team trades + Stepien Rule) and a **6-hour read-through live data layer**, packaged in a single container that runs identically on **GCP Cloud Run** and **AWS Lambda Function URLs**.

---

## Architecture

```mermaid
flowchart LR
    API["FastAPI (/simulate-trade)<br/>X-API-Key + Rate Limit"] --> Scout["Scouting Node<br/>(nba_api, httpx+bs4, ddgs)"]
    Scout --> Coach["Win-Now Coach<br/>(WORKER_MODEL)"]
    Coach --> GM["Rebuild GM<br/>(WORKER_MODEL / CBA Repair)"]
    GM --> Arbiter{"Deterministic Cap Arbiter<br/>(2026-27 CBA Pure Python)"}
    Arbiter -->|"Illegal & iter < max_iterations (<= 3)"| GM
    Arbiter -->|"Legal OR max_iterations reached"| Synth["Final Synthesis Memo<br/>(SYNTHESIS_MODEL)"]
    Synth --> Out["TradeState JSON Response"]

    Scout -. "6h TTL Cache" .-> Store[("SQLite / Firestore / DynamoDB")]
    API -. "OTel Spans + JSON Logs + Weave" .-> Trace["OpenTelemetry & CoreWeave Forge (Weave)"]
```

### Core Engineering Guardrails
1. **Bounded Autonomy (`src/models.py`, `src/graph.py`):** Every cyclic edge enforces `max_iterations <= 3` in `TradeState`. When the Cap Arbiter rejects a deal, `gm_node` strips Second Apron / Stepien Rule violations and proposes matching-salary roster fillers up to `max_iterations`.
2. **Deterministic Cap Arbiter (`src/tools/cap_validator.py`):** All salary-cap arithmetic, 2- and 3-team routing, and Stepien Rule checks are computed in pure Python — never delegated to an LLM.
3. **Resilient Live Data (`src/tools/live_data.py`):** Fetches 2026-27 player stats (`nba_api` with browser headers and timeout), team salary tables (`httpx` + `beautifulsoup4` with season-column matching), and trade/injury news (`ddgs`), backed by a 6-hour read-through cache and graceful fallbacks. Unverified `fallback` cap sheets cannot certify a trade as legal.
4. **Observability (`src/providers/telemetry.py`):** Structured JSON logging (with OpenTelemetry `trace_id` / `span_id` correlation), OpenTelemetry spans (`OTEL_EXPORTER=none | console | otlp`), and optional **CoreWeave Forge / W&B Weave** tracing (`@weave_op`) when `WEAVE_PROJECT` and `WANDB_API_KEY` are set.
5. **Interactive War-Room UI & SSE Streaming (`src/main.py`, `src/static/index.html`):** Serves an interactive 2/3-team trade simulator at `GET /` backed by Server-Sent Events (`POST /simulate-trade/stream`).

---

## Official 2026-27 NBA CBA Rules Enforced

| Threshold / Rule | 2026-27 Amount | Enforced Behavior |
| :--- | :--- | :--- |
| **Salary Cap** | `$164,961,000` | Teams remaining under the cap absorb incoming salary via cap space. |
| **Over Cap — Tier 1** | `outgoing <= $7,500,000` | Incoming salary limited to `200% + $250,000`. |
| **Over Cap — Tier 2** | `$7,500,000 < outgoing <= $29,000,000` | Incoming salary limited to `outgoing + $7,500,000`. |
| **Over Cap — Tier 3** | `outgoing > $29,000,000` | Incoming salary limited to `125% + $250,000`. |
| **Luxury Tax** | `$200,428,000` | Tracked in `TeamCapSheet.apron_status` (`above_tax`). |
| **First Apron** | `$209,015,000` | Incoming salary cannot exceed **100%** of outgoing salary. |
| **Second Apron** | `$221,686,000` | Bans aggregating multiple outgoing contracts (`> 1` player), sending cash, and trading distant future picks (`>= 2033`) or pick swaps. |
| **Integrity & Stepien Guards** | — | Enforces the **Stepien Rule** (no consecutive future 1st-round picks), rejects duplicate players, normalized self-trades, mismatched team cap sheets, and unverified fallback payrolls; supports 2- & 3-team trades plus picks-only/cash deals. |

---

## Security & Cost-Hardening

- **No Unauthenticated Cloud Endpoints:**
  - **GCP Cloud Run:** Private by default (IAM-authenticated; no `allUsers` invoker binding), `min_instance_count = 0`, `max_instance_count = 2`, `max_instance_request_concurrency = 4`.
  - **AWS Lambda Function URL:** Enforces `authorization_type = "AWS_IAM"` (SigV4 required; unauthenticated requests return `403`), `reserved_concurrent_executions = 2`, and `7`-day CloudWatch log retention.
- **Application Layer (`src/main.py`):** Constant-time `X-API-Key` verification (when `API_KEY` is set) and a per-instance sliding-window rate limiter (`RATE_LIMIT_RPM`, default `20` req/min returning `429`) on `POST /simulate-trade`, while `GET /health` remains open for platform probes.
- **Container (`Dockerfile`):** Multi-stage `python:3.12-slim` + `uv` build running as non-root `appuser` on port `8080` with `aws-lambda-adapter:0.9.1`.
- **Runtime IAM & Budgets:** Dedicated Service Account / IAM Role without static cloud keys, plus `$10/month` budget alerts on both clouds. GCP grants project-level Vertex AI, Firestore, and trace permissions; AWS scopes DynamoDB access to the cache table ARN while permitting inference across foundation models/inference profiles and wildcard logging/tracing resources.

---

## Local Development

### Prerequisites
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)

### Setup & Run
```bash
cp .env.example .env
# Add your GEMINI_API_KEY to .env
uv sync

# Run lint & unit/smoke tests
uv run ruff check .
uv run pytest -v

# Start FastAPI server on :8080
uv run uvicorn src.main:app --host 0.0.0.0 --port 8080
```

### Example Local Request
```bash
curl -s http://localhost:8080/health

curl -s -X POST http://localhost:8080/simulate-trade \
  -H "Content-Type: application/json" \
  -d '{
    "proposal": {
      "team_a": "LAL",
      "team_b": "CHI",
      "team_a_outgoing_players": [{"name": "Rui Hachimura", "team": "LAL", "salary": 18259259}],
      "team_b_outgoing_players": [{"name": "Alex Caruso", "team": "CHI", "salary": 18100000}],
      "team_a_outgoing_picks": ["2028 2nd Round"]
    },
    "team_a_cap_sheet": {"team": "LAL", "total_payroll": 195000000, "apron_status": "over_cap"},
    "team_b_cap_sheet": {"team": "CHI", "total_payroll": 160000000, "apron_status": "below_cap"}
  }'
```

---

## Multi-Cloud Deployment

A single multi-stage [Dockerfile](Dockerfile) powers both targets. Both Terraform stacks use a **two-step apply** so the container registry exists before Cloud Run / Lambda pulls the image.

| Target | `MODEL_PROVIDER` | `STORE_PROVIDER` | Default Models | Infra |
| :--- | :--- | :--- | :--- | :--- |
| **Local** | `gemini_studio` | `sqlite` (`data/cache.db`) | `gemini-4-hydrogen` / `gemini-4-neon` | — |
| **GCP Cloud Run** | `gcp_vertex` | `firestore` | `gemini-4-hydrogen` / `gemini-4-neon` | `infra/gcp/main.tf` |
| **AWS Lambda** | `aws_bedrock` | `dynamodb` | `us.amazon.nova-2-lite-v1:0` / `us.anthropic.claude-sonnet-4-6` | `infra/aws/main.tf` |
| **CoreWeave Forge / Cloud** | `coreweave_forge` | `sqlite` | `meta-llama/Llama-3.1-8B-Instruct` / `meta-llama/Llama-3.3-70B-Instruct` | `infra/coreweave/deployment.yaml` |

### Run on CoreWeave Forge (Open Models + Weave Evals)
Set `MODEL_PROVIDER=coreweave_forge`, `WEAVE_PROJECT=sports-gm-multi-agent`, and `WANDB_API_KEY=<YOUR_FORGE_API_KEY>` in `.env` (uses `https://api.inference.wandb.ai/v1`), then run:

```bash
# Run automated Weave Evaluation across all 4 CBA/3-team scenarios
uv run python scripts/run_weave_eval.py

# Or launch the War-Room UI backed by CoreWeave Forge + Weave tracing
uv run uvicorn src.main:app --host 0.0.0.0 --port 8080
```

For CoreWeave Kubernetes (CKS), apply [infra/coreweave/deployment.yaml](infra/coreweave/deployment.yaml) after creating the `sports-gm-secrets` Kubernetes secret.

### Deploy to GCP Cloud Run
Enable required APIs (`run`, `artifactregistry`, `firestore`, `aiplatform`, `cloudbuild`, `cloudtrace`, `billingbudgets`, `monitoring`, `cloudresourcemanager`), then:

```bash
# 1. Bootstrap Artifact Registry, Firestore (+ TTL), Service Account, and $10 Budget
terraform -chdir=infra/gcp init
terraform -chdir=infra/gcp apply \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="billing_account_id=<YOUR_BILLING_ACCOUNT_ID>" \
  -var="alert_email=<YOUR_ALERT_EMAIL>"

# 2. Build & push container via Cloud Build
gcloud builds submit \
  --tag us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/sports-gm-multi-agent/sports-gm-multi-agent:latest \
  . --project=<YOUR_GCP_PROJECT_ID>

# 3. Deploy Cloud Run
terraform -chdir=infra/gcp apply \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="billing_account_id=<YOUR_BILLING_ACCOUNT_ID>" \
  -var="alert_email=<YOUR_ALERT_EMAIL>" \
  -var="image_uri=us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/sports-gm-multi-agent/sports-gm-multi-agent:latest"

# Test IAM-protected endpoint
TOKEN=$(gcloud auth print-identity-token)
curl -H "Authorization: Bearer $TOKEN" <YOUR_CLOUD_RUN_URL>/health
```

### Deploy to AWS Lambda (Function URL)
```bash
# 1. Bootstrap ECR, DynamoDB (+ TTL), IAM Role, CloudWatch Log Group, and $10 Budget
terraform -chdir=infra/aws init
terraform -chdir=infra/aws apply \
  -var="alert_email=<YOUR_ALERT_EMAIL>"

# 2. Build arm64 image (--provenance=false for Lambda compatibility) & push to ECR
aws ecr get-login-password --region us-west-2 | \
  docker login --username AWS --password-stdin <YOUR_AWS_ACCOUNT_ID>.dkr.ecr.us-west-2.amazonaws.com

docker buildx build --platform linux/arm64 --provenance=false \
  -t <YOUR_AWS_ACCOUNT_ID>.dkr.ecr.us-west-2.amazonaws.com/sports-gm-multi-agent:latest \
  --push .

# 3. Deploy Lambda Function + AWS_IAM Function URL
terraform -chdir=infra/aws apply \
  -var="alert_email=<YOUR_ALERT_EMAIL>" \
  -var="image_uri=<YOUR_AWS_ACCOUNT_ID>.dkr.ecr.us-west-2.amazonaws.com/sports-gm-multi-agent:latest"
```
*(Invoke the AWS Function URL using AWS SigV4 signing, e.g., via `botocore.auth.SigV4Auth` or `awscurl --service lambda`.)*

---

## Cost Controls & Teardown

Both stacks scale to zero when idle and include `$10/month` budget alerts. To tear down all cloud resources:

```bash
# Tear down GCP resources
terraform -chdir=infra/gcp destroy \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="billing_account_id=<YOUR_BILLING_ACCOUNT_ID>" \
  -var="alert_email=<YOUR_ALERT_EMAIL>" \
  -var="image_uri=us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/sports-gm-multi-agent/sports-gm-multi-agent:latest"

# Tear down AWS resources
terraform -chdir=infra/aws destroy \
  -var="alert_email=<YOUR_ALERT_EMAIL>" \
  -var="image_uri=<YOUR_AWS_ACCOUNT_ID>.dkr.ecr.us-west-2.amazonaws.com/sports-gm-multi-agent:latest"
```
