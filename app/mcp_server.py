"""Official MCP SDK (v2) server mounted at /mcp using Streamable HTTP."""

import json
import os
from contextvars import ContextVar
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from app import commerce
from app.auth import get_user_by_token
from app.db import SessionLocal
from app.guardrails import GuardrailError

# Per-request context populated ONLY by our Bearer-token middleware.
current_user_id: ContextVar[Optional[str]] = ContextVar("current_user_id", default=None)
current_session_diet: ContextVar[Optional[str]] = ContextVar("current_session_diet", default=None)
current_session_allergens: ContextVar[list[str]] = ContextVar("current_session_allergens", default=[])
current_session_budget: ContextVar[Optional[float]] = ContextVar("current_session_budget", default=None)


# ---------- Pydantic Output Schema ----------

class ToolError(BaseModel):
    code: str
    message: str


class ToolResponse(BaseModel):
    ok: bool = True
    data: Optional[dict[str, Any]] = None
    error: Optional[ToolError] = None


# ---------- Pydantic Input Schemas ----------

class SearchRestaurantsInput(BaseModel):
    query: Optional[str] = Field(default=None, description="Dish name, restaurant name, or keyword.")
    cuisine: Optional[str] = Field(default=None, description="Cuisine filter, e.g. North Indian, South Indian, Biryani.")
    veg_only: bool = Field(default=False, description="If true, only show vegetarian dishes.")
    max_price: Optional[float] = Field(default=None, gt=0, description="Maximum dish price in rupees.")
    min_rating: Optional[float] = Field(default=None, ge=0, le=5, description="Minimum restaurant rating (0-5).")
    max_spice: Optional[int] = Field(default=None, ge=1, le=5, description="Maximum spice level (1=mild, 5=very hot).")
    max_eta: Optional[int] = Field(default=None, gt=0, description="Maximum estimated delivery time in minutes.")


class GetMenuInput(BaseModel):
    restaurant_id: str = Field(..., description="Restaurant ID like R001.")
    max_price: Optional[float] = Field(default=None, gt=0, description="Optional max dish price in rupees.")


class AddToCartInput(BaseModel):
    dish_id: str = Field(..., description="Dish ID like D0001.")
    quantity: int = Field(default=1, ge=1, le=20, description="Quantity to add (1-20).")


class UpdateCartItemInput(BaseModel):
    dish_id: str = Field(..., description="Dish ID already in the cart.")
    quantity: int = Field(..., ge=0, le=20, description="New quantity. Use 0 to remove the dish.")


class PlaceOrderInput(BaseModel):
    confirmation_id: str = Field(..., description="Single-use confirmation ID returned by preview_order.")
    confirmed_total: Optional[float] = Field(
        default=None,
        description="Required when order total is above ₹2000; must equal the preview total.",
    )


class OrderIdInput(BaseModel):
    order_id: str = Field(..., description="Order ID like ORD-AB12CD34.")


def _build_transport_security() -> TransportSecuritySettings:
    raw = os.getenv("ALLOWED_HOSTS", "*").strip()
    if not raw or raw == "*":
        # Allows Render/public hostnames without 421 host-header rejections.
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    hosts = [h.strip() for h in raw.split(",") if h.strip()]
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)


mcp = MCPServer(
    name="Twiggy Genie",
    description="Safe, diet-aware food ordering tools for Twiggy Genie.",
    version="1.0.0",
)


def _run_with_user(fn) -> ToolResponse:
    """Resolve authenticated user from ContextVar and execute a commerce function."""
    uid = current_user_id.get()
    if not uid:
        return ToolResponse(ok=False, error=ToolError(code="UNAUTHORIZED", message="Valid Bearer token required."))

    db = SessionLocal()
    try:
        from app.models import User

        user = db.query(User).filter(User.id == uid).first()
        if not user:
            return ToolResponse(ok=False, error=ToolError(code="UNAUTHORIZED", message="User not found for token."))
        data = fn(
            db,
            user,
            current_session_diet.get(),
            current_session_allergens.get(),
            current_session_budget.get(),
        )
        return ToolResponse(ok=True, data=data)
    except GuardrailError as err:
        return ToolResponse(ok=False, error=ToolError(code=err.code, message=err.message))
    except Exception:
        return ToolResponse(
            ok=False,
            error=ToolError(code="INTERNAL_ERROR", message="Something went wrong while running this tool."),
        )
    finally:
        db.close()


@mcp.tool(
    name="search_restaurants",
    description="Search open and closed restaurants and safe dishes in the authenticated user's city. Unsafe diet/allergen dishes are hidden.",
)
def search_restaurants(params: SearchRestaurantsInput) -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.search_restaurants(
            db=db,
            user=user,
            query=params.query,
            cuisine=params.cuisine,
            veg_only=params.veg_only,
            max_price=params.max_price,
            min_rating=params.min_rating,
            max_spice=params.max_spice,
            max_eta=params.max_eta,
            session_diet=sd,
            session_allergens=sa,
            budget_cap=sb,
        )
    )


