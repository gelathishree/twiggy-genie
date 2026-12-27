"""All Twiggy Genie commerce logic. REST, MCP, and Genie all call these functions."""

import hashlib
import math
import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.guardrails import (
    GuardrailError,
    check_dish_safety,
    check_restaurant_open,
    effective_allergens,
    effective_diet,
    find_allergen_conflicts,
    is_dish_allowed_for_diet,
    is_restaurant_open_now,
    sanitize_dish,
    sanitize_restaurant,
)
from app.models import CartItem, Confirmation, Dish, Order, Restaurant, User, utcnow

ORDER_STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
EXTRA_CONFIRM_THRESHOLD = 2000.0
CONFIRMATION_TTL_MINUTES = 5


class CommerceError(GuardrailError):
    """Same structured shape (code + message) as GuardrailError."""


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlng / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_eta_minutes(prep_minutes: int, rest_lat: float, rest_lng: float, user_lat: float, user_lng: float) -> int:
    # Delivery rider speed is assumed to be 25 km/h.
    dist_km = haversine_km(rest_lat, rest_lng, user_lat, user_lng)
    travel_min = (dist_km / 25.0) * 60.0
    return max(1, round(prep_minutes + travel_min))


def _resolve_rules(user: User, session_diet: Optional[str], session_allergens: Optional[list[str]]):
    diet = effective_diet(user.diet, session_diet)
    allergens = effective_allergens(user.allergens or [], session_allergens)
    return diet, allergens


def _build_cart_summary(db: Session, user: User, budget_cap: Optional[float] = None) -> dict:
    rows = (
        db.query(CartItem, Dish, Restaurant)
        .join(Dish, CartItem.dish_id == Dish.id)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .filter(CartItem.user_id == user.id)
        .order_by(CartItem.id.asc())
        .all()
    )
    items = []
    total = 0.0
    restaurant = None
    for cart_item, dish, rest in rows:
        restaurant = rest
        line_total = round(dish.price * cart_item.quantity, 2)
        total = round(total + line_total, 2)
        items.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": cart_item.quantity,
                "unit_price": dish.price,
                "line_total": line_total,
                "veg_type": dish.veg_type,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
            }
        )

    warnings = []
    if budget_cap is not None and total > budget_cap:
        warnings.append(f"Cart total ₹{total:.0f} exceeds your stated limit of ₹{budget_cap:.0f}.")
    elif user.default_budget is not None and total > user.default_budget:
        warnings.append(f"Cart total ₹{total:.0f} is above your default budget of ₹{user.default_budget:.0f}.")

    rest_info = (
        sanitize_restaurant(restaurant, is_restaurant_open_now(restaurant)) if restaurant is not None else None
    )
    return {
        "restaurant": rest_info,
        "items": items,
        "item_count": sum(i["quantity"] for i in items),
        "total": total,
        "warnings": warnings,
    }


def _cart_hash(items: list[dict]) -> str:
    parts = sorted(f"{i['dish_id']}:{i['quantity']}:{i['unit_price']:.2f}" for i in items)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _suggest_alternatives(
    db: Session,
    user: User,
    diet: str,
    allergens: list[str],
    limit: int = 3,
) -> list[dict]:
    """Return a few safe open restaurants in the user's city for helpful error messages."""
    rests = db.query(Restaurant).filter(Restaurant.city == user.city).order_by(Restaurant.rating.desc()).all()
    out = []
    for r in rests:
        if not is_restaurant_open_now(r):
            continue
        out.append({"id": r.id, "name": r.name, "cuisine": r.cuisine, "rating": r.rating})
        if len(out) >= limit:
            break
    return out


