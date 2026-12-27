"""Database setup and one-time dataset seeding."""

import json
import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker


def _normalize_database_url(raw_url: str) -> str:
    # Neon and some hosts give postgres:// or postgresql://; SQLAlchemy + psycopg v3 wants postgresql+psycopg://
    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgresql://") and "+psycopg" not in raw_url:
        return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return raw_url


DATABASE_URL = _normalize_database_url(os.getenv("DATABASE_URL", "sqlite:///./twiggy.db"))

# SQLite needs check_same_thread=False when FastAPI handles requests across threads.
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

# pool_pre_ping=True avoids stale-connection errors after Neon Postgres wakes from idle.
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
Base = declarative_base()

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def get_db():
    """FastAPI dependency that yields a DB session and always closes it."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create tables if missing and seed restaurants/dishes from ./data if empty."""
    from app.models import Dish, Restaurant  # local import avoids circular dependency

    Base.metadata.create_all(bind=engine)

    db = SessionLocal()
    try:
        has_restaurants = db.query(Restaurant).first() is not None
        if not has_restaurants:
            rest_path = DATA_DIR / "restaurants.json"
            if rest_path.exists():
                restaurants = json.loads(rest_path.read_text(encoding="utf-8"))
                for r in restaurants:
                    db.add(
                        Restaurant(
                            id=r["id"],
                            name=r["name"],
                            city=r["city"],
                            cuisine=r["cuisine"],
                            description=r.get("description", ""),
                            lat=float(r["lat"]),
                            lng=float(r["lng"]),
                            rating=float(r["rating"]),
                            open_hours=r["open_hours"],
                            is_open=bool(r["is_open"]),
                            price_band=r.get("price_band", "$$"),
                        )
                    )
                db.commit()

        has_dishes = db.query(Dish).first() is not None
        if not has_dishes:
            dish_path = DATA_DIR / "dishes.json"
            if dish_path.exists():
                dishes = json.loads(dish_path.read_text(encoding="utf-8"))
                batch = []
                for d in dishes:
                    batch.append(
                        Dish(
                            id=d["id"],
                            restaurant_id=d["restaurant_id"],
                            name=d["name"],
                            veg_type=d["veg_type"],
                            jain_friendly=bool(d.get("jain_friendly", False)),
                            spice_level=int(d["spice_level"]),
                            allergens=list(d.get("allergens", [])),
                            price=float(d["price"]),
                            prep_minutes=int(d["prep_minutes"]),
                            rating=float(d["rating"]),
                        )
                    )
                db.bulk_save_objects(batch)
                db.commit()
    finally:
        db.close()
