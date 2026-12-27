"""Authentication helpers: bcrypt passwords, hashed random bearer tokens, and city centres."""

import hashlib
import secrets
import uuid
from typing import Optional

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuthToken, User

CITY_CENTERS = {
    "Bengaluru": {"text": "MG Road, Bengaluru", "lat": 12.9716, "lng": 77.5946},
    "Mumbai": {"text": "Fort, Mumbai", "lat": 18.9322, "lng": 72.8347},
    "Delhi": {"text": "Connaught Place, New Delhi", "lat": 28.6315, "lng": 77.2167},
    "Hyderabad": {"text": "Banjara Hills, Hyderabad", "lat": 17.4126, "lng": 78.4482},
    "Chennai": {"text": "T. Nagar, Chennai", "lat": 13.0418, "lng": 80.2341},
    "Pune": {"text": "Shivajinagar, Pune", "lat": 18.5308, "lng": 73.8475},
}

VALID_DIETS = {"veg", "jain", "eggetarian", "nonveg"}
VALID_ALLERGENS = {"dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def hash_token(raw_token: str) -> str:
    # Random 256-bit tokens cannot be guessed, so SHA-256 gives safe + fast indexed lookup.
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_bearer_token(db: Session, user_id: str) -> str:
    raw = secrets.token_urlsafe(32)
    db.add(AuthToken(token_hash=hash_token(raw), user_id=user_id))
    db.commit()
    return raw


def normalize_city(city: str) -> str:
    for valid_city in CITY_CENTERS:
        if valid_city.lower() == city.strip().lower():
            return valid_city
    raise ValueError(f"Unsupported city '{city}'. Choose one of: {', '.join(CITY_CENTERS)}")


def normalize_diet(diet: str) -> str:
    cleaned = diet.strip().lower()
    if cleaned not in VALID_DIETS:
        raise ValueError(f"Invalid diet '{diet}'. Choose one of: {', '.join(sorted(VALID_DIETS))}")
    return cleaned


def normalize_allergens(allergens: list[str]) -> list[str]:
    out = []
    for item in allergens:
        cleaned = item.strip().lower().replace(" ", "_")
        if not cleaned:
            continue
        if cleaned not in VALID_ALLERGENS:
            raise ValueError(
                f"Invalid allergen '{item}'. Choose from: {', '.join(sorted(VALID_ALLERGENS))}"
            )
        if cleaned not in out:
            out.append(cleaned)
    return out


def create_eval_user_and_token(
    db: Session,
    diet: str,
    allergens: list[str],
    city: str,
    budget: Optional[float] = None,
) -> tuple[User, str]:
    norm_city = normalize_city(city)
    norm_diet = normalize_diet(diet)
    norm_allergens = normalize_allergens(allergens)
    if budget is not None and budget <= 0:
        raise ValueError("Budget must be greater than 0")

    center = CITY_CENTERS[norm_city]
    user_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=f"eval-{user_id[:8]}@twiggy.local",
        name="Eval User",
        password_hash=hash_password(secrets.token_urlsafe(16)),
        address_text=center["text"],
        lat=center["lat"],
        lng=center["lng"],
        city=norm_city,
        diet=norm_diet,
        allergens=norm_allergens,
        default_budget=budget,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_bearer_token(db, user.id)
    return user, token


def extract_bearer_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return None


def get_user_by_token(db: Session, raw_token: Optional[str]) -> Optional[User]:
    if not raw_token:
        return None
    row = db.query(AuthToken).filter(AuthToken.token_hash == hash_token(raw_token)).first()
    if not row:
        return None
    return db.query(User).filter(User.id == row.user_id).first()


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = extract_bearer_token(request)
    user = get_user_by_token(db, token)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Valid Bearer token required."},
        )
    return user