def search_restaurants(
    db: Session,
    user: User,
    query: Optional[str] = None,
    cuisine: Optional[str] = None,
    veg_only: bool = False,
    max_price: Optional[float] = None,
    min_rating: Optional[float] = None,
    max_spice: Optional[int] = None,
    max_eta: Optional[int] = None,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    budget_cap: Optional[float] = None,
    limit: int = 8,
) -> dict:
    diet, allergens = _resolve_rules(user, session_diet, session_allergens)
    # Chat can only tighten veg filtering, never loosen profile diet.
    if veg_only:
        diet = effective_diet(diet, "veg")

    price_limit = max_price
    if budget_cap is not None:
        price_limit = min(price_limit, budget_cap) if price_limit is not None else budget_cap

    rests = db.query(Restaurant).filter(Restaurant.city == user.city).all()
    q_text = (query or "").strip().lower()
    c_text = (cuisine or "").strip().lower()

    results = []
    for rest in rests:
        if c_text and c_text not in rest.cuisine.lower():
            continue
        if min_rating is not None and rest.rating < min_rating:
            continue

        open_now = is_restaurant_open_now(rest)
        dishes = db.query(Dish).filter(Dish.restaurant_id == rest.id).all()

        matching_dishes = []
        for dish in dishes:
            # Guardrails: hide unsafe dishes from search results.
            if not is_dish_allowed_for_diet(dish, diet):
                continue
            if find_allergen_conflicts(dish, allergens):
                continue
            if price_limit is not None and dish.price > price_limit:
                continue
            if max_spice is not None and dish.spice_level > max_spice:
                continue
            if q_text and (q_text not in dish.name.lower() and q_text not in rest.name.lower() and q_text not in rest.cuisine.lower()):
                continue

            eta = estimate_eta_minutes(dish.prep_minutes, rest.lat, rest.lng, user.lat, user.lng)
            if max_eta is not None and eta > max_eta:
                continue

            d_payload = sanitize_dish(dish)
            d_payload["eta_minutes"] = eta
            matching_dishes.append(d_payload)

        if not matching_dishes:
            continue

        # Sort safe dishes by rating desc, then price asc; keep top 4 per restaurant to save tokens.
        matching_dishes.sort(key=lambda x: (-x["rating"], x["price"]))
        best_eta = min(d["eta_minutes"] for d in matching_dishes)
        rest_payload = sanitize_restaurant(rest, open_now, eta_minutes=best_eta)
        rest_payload["matching_dishes"] = matching_dishes[:4]
        results.append(rest_payload)

    # Show open restaurants first, then highest rated.
    results.sort(key=lambda r: (not r["is_open"], -r["rating"]))
    trimmed = results[:limit]

    warning = None
    if not trimmed:
        return {
            "city": user.city,
            "applied_diet": diet,
            "applied_allergens": allergens,
            "restaurants": [],
            "message": "No matching safe dishes found.",
            "alternatives": _suggest_alternatives(db, user, diet, allergens),
        }
    if user.default_budget is not None and budget_cap is None and max_price is None:
        warning = f"Default budget hint: ₹{user.default_budget:.0f}."

    return {
        "city": user.city,
        "applied_diet": diet,
        "applied_allergens": allergens,
        "restaurants": trimmed,
        "note": warning,
    }


