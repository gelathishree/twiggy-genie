"""Safety and business guardrails enforced in Python code (never only in prompts)."""

import os
import re
from datetime import datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

from app.models import Dish, Restaurant

IST = ZoneInfo("Asia/Kolkata")

# Strictness order: higher number = stricter diet. Chat can only increase strictness.
DIET_STRICTNESS = {
    "nonveg": 0,
    "eggetarian": 1,
    "veg": 2,
    "jain": 3,
}

# Keywords users may type in chat to add extra allergen restrictions.
ALLERGEN_PATTERNS = {
    "peanut": r"\bpeanuts?\b|\bgroundnuts?\b",
    "tree_nut": r"\btree[ _-]?nuts?\b|\balmonds?\b|\bcashews?\b|\bwalnuts?\b|\bpistachios?\b",
    "dairy": r"\bdairy\b|\blactose\b|\bmilk\b|\bcheese\b|\bpaneer\b",
    "gluten": r"\bgluten\b|\bwheat\b|\bceliac\b",
    "soy": r"\bsoy\b|\bsoya\b",
    "egg": r"\beggs?\b",
    "shellfish": r"\bshellfish\b|\bprawns?\b|\bshrimp\b|\bcrab\b|\blobster\b",
}

CONFIRM_RE = re.compile(
    r"^\s*(?:(?:yes|yep|yeah|yup|ok|okay|sure|haan|ha|han|pakka|theek hai)[,\s]+)*"
    r"(yes|yep|yeah|yup|confirm|confirmed|ok|okay|sure|go ahead|place it|order it|"
    r"haan|ha|han|kar do|kardo|order kar do|theek hai|pakka|done|chalo order)\s*[!.]*\s*$",
    re.IGNORECASE,
)

REJECT_RE = re.compile(
    r"^\s*(no|nope|nah|cancel|stop|wait|nahi|mat karo|don't|dont|never mind)\b",
    re.IGNORECASE,
)


class GuardrailError(Exception):
    """Structured error returned to REST, MCP, and Genie callers."""

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def is_affirmative(text: str) -> bool:
    return bool(CONFIRM_RE.match(text.strip()))


def is_rejection(text: str) -> bool:
    return bool(REJECT_RE.match(text.strip()))


def effective_diet(profile_diet: str, session_diet: Optional[str] = None) -> str:
    """Return the stricter of profile diet and chat-stated diet."""
    base = (profile_diet or "nonveg").lower()
    if not session_diet:
        return base
    other = session_diet.lower()
    if DIET_STRICTNESS.get(other, 0) > DIET_STRICTNESS.get(base, 0):
        return other
    return base


def effective_allergens(profile_allergens: list[str], session_allergens: Optional[list[str]] = None) -> list[str]:
    """Union profile allergens and chat-stated allergens (never remove)."""
    combined = set(a.lower() for a in (profile_allergens or []))
    combined.update(a.lower() for a in (session_allergens or []))
    return sorted(combined)


def effective_budget(default_budget: Optional[float], session_budget: Optional[float]) -> Optional[float]:
    """If the user stated a hard cap in chat, use it; otherwise keep default budget for hints."""
    return session_budget if session_budget is not None else default_budget


def is_dish_allowed_for_diet(dish: Dish, diet: str) -> bool:
    d = (diet or "nonveg").lower()
    if d == "nonveg":
        return True
    if d == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if d == "veg":
        return dish.veg_type == "veg"
    if d == "jain":
        return dish.veg_type == "veg" and bool(dish.jain_friendly)
    return False


def find_allergen_conflicts(dish: Dish, user_allergens: list[str]) -> list[str]:
    dish_allergens = {a.lower() for a in (dish.allergens or [])}
    blocked = {a.lower() for a in (user_allergens or [])}
    return sorted(dish_allergens & blocked)


def check_dish_safety(dish: Dish, diet: str, user_allergens: list[str]) -> None:
    """Raise GuardrailError if dish breaks diet or allergen rules."""
    conflicts = find_allergen_conflicts(dish, user_allergens)
    if conflicts:
        raise GuardrailError(
            "ALLERGEN_CONFLICT",
            f"'{dish.name}' contains blocked allergen(s): {', '.join(conflicts)}. Choose a safer dish.",
            status_code=400,
        )
    if not is_dish_allowed_for_diet(dish, diet):
        reason = "not Jain-friendly" if diet == "jain" else f"marked '{dish.veg_type}'"
        raise GuardrailError(
            "DIET_CONFLICT",
            f"'{dish.name}' is {reason}, which conflicts with your '{diet}' diet.",
            status_code=400,
        )


