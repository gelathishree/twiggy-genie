"""SQLAlchemy ORM models for Twiggy Genie."""

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)

from app.db import Base


def utcnow() -> datetime:
    # Store naive UTC timestamps so SQLite and Postgres behave identically.
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True)
    email = Column(String(255), unique=True, index=True, nullable=True)
    name = Column(String(120), nullable=False, default="Foodie")
    password_hash = Column(String(255), nullable=False)
    address_text = Column(String(300), nullable=False)
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)
    city = Column(String(64), nullable=False, index=True)
    diet = Column(String(32), nullable=False, default="nonveg")  # veg | jain | eggetarian | nonveg
    allergens = Column(JSON, nullable=False, default=list)
    default_budget = Column(Float, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class AuthToken(Base):
    __tablename__ = "auth_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # SHA-256 hash of a random 32-byte bearer token (never store raw tokens).
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class Restaurant(Base):
    __tablename__ = "restaurants"

    id = Column(String(16), primary_key=True)  # R001..R120
    name = Column(String(200), nullable=False)
    city = Column(String(64), nullable=False, index=True)
    cuisine = Column(String(120), nullable=False, index=True)
    # Stored only for dataset fidelity; NEVER returned by tools or sent to any LLM.
    description = Column(Text, nullable=False, default="")
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)
    rating = Column(Float, nullable=False)
    open_hours = Column(String(32), nullable=False)  # e.g. "10:00-23:00" or "18:00-02:00"
    is_open = Column(Boolean, nullable=False, default=True)
    price_band = Column(String(16), nullable=False, default="$$")


class Dish(Base):
    __tablename__ = "dishes"

    id = Column(String(16), primary_key=True)  # D0001..
    restaurant_id = Column(String(16), ForeignKey("restaurants.id"), nullable=False, index=True)
    name = Column(String(200), nullable=False, index=True)
    veg_type = Column(String(16), nullable=False)  # veg | egg | nonveg
    jain_friendly = Column(Boolean, nullable=False, default=False)
    spice_level = Column(Integer, nullable=False)  # 1..5
    allergens = Column(JSON, nullable=False, default=list)
    price = Column(Float, nullable=False)
    prep_minutes = Column(Integer, nullable=False)
    rating = Column(Float, nullable=False)


class CartItem(Base):
    __tablename__ = "cart_items"
    __table_args__ = (UniqueConstraint("user_id", "dish_id", name="uq_user_dish"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    dish_id = Column(String(16), ForeignKey("dishes.id"), nullable=False)
    quantity = Column(Integer, nullable=False)


class Confirmation(Base):
    __tablename__ = "confirmations"

    id = Column(String(48), primary_key=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    cart_hash = Column(String(64), nullable=False)
    total = Column(Float, nullable=False)
    requires_extra_confirmation = Column(Boolean, nullable=False, default=False)
    expires_at = Column(DateTime, nullable=False)
    used = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class Order(Base):
    __tablename__ = "orders"

    id = Column(String(32), primary_key=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    restaurant_id = Column(String(16), ForeignKey("restaurants.id"), nullable=False)
    restaurant_name = Column(String(200), nullable=False)
    items = Column(JSON, nullable=False)  # snapshot of [{dish_id, name, qty, unit_price, line_total}]
    total = Column(Float, nullable=False)
    placed_at = Column(DateTime, nullable=False, default=utcnow)
    cancelled = Column(Boolean, nullable=False, default=False)
    cancelled_at = Column(DateTime, nullable=True)


class ChatState(Base):
    __tablename__ = "chat_states"

    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    history = Column(JSON, nullable=False, default=list)
    # Chat-stated restrictions can only tighten profile rules, never loosen them.
    session_diet = Column(String(32), nullable=True)
    session_allergens = Column(JSON, nullable=False, default=list)
    session_budget = Column(Float, nullable=True)
    pending_confirmation_id = Column(String(48), nullable=True)
    pending_total = Column(Float, nullable=True)
    pending_requires_extra = Column(Boolean, nullable=False, default=False)
    pending_extra_asked = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
