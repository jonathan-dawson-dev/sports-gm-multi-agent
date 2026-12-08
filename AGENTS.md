# Project Architecture: Multi-Agent Sports GM & Trade Simulator

## Engineering Standards ("By the Book")
- **Python & Tooling:** Python 3.12+ managed strictly via `uv`. Every module must pass `ruff` linting and `pytest`.
- **Cloud-Only Inference (Zero Local Models — Overridable via Env Vars):**
  - `gemini_studio`: Google AI Studio (`WORKER_MODEL=gemini-4-hydrogen`, `SYNTHESIS_MODEL=gemini-4-neon`) via `GEMINI_API_KEY`. Note: Gemini 4 models use `thinking_level` (`low`/`medium`/`high`) rather than `temperature`.
  - `gcp_vertex`: Vertex AI (`WORKER_MODEL=gemini-4-hydrogen`, `SYNTHESIS_MODEL=gemini-4-neon`) via Service Account ADC.
  - `aws_bedrock`: Amazon Bedrock (`WORKER_MODEL=us.amazon.nova-2-lite-v1:0`, `SYNTHESIS_MODEL=us.anthropic.claude-sonnet-4-6-v1:0`) via IAM Role.
- **Multi-Cloud Persistence (`src/providers/store.py`):**
  - `sqlite` locally (`data/cache.db`), `firestore` on GCP, `dynamodb` on AWS with a 6-hour TTL.

## Hard Architectural Guardrails
1. **Bounded Autonomy:** Every cyclic edge in LangGraph (Coach vs. GM debate and cap-rejection revision loop) MUST enforce `max_iterations <= 3` in state.
2. **Deterministic Cap Arbiter (`src/tools/cap_validator.py`):** Never allow an LLM to compute salary-cap math. Enforce official 2026-27 NBA CBA rules in pure Python:
   - Salary Cap: `$164,961,000` | Luxury Tax: `$200,428,000`
   - First Apron: `$209,015,000` (incoming salary cannot exceed 100% of outgoing salary)
   - Second Apron: `$221,686,000` (bans aggregating multiple outgoing contracts in a single trade; blocks cash/distant pick swaps)
3. **Real-Time Web Data Layer (`src/tools/live_data.py`):** Fetch live 2026-27 player stats via `nba_api`, live 2026-27 team payrolls via `httpx` + `beautifulsoup4`, and breaking injury/trade news via `ddgs` web search, backed by a 6-hour read-through cache and resilient fallback if upstream endpoints rate-limit.
4. **Observability:** Instrument every LangGraph node and external tool call with OpenTelemetry spans (`opentelemetry-sdk`).