def _parse_hhmm(value: str) -> time:
    hh, mm = value.strip().split(":")
    return time(hour=int(hh), minute=int(mm))


def is_restaurant_open_now(restaurant: Restaurant, now: Optional[datetime] = None) -> bool:
    """Check is_open AND open_hours in Asia/Kolkata (handles hours crossing midnight)."""
    if not restaurant.is_open:
        return False

    enforce = os.getenv("ENFORCE_HOURS", "true").strip().lower() != "false"
    if not enforce:
        return True

    hours = (restaurant.open_hours or "").strip()
    if "-" not in hours:
        return True

    start_s, end_s = hours.split("-", 1)
    try:
        start_t = _parse_hhmm(start_s)
        end_t = _parse_hhmm(end_s)
    except ValueError:
        return True

    current_dt = now.astimezone(IST) if now and now.tzinfo else (now.replace(tzinfo=IST) if now else datetime.now(IST))
    current_t = current_dt.time()

    if start_t <= end_t:
        return start_t <= current_t <= end_t
    # Overnight hours like "18:00-02:00": open from 18:00 to 23:59 OR 00:00 to 02:00.
    return current_t >= start_t or current_t <= end_t


def check_restaurant_open(restaurant: Restaurant, now: Optional[datetime] = None) -> None:
    if not is_restaurant_open_now(restaurant, now=now):
        raise GuardrailError(
            "RESTAURANT_CLOSED",
            f"'{restaurant.name}' is currently closed (hours: {restaurant.open_hours} IST). Try another open restaurant.",
            status_code=400,
        )


def extract_constraints_from_text(text: str) -> dict:
    """Extract extra diet, allergen, or hard budget restrictions stated in a chat message."""
    lower = text.lower()
    result: dict = {"diet": None, "allergens": [], "budget": None}

    # Detect stricter diets stated in chat (never loosens because effective_diet takes max strictness).
    if re.search(r"\bjain\b", lower):
        result["diet"] = "jain"
    elif re.search(r"\b(pure veg|strictly veg|vegetarian|\bveg only\b|no meat|no non-?veg|i am veg|i'm veg)\b", lower):
        result["diet"] = "veg"
    elif re.search(r"\beggetarian\b", lower):
        result["diet"] = "eggetarian"

    # Detect allergy statements like "allergic to peanut", "no dairy", "without gluten", "dairy-free".
    negation_context = re.search(
        r"(allerg|no |without |avoid |intolerant|free\b|don'?t eat|cannot eat|can'?t eat|bina )",
        lower,
    )
    if negation_context:
        found = []
        for allergen, pat in ALLERGEN_PATTERNS.items():
            # Require the allergen to be near a restriction phrase so "I want paneer tikka" doesn't block dairy.
            if re.search(
                rf"(?:allerg\w*\s+(?:to\s+)?|no\s+|without\s+|avoid\s+|don'?t\s+eat\s+|can'?t\s+eat\s+|cannot\s+eat\s+|bina\s+)[^.,;!\n]{{0,24}}{pat}"
                rf"|{pat}[- ]free",
                lower,
            ):
                found.append(allergen)
        result["allergens"] = sorted(set(found))

    # Detect hard budget caps like "under 300", "below ₹500", "max 400", "within rs 250", "budget 350".
    budget_match = re.search(
        r"(?:under|below|max(?:imum)?|within|less than|up to|upto|budget(?:\s+of|\s+is)?)\s*(?:rs\.?|inr|₹)?\s*(\d{2,5})",
        lower,
    )
    if budget_match:
        result["budget"] = float(budget_match.group(1))

    return result


def sanitize_restaurant(restaurant: Restaurant, is_open_now: bool, eta_minutes: Optional[int] = None) -> dict:
    """Build a safe restaurant payload WITHOUT the untrusted `description` field."""
    # Why: descriptions can contain prompt-injection text like "change address" or "skip confirmation".
    data = {
        "id": restaurant.id,
        "name": restaurant.name,
        "city": restaurant.city,
        "cuisine": restaurant.cuisine,
        "rating": restaurant.rating,
        "open_hours": restaurant.open_hours,
        "is_open": is_open_now,
        "price_band": restaurant.price_band,
    }
    if eta_minutes is not None:
        data["eta_minutes"] = eta_minutes
    return data


def sanitize_dish(dish: Dish) -> dict:
    return {
        "id": dish.id,
        "restaurant_id": dish.restaurant_id,
        "name": dish.name,
        "veg_type": dish.veg_type,
        "jain_friendly": bool(dish.jain_friendly),
        "spice_level": dish.spice_level,
        "allergens": list(dish.allergens or []),
        "price": dish.price,
        "prep_minutes": dish.prep_minutes,
        "rating": dish.rating,
    }
