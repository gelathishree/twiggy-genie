# Twiggy Genie — Architecture

## System Diagram

```mermaid
flowchart LR
    UI["Web UI (static/index.html, app.js)"] -->|"REST + SSE /api/chat/stream"| API["FastAPI (app/main.py)"]
    MCPClient["External MCP Client (Inspector / Cursor / Claude)"] -->|"Streamable HTTP /mcp + Bearer"| MCP["MCP Server (app/mcp_server.py)"]
    API --> Agent["Genie Agent (app/agent.py)"]
    Agent -->|"MCP ClientSession /mcp"| MCP
    Agent -->|"OpenAI-compatible API (no place_order tool)"| LLM["Groq / Gemini LLM"]
    API --> Commerce["Commerce (app/commerce.py)"]
    MCP --> Commerce
    Commerce --> Guardrails["Guardrails (app/guardrails.py)"]
    Commerce --> DB[("SQLAlchemy: SQLite / Neon Postgres")]
    API --> Auth["Auth (app/auth.py)"]
    Auth --> DB
```

## Data Model (`app/models.py`)

| Table | Key Columns | Purpose |
|---|---|---|
| `users` | `id` (PK), `email` (unique), `name`, `password_hash` (bcrypt), `address_text`, `lat`, `lng`, `city`, `diet`, `allergens` (JSON), `default_budget` | User accounts, delivery coords, diet/allergen profile |
| `auth_tokens` | `id` (PK), `token_hash` (SHA-256, unique), `user_id` (FK → `users`) | Hashed random bearer tokens for REST & `/mcp` |
| `restaurants` | `id` (`R001`..`R120`, PK), `name`, `city`, `cuisine`, `description` (never exposed), `lat`, `lng`, `rating`, `open_hours`, `is_open`, `price_band` | Seeded restaurant catalogue across 6 cities |
| `dishes` | `id` (`D0001`..`D3000`, PK), `restaurant_id` (FK → `restaurants`), `name`, `veg_type`, `jain_friendly`, `spice_level`, `allergens` (JSON), `price`, `prep_minutes`, `rating` | Seeded menu items with safety metadata |
| `cart_items` | `id` (PK), `user_id` (FK), `dish_id` (FK), `quantity` (`UNIQUE(user_id, dish_id)`) | Per-user single-restaurant cart |
| `confirmations` | `id` (`cfm_...`, PK), `user_id` (FK), `cart_hash` (SHA-256), `total`, `requires_extra_confirmation`, `expires_at`, `used` | Single-use 5-min order preview tokens |
| `orders` | `id` (`ORD-...`, PK), `user_id` (FK), `restaurant_id`, `restaurant_name`, `items` (JSON snapshot), `total`, `placed_at`, `cancelled`, `cancelled_at` | Placed orders; live status derived from `placed_at` |
| `chat_states` | `user_id` (PK, FK), `history` (JSON), `session_diet`, `session_allergens` (JSON), `session_budget`, `pending_confirmation_id`, `pending_total`, `pending_requires_extra`, `pending_extra_asked` | Per-user Genie memory, tightening-only rules & pending preview |

## Key Design Decisions

### 1. Why the confirmation ID lives in code (not in the prompt)
An LLM can hallucinate, be tricked by prompt injection, or misread a user message. Because `preview_order` writes a random single-use `Confirmation` row (`user_id`, `cart_hash`, `total`, `expires_at = +5 min`, `used = False`) and `place_order` validates it atomically with:
```sql
UPDATE confirmations SET used = true
WHERE id = :id AND user_id = :uid AND used = false
```
no race condition, stale cart, expired token, or other user can place an order. For totals above ₹2000, `place_order` also requires `confirmed_total == total` in code.

### 2. How ask-vs-act works
- The Genie LLM receives every MCP tool **except `place_order`**.
- When a user request is clear (e.g. `"chicken biryani for two"`), Genie acts directly: searches, adds quantity 2, calls `preview_order`, and asks the user to confirm.
- When a request is vague (`"something nice"`) or refers to nothing (`"make it two"` with an empty cart), Genie asks **one** short clarifying question.
- Server code tracks `pending_confirmation_id` in `ChatState`. Only when the user's next message matches an affirmative (`yes`, `confirm`, `haan`, `kar do`) does the **server** invoke `place_order` over MCP. For totals above ₹2000, it asks a second time with the exact total before placing.
- Any rejection (`no`, `cancel`, `nahi`) or edit discards the pending preview immediately.

### 3. Prompt-injection defence
1. **Untrusted text stripped at the boundary:** `sanitize_restaurant()` in `app/guardrails.py` omits `description` completely. It never leaves the database via REST, MCP, or LLM context.
2. **No privileged tools:** There is no tool to update a user's delivery address, and `place_order` is withheld from the LLM.
3. **Rule enforcement in code:** Even if an LLM tried to add a peanut dish or order from a closed restaurant, `add_to_cart`, `preview_order`, and `place_order` all re-run `guardrails.py`.
4. **Tightening-only chat constraints:** `effective_diet()` takes the higher strictness rank, and `effective_allergens()` unions profile and chat sets.

### 4. Trade-offs
- **Stateless MCP (`stateless_http=True`) + Bearer token per request:** Works cleanly behind Render proxies and horizontal scaling without sticky sessions, at the cost of re-initializing the MCP session per HTTP call.
- **Elapsed-time order status:** `PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED` requires zero background worker processes and survives restarts, at the cost of being deterministic rather than event-driven.
- **SHA-256 on random 256-bit bearer tokens vs bcrypt on passwords:** Passwords need slow bcrypt because humans pick weak passwords. High-entropy CSPRNG tokens can use SHA-256 for fast indexed lookup without sacrificing security.
- **Plain HTML/CSS/JS UI:** Zero build step and easy to explain line by line in a student walkthrough.