def get_menu(
    db: Session,
    user: User,
    restaurant_id: str,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    max_price: Optional[float] = None,
) -> dict:
    diet, allergens = _resolve_rules(user, session_diet, session_allergens)
    rest = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
    if not rest:
        alts = _suggest_alternatives(db, user, diet, allergens)
        raise CommerceError(
            "RESTAURANT_NOT_FOUND",
            f"Restaurant '{restaurant_id}' was not found. Try alternatives: "
            + ", ".join(f"{a['id']} ({a['name']})" for a in alts),
            status_code=404,
        )

    if rest.city != user.city:
        alts = _suggest_alternatives(db, user, diet, allergens)
        raise CommerceError(
            "WRONG_CITY",
            f"'{rest.name}' is in {rest.city}, not your city ({user.city}). Try: "
            + ", ".join(f"{a['id']} ({a['name']})" for a in alts),
            status_code=400,
        )

    dishes = db.query(Dish).filter(Dish.restaurant_id == rest.id).order_by(Dish.price.asc()).all()
    safe_dishes = []
    hidden_count = 0
    for dish in dishes:
        if not is_dish_allowed_for_diet(dish, diet) or find_allergen_conflicts(dish, allergens):
            hidden_count += 1
            continue
        if max_price is not None and dish.price > max_price:
            continue
        d_payload = sanitize_dish(dish)
        d_payload["eta_minutes"] = estimate_eta_minutes(dish.prep_minutes, rest.lat, rest.lng, user.lat, user.lng)
        safe_dishes.append(d_payload)

    return {
        "restaurant": sanitize_restaurant(rest, is_restaurant_open_now(rest)),
        "applied_diet": diet,
        "applied_allergens": allergens,
        "hidden_unsafe_count": hidden_count,
        "dishes": safe_dishes,
    }


def _check_budget_cap(new_total: float, budget_cap: Optional[float]) -> None:
    if budget_cap is not None and new_total > budget_cap:
        raise CommerceError(
            "BUDGET_EXCEEDED",
            f"That would bring the cart total to ₹{new_total:.0f}, above your limit of ₹{budget_cap:.0f}.",
            status_code=400,
        )


def add_to_cart(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int = 1,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    budget_cap: Optional[float] = None,
) -> dict:
    if quantity < 1 or quantity > 20:
        raise CommerceError("INVALID_QUANTITY", "Quantity must be between 1 and 20.")

    diet, allergens = _resolve_rules(user, session_diet, session_allergens)
    dish = db.query(Dish).filter(Dish.id == dish_id).first()
    if not dish:
        alts = _suggest_alternatives(db, user, diet, allergens)
        raise CommerceError(
            "DISH_NOT_FOUND",
            f"Dish '{dish_id}' was not found. Browse an open restaurant like "
            + ", ".join(f"{a['id']} ({a['name']})" for a in alts),
            status_code=404,
        )

    rest = db.query(Restaurant).filter(Restaurant.id == dish.restaurant_id).first()
    if rest.city != user.city:
        raise CommerceError("WRONG_CITY", f"'{rest.name}' is in {rest.city}, not your city ({user.city}).")

    check_restaurant_open(rest)
    check_dish_safety(dish, diet, allergens)

    existing_items = (
        db.query(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .filter(CartItem.user_id == user.id)
        .all()
    )
    for _, existing_dish in existing_items:
        if existing_dish.restaurant_id != dish.restaurant_id:
            raise CommerceError(
                "DIFFERENT_RESTAURANT",
                "Your cart has items from another restaurant. Clear the cart or order those first.",
            )

    current_total = sum(ci.quantity * d.price for ci, d in existing_items)
    _check_budget_cap(round(current_total + dish.price * quantity, 2), budget_cap)

    row = db.query(CartItem).filter(CartItem.user_id == user.id, CartItem.dish_id == dish.id).first()
    if row:
        row.quantity += quantity
    else:
        db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=quantity))
    db.commit()
    return _build_cart_summary(db, user, budget_cap=budget_cap)


