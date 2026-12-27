// Plain JS frontend for Twiggy Genie (no build step).

const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

let token = localStorage.getItem("twiggy_token") || "";
let currentUser = null;
let orderTimer = null;

const $ = (id) => document.getElementById(id);

function renderAllergenChips(containerId, selected = []) {
  const el = $(containerId);
  el.innerHTML = "";
  ALLERGENS.forEach((name) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "allergen-chip" + (selected.includes(name) ? " selected" : "");
    btn.textContent = name.replace("_", " ");
    btn.dataset.value = name;
    btn.addEventListener("click", () => btn.classList.toggle("selected"));
    el.appendChild(btn);
  });
}

function getSelectedAllergens(containerId) {
  return [...$(containerId).querySelectorAll(".allergen-chip.selected")].map((b) => b.dataset.value);
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = data.detail?.message || data.message || `Request failed (${res.status})`;
    throw new Error(msg);
  }
  return data;
}

function showAuth() {
  $("auth-screen").classList.remove("hidden");
  $("app-screen").classList.add("hidden");
  if (orderTimer) { clearInterval(orderTimer); orderTimer = null; }
}

function showApp() {
  $("auth-screen").classList.add("hidden");
  $("app-screen").classList.remove("hidden");
  updateUserPill();
  refreshCart();
  refreshOrders();
  if (!orderTimer) orderTimer = setInterval(refreshOrders, 5000);
}

function updateUserPill() {
  if (!currentUser) return;
  const allergyText = currentUser.allergens?.length ? ` · no ${currentUser.allergens.join(", ")}` : "";
  $("user-pill").textContent = `${currentUser.city} · ${currentUser.diet}${allergyText}`;
}

function escapeHtml(str) {
  return String(str).replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}

function addMessage(role, text, toolTrace = []) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = text;
  wrap.appendChild(bubble);

  if (toolTrace && toolTrace.length > 0) {
    const details = document.createElement("details");
    details.className = "trace";
    details.innerHTML = `<summary>Tool calls (${toolTrace.length})</summary>`;
    toolTrace.forEach((t) => {
      const item = document.createElement("div");
      item.className = "trace-item";
      item.innerHTML = `<strong>${escapeHtml(t.name)}</strong> (${t.ms} ms)` +
        `<pre>args: ${escapeHtml(JSON.stringify(t.args))}\nresult: ${escapeHtml(JSON.stringify(t.result)).slice(0, 600)}</pre>`;
      details.appendChild(item);
    });
    wrap.appendChild(details);
  }

  $("chat-messages").appendChild(wrap);
  $("chat-messages").scrollTop = $("chat-messages").scrollHeight;
  return { wrap, bubble };
}

function updateConfirmBar(preview) {
  const bar = $("confirm-bar");
  if (!preview || !preview.confirmation_id) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  if (preview.requires_extra_confirmation && !preview.extra_asked) {
    $("confirm-label").textContent = `Order is ₹${Math.round(preview.total)} (> ₹2000). Confirm to continue?`;
    $("btn-confirm-yes").textContent = "Yes, confirm total";
  } else if (preview.requires_extra_confirmation && preview.extra_asked) {
    $("confirm-label").textContent = `Final check: place order for ₹${Math.round(preview.total)}?`;
    $("btn-confirm-yes").textContent = `Yes, pay ₹${Math.round(preview.total)}`;
  } else {
    $("confirm-label").textContent = `Place order for ₹${Math.round(preview.total)}?`;
    $("btn-confirm-yes").textContent = "Yes, place order";
  }
}

