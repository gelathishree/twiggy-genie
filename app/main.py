"""FastAPI entrypoint serving REST API, MCP (/mcp), and static UI."""

import contextlib
import uuid
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.routing import Route

load_dotenv()

from app import agent, commerce, db as app_db  # noqa: E402
from app.auth import (  # noqa: E402
    CITY_CENTERS,
    create_bearer_token,
    create_eval_user_and_token,
    extract_bearer_token,
    get_current_user,
    hash_password,
    normalize_allergens,
    normalize_city,
    normalize_diet,
    verify_password,
)
from app.guardrails import GuardrailError  # noqa: E402
from app.mcp_server import mcp, mcp_authenticated_endpoint  # noqa: E402
from app.models import User  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    app_db.init_db()
    # Run the official MCP SDK session manager inside FastAPI's lifespan.
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)

# Allow browser-based tools (like MCP Inspector) to call /mcp and /api/* across origins.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)

# Mount /mcp directly as a Starlette Route so /mcp works with NO 307 trailing-slash redirect.
app.router.routes.append(
    Route("/mcp", endpoint=mcp_authenticated_endpoint, methods=["GET", "POST", "DELETE", "OPTIONS"])
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _handle_error(err: GuardrailError) -> HTTPException:
    return HTTPException(status_code=err.status_code, detail={"code": err.code, "message": err.message})


def _serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "address_text": user.address_text,
        "lat": user.lat,
        "lng": user.lng,
        "city": user.city,
        "diet": user.diet,
        "allergens": list(user.allergens or []),
        "default_budget": user.default_budget,
    }


# ---------- Request Models ----------

class SignupRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    city: str = "Bengaluru"
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    default_budget: Optional[float] = Field(default=None, gt=0)


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    address_text: str = Field(..., min_length=1, max_length=300)
    lat: float
    lng: float
    city: str
    diet: str
    allergens: list[str] = Field(default_factory=list)
    default_budget: Optional[float] = Field(default=None, gt=0)


class EvalTokenRequest(BaseModel):
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: Optional[float] = Field(default=None, gt=0)


class CartAddRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)


class CartUpdateRequest(BaseModel):
    quantity: int = Field(..., ge=0, le=20)


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    confirmed_total: Optional[float] = None


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)


# ---------- UI & Health ----------

@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health():
    return {"status": "ok", "cities": list(CITY_CENTERS.keys())}


# ---------- Auth & Profile ----------

@app.post("/api/auth/signup")
def signup(body: SignupRequest, db: Session = Depends(app_db.get_db)):
    email = body.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=400, detail={"code": "EMAIL_EXISTS", "message": "Email already registered."})

    try:
        city = normalize_city(body.city)
        diet = normalize_diet(body.diet)
        allergens = normalize_allergens(body.allergens)
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"code": "INVALID_INPUT", "message": str(err)})

    center = CITY_CENTERS[city]
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        name=body.name.strip(),
        password_hash=hash_password(body.password),
        address_text=center["text"],
        lat=center["lat"],
        lng=center["lng"],
        city=city,
        diet=diet,
        allergens=allergens,
        default_budget=body.default_budget,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_bearer_token(db, user.id)
    return {"token": token, "user": _serialize_user(user)}


@app.post("/api/auth/login")
def login(body: LoginRequest, db: Session = Depends(app_db.get_db)):
    user = db.query(User).filter(User.email == body.email.strip().lower()).first()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "Incorrect email or password."},
        )
    token = create_bearer_token(db, user.id)
    return {"token": token, "user": _serialize_user(user)}


@app.post("/api/eval/token")
def eval_token(body: EvalTokenRequest, db: Session = Depends(app_db.get_db)):
    """Create a fresh eval user with city-centre address and return a Bearer token usable on REST & MCP."""
    try:
        _, token = create_eval_user_and_token(
            db,
            diet=body.diet,
            allergens=body.allergens,
            city=body.city,
            budget=body.budget,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"code": "INVALID_INPUT", "message": str(err)})
    return {"token": token}