def update_cart_item(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    budget_cap: Optional[float] = None,
) -> dict:
    if quantity < 0 or quantity > 20:
        raise CommerceError("INVALID_QUANTITY", "Quantity must be between 0 and 20.")

    row = db.query(CartItem).filter(CartItem.user_id == user.id, CartItem.dish_id == dish_id).first()
    if not row:
        raise CommerceError("ITEM_NOT_IN_CART", f"Dish '{dish_id}' is not in your cart.", status_code=404)

    if quantity == 0:
        db.delete(row)
        db.commit()
        return _build_cart_summary(db, user, budget_cap=budget_cap)

    diet, allergens = _resolve_rules(user, session_diet, session_allergens)
    dish = db.query(Dish).filter(Dish.id == dish_id).first()
    rest = db.query(Restaurant).filter(Restaurant.id == dish.restaurant_id).first()
    check_restaurant_open(rest)
    check_dish_safety(dish, diet, allergens)

    other_rows = (
        db.query(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .filter(CartItem.user_id == user.id, CartItem.dish_id != dish_id)
        .all()
    )
    new_total = round(sum(ci.quantity * d.price for ci, d in other_rows) + dish.price * quantity, 2)
    _check_budget_cap(new_total, budget_cap)

    row.quantity = quantity
    db.commit()
    return _build_cart_summary(db, user, budget_cap=budget_cap)


def view_cart(db: Session, user: User, budget_cap: Optional[float] = None) -> dict:
    return _build_cart_summary(db, user, budget_cap=budget_cap)


def clear_cart(db: Session, user: User) -> dict:
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()
    return _build_cart_summary(db, user)


def _revalidate_cart(
    db: Session,
    user: User,
    session_diet: Optional[str],
    session_allergens: Optional[list[str]],
    budget_cap: Optional[float],
) -> tuple[dict, Restaurant]:
    diet, allergens = _resolve_rules(user, session_diet, session_allergens)
    cart = _build_cart_summary(db, user, budget_cap=budget_cap)
    if not cart["items"]:
        raise CommerceError("EMPTY_CART", "Your cart is empty. Add a dish before ordering.")

    rest = db.query(Restaurant).filter(Restaurant.id == cart["restaurant"]["id"]).first()
    if rest.city != user.city:
        raise CommerceError("WRONG_CITY", f"'{rest.name}' is in {rest.city}, not your city ({user.city}).")
    check_restaurant_open(rest)

    for item in cart["items"]:
        dish = db.query(Dish).filter(Dish.id == item["dish_id"]).first()
        if not dish:
            raise CommerceError("DISH_NOT_FOUND", f"Dish '{item['dish_id']}' is no longer available.")
        check_dish_safety(dish, diet, allergens)

    _check_budget_cap(cart["total"], budget_cap)
    return cart, rest


def preview_order(
    db: Session,
    user: User,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    budget_cap: Optional[float] = None,
) -> dict:
    cart, _ = _revalidate_cart(db, user, session_diet, session_allergens, budget_cap)
    conf_id = f"cfm_{secrets.token_urlsafe(12)}"
    expires_at = utcnow() + timedelta(minutes=CONFIRMATION_TTL_MINUTES)
    extra = cart["total"] > EXTRA_CONFIRM_THRESHOLD

    conf = Confirmation(
        id=conf_id,
        user_id=user.id,
        cart_hash=_cart_hash(cart["items"]),
        total=cart["total"],
        requires_extra_confirmation=extra,
        expires_at=expires_at,
        used=False,
    )
    db.add(conf)
    db.commit()

    return {
        "confirmation_id": conf_id,
        "restaurant": cart["restaurant"],
        "items": cart["items"],
        "total": cart["total"],
        "requires_extra_confirmation": extra,
        "expires_at": expires_at.isoformat() + "Z",
        "warnings": cart["warnings"],
        "message": (
            f"Order total is ₹{cart['total']:.0f} (over ₹{EXTRA_CONFIRM_THRESHOLD:.0f}). "
            "Ask the user to confirm the exact total before placing."
            if extra
            else f"Ready to place order for ₹{cart['total']:.0f}. Please confirm."
        ),
    }


def place_order(
    db: Session,
    user: User,
    confirmation_id: str,
    confirmed_total: Optional[float] = None,
    session_diet: Optional[str] = None,
    session_allergens: Optional[list[str]] = None,
    budget_cap: Optional[float] = None,
) -> dict:
    if not confirmation_id:
        raise CommerceError("MISSING_CONFIRMATION", "confirmation_id is required. Call preview_order first.")

    conf = db.query(Confirmation).filter(Confirmation.id == confirmation_id).first()
    if not conf or conf.user_id != user.id:
        raise CommerceError("INVALID_CONFIRMATION", "Confirmation ID is missing, invalid, or belongs to another user.")

    if conf.used:
        raise CommerceError("CONFIRMATION_USED", "This confirmation ID was already used. Call preview_order again.")

    if utcnow() > conf.expires_at:
        raise CommerceError("CONFIRMATION_EXPIRED", "This confirmation ID has expired. Call preview_order again.")

    cart, rest = _revalidate_cart(db, user, session_diet, session_allergens, budget_cap)
    if _cart_hash(cart["items"]) != conf.cart_hash:
        raise CommerceError("CART_CHANGED", "Your cart changed after preview. Call preview_order again.")

    if conf.requires_extra_confirmation:
        if confirmed_total is None or abs(float(confirmed_total) - float(conf.total)) > 0.01:
            raise CommerceError(
                "EXTRA_CONFIRMATION_REQUIRED",
                f"Order total is ₹{conf.total:.0f} (above ₹{EXTRA_CONFIRM_THRESHOLD:.0f}). "
                f"Provide confirmed_total={conf.total:.2f} to place it.",
            )

    # Atomic single-use check: only one concurrent caller can flip used=False -> True.
    res = db.execute(
        update(Confirmation)
        .where(
            Confirmation.id == confirmation_id,
            Confirmation.user_id == user.id,
            Confirmation.used.is_(False),
        )
        .values(used=True)
    )
    if res.rowcount != 1:
        db.rollback()
        raise CommerceError("CONFIRMATION_USED", "This confirmation ID was already used.")

    order_id = f"ORD-{secrets.token_hex(4).upper()}"
    order = Order(
        id=order_id,
        user_id=user.id,
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        items=cart["items"],
        total=cart["total"],
        placed_at=utcnow(),
        cancelled=False,
    )
    db.add(order)
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()
    db.refresh(order)

    return _format_order(order)


def compute_order_status(order: Order, now: Optional[datetime] = None) -> str:
    if order.cancelled:
        return "CANCELLED"
    step_seconds = max(1, int(os.getenv("SIM_STEP_SECONDS", "30")))
    current = now if now is not None else utcnow()
    elapsed = max(0.0, (current - order.placed_at).total_seconds())
    stage_idx = min(int(elapsed // step_seconds), len(ORDER_STAGES) - 1)
    return ORDER_STAGES[stage_idx]


def _format_order(order: Order) -> dict:
    status = compute_order_status(order)
    return {
        "order_id": order.id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": order.restaurant_name,
        "items": order.items,
        "total": order.total,
        "status": status,
        "stages": ORDER_STAGES,
        "placed_at": order.placed_at.isoformat() + "Z",
        "can_cancel": status in ("PLACED", "ACCEPTED"),
    }


def track_order(db: Session, user: User, order_id: str) -> dict:
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if not order:
        raise CommerceError("ORDER_NOT_FOUND", f"Order '{order_id}' was not found.", status_code=404)
    return _format_order(order)


def list_orders(db: Session, user: User) -> list[dict]:
    orders = db.query(Order).filter(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(20).all()
    return [_format_order(o) for o in orders]


def cancel_order(db: Session, user: User, order_id: str) -> dict:
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if not order:
        raise CommerceError("ORDER_NOT_FOUND", f"Order '{order_id}' was not found.", status_code=404)

    current_status = compute_order_status(order)
    if current_status == "CANCELLED":
        return _format_order(order)
    if current_status not in ("PLACED", "ACCEPTED"):
        raise CommerceError(
            "CANNOT_CANCEL",
            f"Order '{order_id}' is already {current_status} and can only be cancelled in PLACED or ACCEPTED.",
        )

    order.cancelled = True
    order.cancelled_at = utcnow()
    db.commit()
    db.refresh(order)
    return _format_order(order)