async function refreshCart() {
  try {
    const cart = await api("/api/cart");
    const body = $("cart-body");
    if (!cart.items || cart.items.length === 0) {
      body.innerHTML = `<p class="muted">Cart is empty.</p>`;
      return;
    }
    let html = `<div class="muted" style="margin-bottom:6px"><strong>${escapeHtml(cart.restaurant.name)}</strong></div>`;
    cart.items.forEach((item) => {
      html += `
        <div class="cart-item">
          <div>
            <div>${escapeHtml(item.name)}</div>
            <div class="muted">₹${Math.round(item.unit_price)} each</div>
          </div>
          <div class="qty-controls">
            <button class="qty-btn" data-dish="${escapeHtml(item.dish_id)}" data-qty="${item.quantity - 1}">-</button>
            <span>${item.quantity}</span>
            <button class="qty-btn" data-dish="${escapeHtml(item.dish_id)}" data-qty="${item.quantity + 1}">+</button>
          </div>
        </div>`;
    });
    html += `<div class="cart-total"><span>Total</span><span>₹${Math.round(cart.total)}</span></div>`;
    (cart.warnings || []).forEach((w) => {
      html += `<div class="warning-box">${escapeHtml(w)}</div>`;
    });
    body.innerHTML = html;

    body.querySelectorAll(".qty-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/cart/${btn.dataset.dish}`, {
            method: "PUT",
            body: JSON.stringify({ quantity: Number(btn.dataset.qty) }),
          });
          refreshCart();
        } catch (err) {
          addMessage("assistant", err.message);
        }
      });
    });
  } catch (err) {
    console.warn("Cart refresh failed:", err.message);
  }
}

async function refreshOrders() {
  try {
    const data = await api("/api/orders");
    const orders = data.orders || [];
    const body = $("orders-body");
    if (orders.length === 0) {
      body.innerHTML = `<p class="muted">No orders yet.</p>`;
      return;
    }
    body.innerHTML = orders.slice(0, 5).map((o) => {
      const idx = STAGES.indexOf(o.status);
      const stepper = o.status === "CANCELLED"
        ? `<div class="warning-box">Order Cancelled</div>`
        : `<div class="stepper">${STAGES.map((st, i) => {
            const cls = i < idx ? "step done" : (i === idx ? "step current" : "step");
            return `<div class="${cls}">${st.replace(/_/g, " ")}</div>`;
          }).join("")}</div>`;
      const cancelBtn = o.can_cancel
        ? `<button class="link-btn cancel-order-btn" data-id="${escapeHtml(o.order_id)}">Cancel order</button>`
        : "";
      return `
        <div class="order-card">
          <div class="order-head"><span>${escapeHtml(o.order_id)}</span><span>₹${Math.round(o.total)}</span></div>
          <div class="muted">${escapeHtml(o.restaurant_name)} · ${escapeHtml(o.status)}</div>
          ${stepper}
          ${cancelBtn}
        </div>`;
    }).join("");

    body.querySelectorAll(".cancel-order-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/orders/${btn.dataset.id}/cancel`, { method: "POST" });
          refreshOrders();
        } catch (err) {
          addMessage("assistant", err.message);
        }
      });
    });
  } catch (err) {
    console.warn("Order refresh failed:", err.message);
  }
}

async function sendChat(text) {
  const msg = text.trim();
  if (!msg) return;
  addMessage("user", msg);
  $("chat-input").value = "";
  $("btn-send").disabled = true;

  const { wrap, bubble } = addMessage("assistant", "Thinking…");
  let trace = [];
  let replyText = "";

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify({ message: msg }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail?.message || `Chat error (${res.status})`);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";

      for (const chunk of parts) {
        const line = chunk.split("\n").find((l) => l.startsWith("data: "));
        if (!line) continue;
        const ev = JSON.parse(line.slice(6));
        if (ev.type === "token") {
          replyText += ev.text;
          bubble.textContent = replyText;
          $("chat-messages").scrollTop = $("chat-messages").scrollHeight;
        } else if (ev.type === "tool") {
          trace.push(ev.trace);
        } else if (ev.type === "done") {
          if (ev.reply) bubble.textContent = ev.reply;
          if (trace.length > 0) {
            const details = document.createElement("details");
            details.className = "trace";
            details.innerHTML = `<summary>Tool calls (${trace.length})</summary>`;
            trace.forEach((t) => {
              const item = document.createElement("div");
              item.className = "trace-item";
              item.innerHTML = `<strong>${escapeHtml(t.name)}</strong> (${t.ms} ms)` +
                `<pre>args: ${escapeHtml(JSON.stringify(t.args))}\nresult: ${escapeHtml(JSON.stringify(t.result)).slice(0, 600)}</pre>`;
              details.appendChild(item);
            });
            wrap.appendChild(details);
          }
          updateConfirmBar(ev.pending_preview);
          refreshCart();
          refreshOrders();
        } else if (ev.type === "error") {
          bubble.textContent = ev.message || "Something went wrong. Please try again.";
        }
      }
    }
  } catch (err) {
    bubble.textContent = err.message;
  } finally {
    $("btn-send").disabled = false;
  }
}