@app.get("/api/profile")
def get_profile(user: User = Depends(get_current_user)):
    return _serialize_user(user)


@app.put("/api/profile")
def update_profile(
    body: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        user.city = normalize_city(body.city)
        user.diet = normalize_diet(body.diet)
        user.allergens = normalize_allergens(body.allergens)
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"code": "INVALID_INPUT", "message": str(err)})

    user.address_text = body.address_text.strip()
    user.lat = body.lat
    user.lng = body.lng
    user.default_budget = body.default_budget
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


# ---------- Commerce REST Routes ----------

@app.get("/api/restaurants")
def api_search_restaurants(
    query: Optional[str] = Query(default=None),
    cuisine: Optional[str] = Query(default=None),
    veg_only: bool = Query(default=False),
    max_price: Optional[float] = Query(default=None),
    min_rating: Optional[float] = Query(default=None),
    max_spice: Optional[int] = Query(default=None),
    max_eta: Optional[int] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    return commerce.search_restaurants(
        db=db,
        user=user,
        query=query,
        cuisine=cuisine,
        veg_only=veg_only,
        max_price=max_price,
        min_rating=min_rating,
        max_spice=max_spice,
        max_eta=max_eta,
    )


@app.get("/api/restaurants/{restaurant_id}/menu")
def api_get_menu(
    restaurant_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.get_menu(db=db, user=user, restaurant_id=restaurant_id)
    except GuardrailError as err:
        raise _handle_error(err)


@app.get("/api/cart")
def api_view_cart(user: User = Depends(get_current_user), db: Session = Depends(app_db.get_db)):
    return commerce.view_cart(db=db, user=user)


@app.post("/api/cart")
def api_add_to_cart(
    body: CartAddRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.add_to_cart(db=db, user=user, dish_id=body.dish_id, quantity=body.quantity)
    except GuardrailError as err:
        raise _handle_error(err)


@app.put("/api/cart/{dish_id}")
def api_update_cart(
    dish_id: str,
    body: CartUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.update_cart_item(db=db, user=user, dish_id=dish_id, quantity=body.quantity)
    except GuardrailError as err:
        raise _handle_error(err)


@app.delete("/api/cart")
def api_clear_cart(user: User = Depends(get_current_user), db: Session = Depends(app_db.get_db)):
    return commerce.clear_cart(db=db, user=user)


@app.post("/api/orders/preview")
def api_preview_order(user: User = Depends(get_current_user), db: Session = Depends(app_db.get_db)):
    try:
        return commerce.preview_order(db=db, user=user)
    except GuardrailError as err:
        raise _handle_error(err)


@app.post("/api/orders")
def api_place_order(
    body: PlaceOrderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.place_order(
            db=db,
            user=user,
            confirmation_id=body.confirmation_id,
            confirmed_total=body.confirmed_total,
        )
    except GuardrailError as err:
        raise _handle_error(err)


@app.get("/api/orders")
def api_list_orders(user: User = Depends(get_current_user), db: Session = Depends(app_db.get_db)):
    return {"orders": commerce.list_orders(db=db, user=user)}


@app.get("/api/orders/{order_id}")
def api_track_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.track_order(db=db, user=user, order_id=order_id)
    except GuardrailError as err:
        raise _handle_error(err)


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    try:
        return commerce.cancel_order(db=db, user=user, order_id=order_id)
    except GuardrailError as err:
        raise _handle_error(err)


# ---------- Genie Chat (SSE) ----------

@app.post("/api/chat/stream")
async def api_chat_stream(
    body: ChatRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(app_db.get_db),
):
    raw_token = extract_bearer_token(request) or ""
    return StreamingResponse(
        agent.stream_genie_turn(db=db, user=user, user_token=raw_token, user_message=body.message),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chat/reset")
def api_chat_reset(user: User = Depends(get_current_user), db: Session = Depends(app_db.get_db)):
    agent.reset_chat_state(db, user.id)
    return {"ok": True}