@mcp.tool(
    name="get_menu",
    description="Get the safe menu for a restaurant in the user's city. Hides unsafe diet/allergen dishes and never returns untrusted descriptions.",
)
def get_menu(params: GetMenuInput) -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.get_menu(
            db=db,
            user=user,
            restaurant_id=params.restaurant_id,
            session_diet=sd,
            session_allergens=sa,
            max_price=params.max_price if params.max_price is not None else sb,
        )
    )


@mcp.tool(
    name="add_to_cart",
    description="Add a dish to the user's cart. Enforces open hours, single restaurant, city, diet, allergen, and budget cap rules.",
)
def add_to_cart(params: AddToCartInput) -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.add_to_cart(
            db=db,
            user=user,
            dish_id=params.dish_id,
            quantity=params.quantity,
            session_diet=sd,
            session_allergens=sa,
            budget_cap=sb,
        )
    )


@mcp.tool(
    name="update_cart_item",
    description="Change the quantity of a dish in the user's cart. Set quantity=0 to remove it (useful for edits and swaps).",
)
def update_cart_item(params: UpdateCartItemInput) -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.update_cart_item(
            db=db,
            user=user,
            dish_id=params.dish_id,
            quantity=params.quantity,
            session_diet=sd,
            session_allergens=sa,
            budget_cap=sb,
        )
    )


@mcp.tool(
    name="view_cart",
    description="View the authenticated user's current cart items, total, and any budget warnings.",
)
def view_cart() -> ToolResponse:
    return _run_with_user(lambda db, user, sd, sa, sb: commerce.view_cart(db=db, user=user, budget_cap=sb))


@mcp.tool(
    name="preview_order",
    description="Validate the cart and create a single-use 5-minute confirmation_id. Required before place_order.",
)
def preview_order() -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.preview_order(
            db=db,
            user=user,
            session_diet=sd,
            session_allergens=sa,
            budget_cap=sb,
        )
    )


@mcp.tool(
    name="place_order",
    description="Place an order using a valid confirmation_id from preview_order. Totals above ₹2000 also require confirmed_total.",
)
def place_order(params: PlaceOrderInput) -> ToolResponse:
    return _run_with_user(
        lambda db, user, sd, sa, sb: commerce.place_order(
            db=db,
            user=user,
            confirmation_id=params.confirmation_id,
            confirmed_total=params.confirmed_total,
            session_diet=sd,
            session_allergens=sa,
            budget_cap=sb,
        )
    )


@mcp.tool(
    name="track_order",
    description="Track the live status of one of the authenticated user's orders.",
)
def track_order(params: OrderIdInput) -> ToolResponse:
    return _run_with_user(lambda db, user, sd, sa, sb: commerce.track_order(db=db, user=user, order_id=params.order_id))


@mcp.tool(
    name="cancel_order",
    description="Cancel an order belonging to the user. Allowed only while status is PLACED or ACCEPTED.",
)
def cancel_order(params: OrderIdInput) -> ToolResponse:
    return _run_with_user(lambda db, user, sd, sa, sb: commerce.cancel_order(db=db, user=user, order_id=params.order_id))


# Build the stateless Streamable HTTP Starlette app once so lifespan can start mcp.session_manager.
_mcp_starlette = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    transport_security=_build_transport_security(),
)
_raw_mcp_app = next(r.app for r in _mcp_starlette.routes if getattr(r, "path", None) == "/mcp")


class _AuthenticatedMCPApp:
    """ASGI app wrapper (so Starlette Route treats it as raw ASGI, not f(request))."""

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await _raw_mcp_app(scope, receive, send)
            return

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        auth_header = headers.get("authorization", "")
        raw_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None

        db = SessionLocal()
        try:
            user = get_user_by_token(db, raw_token)
        finally:
            db.close()

        if not user:
            resp = JSONResponse(
                status_code=401,
                content={"code": "UNAUTHORIZED", "message": "Valid Authorization: Bearer <token> header required."},
            )
            await resp(scope, receive, send)
            return

        # Optional tightening-only session headers passed by Genie agent.
        s_diet = headers.get("x-genie-diet") or None
        s_allergens_raw = headers.get("x-genie-allergens") or ""
        try:
            s_allergens = json.loads(s_allergens_raw) if s_allergens_raw else []
            if not isinstance(s_allergens, list):
                s_allergens = []
        except json.JSONDecodeError:
            s_allergens = []

        s_budget_raw = headers.get("x-genie-budget") or ""
        try:
            s_budget = float(s_budget_raw) if s_budget_raw else None
        except ValueError:
            s_budget = None

        t_uid = current_user_id.set(user.id)
        t_diet = current_session_diet.set(s_diet)
        t_alg = current_session_allergens.set(s_allergens)
        t_bud = current_session_budget.set(s_budget)
        try:
            await _raw_mcp_app(scope, receive, send)
        finally:
            current_user_id.reset(t_uid)
            current_session_diet.reset(t_diet)
            current_session_allergens.reset(t_alg)
            current_session_budget.reset(t_bud)


mcp_authenticated_endpoint = _AuthenticatedMCPApp()