// Wire events
renderAllergenChips("signup-allergens", []);

$("tab-login").addEventListener("click", () => {
  $("tab-login").classList.add("active");
  $("tab-signup").classList.remove("active");
  $("login-form").classList.remove("hidden");
  $("signup-form").classList.add("hidden");
  $("auth-error").classList.add("hidden");
});
$("tab-signup").addEventListener("click", () => {
  $("tab-signup").classList.add("active");
  $("tab-login").classList.remove("active");
  $("signup-form").classList.remove("hidden");
  $("login-form").classList.add("hidden");
  $("auth-error").classList.add("hidden");
});

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("auth-error").classList.add("hidden");
  try {
    const data = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email: $("login-email").value, password: $("login-password").value }),
    });
    token = data.token;
    currentUser = data.user;
    localStorage.setItem("twiggy_token", token);
    showApp();
  } catch (err) {
    $("auth-error").textContent = err.message;
    $("auth-error").classList.remove("hidden");
  }
});

$("signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("auth-error").classList.add("hidden");
  try {
    const budgetRaw = $("signup-budget").value;
    const data = await api("/api/auth/signup", {
      method: "POST",
      body: JSON.stringify({
        name: $("signup-name").value,
        email: $("signup-email").value,
        password: $("signup-password").value,
        city: $("signup-city").value,
        diet: $("signup-diet").value,
        allergens: getSelectedAllergens("signup-allergens"),
        default_budget: budgetRaw ? Number(budgetRaw) : null,
      }),
    });
    token = data.token;
    currentUser = data.user;
    localStorage.setItem("twiggy_token", token);
    showApp();
  } catch (err) {
    $("auth-error").textContent = err.message;
    $("auth-error").classList.remove("hidden");
  }
});

$("btn-logout").addEventListener("click", () => {
  token = "";
  currentUser = null;
  localStorage.removeItem("twiggy_token");
  showAuth();
});

$("btn-reset-chat").addEventListener("click", async () => {
  await api("/api/chat/reset", { method: "POST" }).catch(() => {});
  $("chat-messages").innerHTML = `<div class="msg assistant"><div class="bubble">Fresh chat started! What would you like to order?</div></div>`;
  updateConfirmBar(null);
});

$("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendChat($("chat-input").value);
});

$("prompt-chips").querySelectorAll(".prompt-chip").forEach((btn) => {
  btn.addEventListener("click", () => sendChat(btn.textContent));
});

$("btn-confirm-yes").addEventListener("click", () => sendChat("yes"));
$("btn-confirm-no").addEventListener("click", () => sendChat("no"));
$("btn-clear-cart").addEventListener("click", async () => {
  await api("/api/cart", { method: "DELETE" }).catch(() => {});
  refreshCart();
});
$("btn-refresh-orders").addEventListener("click", refreshOrders);

$("btn-profile").addEventListener("click", () => {
  if (!currentUser) return;
  $("prof-address").value = currentUser.address_text;
  $("prof-lat").value = currentUser.lat;
  $("prof-lng").value = currentUser.lng;
  $("prof-city").value = currentUser.city;
  $("prof-diet").value = currentUser.diet;
  $("prof-budget").value = currentUser.default_budget || "";
  renderAllergenChips("prof-allergens", currentUser.allergens || []);
  $("profile-modal").classList.remove("hidden");
});
$("btn-close-profile").addEventListener("click", () => $("profile-modal").classList.add("hidden"));

$("profile-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const budgetRaw = $("prof-budget").value;
    currentUser = await api("/api/profile", {
      method: "PUT",
      body: JSON.stringify({
        address_text: $("prof-address").value,
        lat: Number($("prof-lat").value),
        lng: Number($("prof-lng").value),
        city: $("prof-city").value,
        diet: $("prof-diet").value,
        allergens: getSelectedAllergens("prof-allergens"),
        default_budget: budgetRaw ? Number(budgetRaw) : null,
      }),
    });
    updateUserPill();
    $("profile-modal").classList.add("hidden");
    refreshCart();
  } catch (err) {
    alert(err.message);
  }
});

// Boot
(async function init() {
  if (!token) return showAuth();
  try {
    currentUser = await api("/api/profile");
    showApp();
  } catch {
    token = "";
    localStorage.removeItem("twiggy_token");
    showAuth();
  }
})();
