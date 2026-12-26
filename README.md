# Dellivery NDR Rescue

A small pilot app for rescuing failed deliveries through a WhatsApp-style web chat and an operations console. Runtime shipments, metrics, and intervention cases come from SQLite-backed application/TMS events; the app creates no demo shipments. An optional OpenAI-compatible LLM can interpret ambiguous messages; deterministic multilingual intents remain as a local fallback.

## Run locally

From a clean Windows checkout:

1. Create a Python 3.11+ virtual environment: `py -3.11 -m venv .venv`.
2. Activate it with `.\.venv\Scripts\Activate.ps1` and install dependencies with `python -m pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and run `python -m uvicorn app.main:app --reload --env-file .env`.
4. Open `http://127.0.0.1:8000`.

Run checks with `python -m pytest -q`.

Set `ENABLE_EVAL=true` only when automated evaluation is expected; both eval routes return 404 otherwise. `TMS_MODE=local` never claims a TMS write succeeded. Demo deployments load the bundled `dataset/ndr_events.jsonl` records with `[DEMO]` brands and dataset-source timeline entries. Set `LOAD_DEMO_SHIPMENTS=false` explicitly for a runtime that should start with an empty database; otherwise demo seeding is enabled by default.

## Current pilot features
- Ops list with brand/language/date filters, 30-minute contact SLA, assigned-agent/last-activity columns, filtered shipment and metrics CSV exports, and chronological shipment timeline. Rescue counts only after an explicitly mapped TMS delivered status; a scheduled retry is not counted as rescued.
- Human intervention queue sourced from persisted escalations only: unanswered reminder, repeated ambiguous replies, or actual TMS write failures; claim, reply, resolve, and close actions are persisted.
- Metrics and empty states are database-derived. Optional demo startup imports records from `dataset/ndr_events.jsonl`; it does not create fabricated shipment records or claim TMS/live data.
- English/Hindi/Hinglish/Tamil workflows; a configured LLM receives masked recent conversation context and returns intent only. Explicit customer confirmation is still required before TMS actions.
- Re-attempt dates are validated in IST (today through three days ahead, excluding Sunday) and restricted to morning/afternoon/evening. Corrected addresses require a separate landmark, six-digit pincode, and verified serviceability.
- Explicit customer confirmation before an action write; brand settings control tone, supported languages, and allowed actions.
- Customer-wide persistent STOP opt-out using a keyed phone fingerprint, polite abuse handling, server-side operator promise blocking, and human escalation on ambiguous/provider failures.
- Shared 28-RPM TMS request limiter, exponential jittered retries for safe reads, configurable pagination with a 2,000-record count check, and a unique local write ledger. POST retries occur only when documented server-side idempotency is explicitly enabled; ambiguous results stay with an operator.

## TMS connection

The official sandbox contract has been inspected and tested. `.env.example` contains the verified host, `Authorization: Bearer` auth, 50-record `/v1/ndr` pagination, nested NDR field mappings, pincode check, action-specific shipment write endpoints, and `Idempotency-Key` support. Copy it to `.env` and supply a tenant `TMS_API_KEY` (create one with `POST /v1/sandbox/tenants`) plus a separate `TMS_SYNC_ADMIN_KEY`. A non-empty API key auto-selects remote mode unless `TMS_MODE` is explicitly set. The service polls on startup and every `TMS_POLL_INTERVAL_SECONDS` (default 900); **Sync TMS** calls the authenticated `POST /api/tms/sync`. Only the initial import is held to the configured expected count; later open-NDR polls accept the smaller list as actions close NDRs. A bounded shipment-status reconciler reads pending shipment details and updates delivered/RTO metrics. `GET /api/tms/status` reports contract readiness and runtime connectivity.

The sandbox write requests, acknowledgements, address response, prepaid payment-link response, and pincode serviceability response have been probed using disposable sandbox shipments. Each action uses the documented idempotency header; ambiguous responses are not replayed. The bundled 2,000-event JSONL file uses the same nested `customer`/`address` model and is handled by the field adapter.

## LLM configuration

Set `LLM_API_KEY` and, if using a compatible gateway, `LLM_BASE_URL` and `LLM_MODEL`. Recent messages are sent only after phone, email, name, address, and pincode masking; address/location-heavy messages are withheld in full. The model can classify intents but cannot issue an action without the deterministic confirmation flow. When no LLM key is configured, the dashboard labels the agent “rules only.” For actual ₹ cost reporting, configure `LLM_INPUT_USD_PER_1M`, `LLM_OUTPUT_USD_PER_1M`, and `USD_TO_INR`; the dashboard reports cost only when token usage and prices are present.

## Brand configuration

`GET /api/brands` lists brands present in shipment data and their effective settings. `PUT /api/brands/{brand}/config` accepts `tone`, `allowed_languages`, and `allowed_actions`; its global action allowlist excludes refunds, discounts, free delivery, and other unsupported actions.

## Eval API
When `ENABLE_EVAL=true`:
- `POST /api/eval/conversations` with `{"awb":"...","tms_api_key":"..."}` starts a shipment conversation.
- `POST /api/eval/conversations/{id}/messages` with `{"text":"..."}` processes one customer message and waits for action processing.

The offline evaluation runner accepts the bundled 300-record customer/gold dataset as well as normalized JSON/JSONL/CSV records. Run `python -m app.evaluator` to regenerate `reports/dataset-evaluation.json`; it reports deterministic intent/outcome accuracy, language accuracy, source-message safety audit coverage, incorrect decisions, and cost per gold-rescued shipment when per-record cost is present. It does not claim that a one-turn label audit is a generated-agent end-to-end test.

## Deployment

Use a persistent volume for `DATABASE_PATH` and its `.optout-key` sibling (or set a shared `OPTOUT_HASH_KEY` secret consistently across replicas). Keep `.env`, TMS keys, LLM keys, and `TMS_SYNC_ADMIN_KEY` in the deployment secret manager. Run Uvicorn behind a TLS-terminating reverse proxy; set restrictive admin authentication/network policy for ops and the sync endpoint. Enable `ENABLE_EVAL=true` only on the evaluator deployment. Configure the verified TMS contract before setting remote mode; monitor `/api/health`, `/api/tms/status`, failed intervention cases, and partial/missing record-count errors.

## Safety and operational notes
This pilot does not collect card data or promise refunds/discounts. The customer conversation channel is an in-app WhatsApp-style simulation, not live WhatsApp/SMS: an outbound customer-channel provider, delivery receipts, and secure customer access link distribution still need to be provisioned before the 30-minute reach target can be claimed. Configure access controls and TLS before exposing any deployment; do not commit secrets or production customer data.
