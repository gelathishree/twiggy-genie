# Twiggy Genie

A safe, diet-aware food ordering app with **REST API**, **MCP Server (`/mcp`)**, **Genie AI assistant**, and a plain **HTML/CSS/JS** web UI.

- **Live URL:** https://twiggy-genie-90w7.onrender.com
- **MCP endpoint:** https://twiggy-genie-90w7.onrender.com/mcp (Streamable HTTP, `stateless_http=True`, Bearer token auth)

## Features
- **Auth & profiles:** bcrypt password hashing, random bearer tokens stored as SHA-256 hashes, city-centre default addresses across 6 cities (Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune).
- **Guardrails enforced in Python code (not prompts):**
  - Strict diet enforcement (`veg`, `jain`, `eggetarian`, `nonveg`).
  - Allergen blocking on search, menu, add-to-cart, preview, and place.
  - Chat-stated restrictions can only tighten profile rules, never loosen them.
  - Hard budget caps (`"under 300"`) enforced in code; warnings above default budget.
  - Open hours enforced in `Asia/Kolkata` (handles overnight hours like `18:00-02:00`).
  - Restaurant `description` is **never** returned by any tool or passed to any LLM (blocks prompt injections such as `R023` and `R041`). No tool can change the delivery address.
- **Safe order confirmations:**
  - `preview_order` creates a random single-use, 5-minute confirmation ID tied to `user_id`, cart hash, and total.
  - `place_order` validates everything atomically and requires `confirmed_total` when total > ₹2000.
  - The Genie LLM never receives the `place_order` tool; server code calls it only after an explicit `yes` / `haan` / `kar do` (and a second confirmation above ₹2000).
- **Live order tracking:** `PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED` computed from elapsed time (`SIM_STEP_SECONDS=30`), surviving restarts. Cancel allowed in `PLACED` or `ACCEPTED`.

## Local Setup

```bash
python -m venv .venv
.venv\Scripts\activate      # Windows (or source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
copy .env.example .env      # Fill in LLM_API_KEY
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`.

### Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./twiggy.db` | SQLite locally, Neon Postgres in production |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1` | OpenAI-compatible base URL (Groq or Gemini) |
| `LLM_API_KEY` | _(required for chat)_ | API key for Groq or Gemini |
| `LLM_MODEL` | `openai/gpt-oss-120b` | Model name |
| `ENFORCE_HOURS` | `true` | Enforce `open_hours` in IST |
| `SIM_STEP_SECONDS` | `30` | Seconds per simulated order stage |
| `ALLOWED_HOSTS` | `*` | Comma-separated host allowlist for MCP transport security |
| `PORT` | `8000` | Server port |

## Get a Test Bearer Token (curl)

```bash
curl -X POST http://127.0.0.1:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Response: `{"token":"<YOUR_TOKEN>"}` — usable for both REST and `/mcp`.

## Connecting MCP Clients

### MCP Inspector
```bash
npx @modelcontextprotocol/inspector
```
- Transport: **Streamable HTTP**
- URL: `http://127.0.0.1:8000/mcp` (or `<LIVE_URL>/mcp`)
- Header: `Authorization: Bearer <YOUR_TOKEN>`

### Cursor / Claude Desktop (via `mcp-remote`)
```json
{
  "mcpServers": {
    "twiggy-genie": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://twiggy-genie-90w7.onrender.com/mcp",
        "--header",
        "Authorization: Bearer <YOUR_TOKEN>"
      ]
    }
  }
}
```

## Tests & Evaluations

Run unit tests:
```bash
python -m pytest -v
```

Run end-to-end evals against your running server (requires `LLM_API_KEY` set on the server):
```bash
python evals/run_evals.py --base-url http://127.0.0.1:8000 --limit 40
```

> **Eval Results:** Pending live run with a working `LLM_API_KEY` matching `LLM_BASE_URL` / `LLM_MODEL` (no numbers have been fabricated). After confirming Genie chat responds cleanly, run `evals/run_evals.py` and paste the printed markdown table here.
>
> **Real Failure Found & Fixed:**
> - **Symptom:** Live `POST /api/chat/stream` on Render returned `Genie hit a temporary error: unhandled errors in a TaskGroup (1 sub-exception)`.
> - **Cause:** `anyio` inside `streamable_http_client()` wrapped inner LLM/MCP exceptions inside a `BaseExceptionGroup`, hiding the real error message and bypassing `except RateLimitError`. Also `_call_llm_with_retry()` retried non-transient `401`/`404`/`400` LLM errors.
> - **Fix:** Added `_unwrap_exception()` in [app/agent.py](app/agent.py) to extract the root error out of `BaseExceptionGroup` and stopped retrying non-transient auth/status errors (`AuthenticationError` and non-`429`/`5xx` `APIStatusError`).

## Feature Status
- [x] Auth (bcrypt passwords, SHA-256 hashed random bearer tokens, `POST /api/eval/token`)
- [x] Profile & city-centre defaults (6 cities: Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune)
- [x] Search filters (text/dish, cuisine, veg, max price, min rating, max spice, max ETA via haversine 25 km/h)
- [x] IST open-hours enforcement (including overnight `18:00-02:00`, `ENFORCE_HOURS=true`)
- [x] Single-restaurant, same-city, user-isolated cart + `update_cart_item` (0 removes)
- [x] Official MCP SDK v2 server at `/mcp` (`stateless_http=True`, no 307 redirect, 9 Pydantic tools)
- [x] Code-enforced guardrails (allergens, diets, tightening-only chat constraints, hard budget cap, `R023`/`R041` injection stripping)
- [x] Atomic single-use 5-min confirmation ID + ₹2000 second confirmation (`confirmed_total`)
- [x] Elapsed-time order tracking (`SIM_STEP_SECONDS=30`) & cancel in `PLACED`/`ACCEPTED`
- [x] Genie agent over `/mcp` (`place_order` hidden from LLM, max 8 steps, SSE streaming, retry/backoff)
- [x] Plain HTML/CSS/JS UI (auth, profile, SSE chat, tool trace, cart, Yes/No bar, order stepper, 4 chips)
- [x] Docker + Render + Neon Postgres deployment live at `https://twiggy-genie-90w7.onrender.com`
- [x] Pytest unit suite (9/9 passing) & live REST/MCP smoke test passing
- [ ] Full 40-intent `evals/run_evals.py` table pasted into README (ready to run against live URL)

## AI Usage Log
- Built with Antigravity AI coding assistant for scaffolding, debugging (`mcp` v2 `MCPServer` + 2-tuple client, `pywin32` Linux marker, `TaskGroup` exception unwrapping, deprecated Groq model update to `openai/gpt-oss-120b`), and documentation drafting.
- All business rules, tests, and live Render/Neon/Groq verification were reviewed and tested end-to-end.

## Limitations
- Simulated dataset (120 restaurants, 3000 dishes, 40 intents) generated in `data/` if official hackathon JSON files are not replaced.
- Simulated order status advances based on wall-clock elapsed time rather than real delivery riders.
- In-memory rate-limit retries use simple exponential backoff; heavy concurrent traffic may hit free-tier Groq/Gemini limits.
- Chat-based diet/allergy extraction uses regex/keywords (fast and deterministic, but unusual phrasing may rely on the LLM calling search filters too).
