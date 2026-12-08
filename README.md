# Multi-Agent Sports GM & Trade Simulator

A cloud-native, multi-agent NBA Front Office trade simulator built with **LangGraph**, **FastAPI**, **Pydantic v2**, and **OpenTelemetry**. It pairs a bounded Coach-vs.-GM debate loop with a **deterministic 2026-27 NBA CBA Cap Arbiter** and a **6-hour read-through live data layer**, packaged in a single container that runs identically on **GCP Cloud Run** and **AWS Lambda Function URLs**.

---

## Architecture

```mermaid
flowchart LR
    API["FastAPI (/simulate-trade)"] --> Scout["Scouting Node<br/>(nba_api, httpx+bs4, ddgs)"]
    Scout --> Coach["Win-Now Coach<br/>(WORKER_MODEL)"]
    Coach --> GM["Rebuild GM<br/>(WORKER_MODEL)"]
    GM --> Arbiter{"Deterministic Cap Arbiter<br/>(2026-27 CBA Python)"}
    Arbiter -->|"Illegal & iter < max_iterations (<= 3)"| GM
    Arbiter -->|"Legal OR max_iterations reached"| Synth["Final Synthesis Memo<br/>(SYNTHESIS_MODEL)"]
    Synth --> Out["TradeState JSON Response"]

    Scout -. "6h TTL Cache" .-> Store[("SQLite / Firestore / DynamoDB")]
    API -. "OTel Spans" .-> Trace["OpenTelemetry"]
```

### Key Engineering Guardrails
1. **Bounded Autonomy:** Cyclic edges in `src/graph.py` enforce `max_iterations <= 3` in `TradeState`.
2. **Deterministic Cap Arbiter (`src/tools/cap_validator.py`):** All salary-cap math is computed in pure Python — never delegated to an LLM.
3. **Resilient Live Data (`src/tools/live_data.py`):** Fetches 2026-27 player stats (`nba_api` with browser headers and timeout), team salary tables (`httpx` + `beautifulsoup4`), and trade/injury news (`ddgs`), backed by a 6-hour read-through cache and graceful fallbacks.
4. **Observability (`src/providers/telemetry.py`):** OpenTelemetry spans instrument every LangGraph node, API endpoint, and external tool call.

---

## Official 2026-27 NBA CBA Rules Enforced

| Threshold | 2026-27 Amount | Enforced Rule |
| :--- | :--- | :--- |
| **Salary Cap** | `$164,961,000` | Teams remaining under the cap absorb incoming salary via cap space. |
| **Over Cap (Below 1st Apron)** | `> $164,961,000` | Incoming salary limited to `125% + $250,000` of outgoing salary. |
| **Luxury Tax** | `$200,428,000` | Tracked in `TeamCapSheet.apron_status` (`above_tax`). |
| **First Apron** | `$209,015,000` | Incoming salary cannot exceed **100%** of outgoing salary. |
| **Second Apron** | `$221,686,000` | Bans aggregating multiple outgoing contracts (`> 1` player), sending cash, and trading distant future picks (`>= 2033`) or pick swaps. |

---

## Local Development

### Prerequisites
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)

### Setup & Run
```bash
cp .env.example .env
# Add your GEMINI_API_KEY to .env
uv sync

# Run lint & tests
uv run ruff check .
uv run pytest -v

# Start FastAPI server on :8080
uv run uvicorn src.main:app --host 0.0.0.0 --port 8080
```

### Example API Request
```bash
curl -s http://localhost:8080/health

curl -s -X POST http://localhost:8080/simulate-trade \
  -H "Content-Type: application/json" \
  -d '{
    "proposal": {
      "team_a": "LAL",
      "team_b": "CHI",
      "team_a_outgoing_players": [{"name": "Rui Hachimura", "team": "LAL", "salary": 18259259}],
      "team_b_outgoing_players": [{"name": "Alex Caruso", "team": "CHI", "salary": 18100000}]
    },
    "team_a_cap_sheet": {"team": "LAL", "total_payroll": 195000000, "apron_status": "over_cap"},
    "team_b_cap_sheet": {"team": "CHI", "total_payroll": 160000000, "apron_status": "below_cap"}
  }'
```

---

## Multi-Cloud Deployment

A single multi-stage [Dockerfile](Dockerfile) (`python:3.12-slim` + `uv` + AWS Lambda Web Adapter `0.9.1` on port `8080`) powers both targets.

| Target | `MODEL_PROVIDER` | `STORE_PROVIDER` | Default Models | Terraform |
| :--- | :--- | :--- | :--- | :--- |
| **Local** | `gemini_studio` | `sqlite` (`data/cache.db`) | `gemini-4-hydrogen` / `gemini-4-neon` | — |
| **GCP Cloud Run** | `gcp_vertex` | `firestore` | `gemini-4-hydrogen` / `gemini-4-neon` | `infra/gcp/main.tf` |
| **AWS Lambda** | `aws_bedrock` | `dynamodb` | `us.amazon.nova-2-lite-v1:0` / `us.anthropic.claude-sonnet-4-6-v1:0` | `infra/aws/main.tf` |

### Deploy to GCP Cloud Run
```bash
cd infra/gcp
terraform init
terraform apply \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="billing_account_id=<YOUR_BILLING_ACCOUNT_ID>"

# Build & push container to Artifact Registry
gcloud builds submit --tag us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/sports-gm-multi-agent/sports-gm-multi-agent:latest ../..
```

### Deploy to AWS Lambda (Function URL)
```bash
cd infra/aws
terraform init
terraform apply

# Build arm64 image & push to ECR
aws ecr get-login-password --region us-west-2 | docker login --username AWS --password-stdin <ECR_REGISTRY>
docker buildx build --platform linux/arm64 -t <ECR_REPO_URL>:latest --push ../..
```

---

## Cost Controls & Teardown

Both Terraform stacks include **$10/month budget alerts** (`google_billing_budget` and `aws_budgets_budget`), scale-to-zero compute (`min_instance_count = 0` on Cloud Run; pay-per-request Lambda + DynamoDB), and least-privilege IAM.

To tear down all cloud resources and stop any ongoing charges:

```bash
# Tear down GCP resources
cd infra/gcp && terraform destroy -var="project_id=<YOUR_GCP_PROJECT_ID>" -var="billing_account_id=<YOUR_BILLING_ACCOUNT_ID>"

# Tear down AWS resources
cd infra/aws && terraform destroy
```
