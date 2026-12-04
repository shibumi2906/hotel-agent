const statusMessage = document.querySelector("#status");
const errors = {
  unauthorized: "Check your sign-in details or sign in again.",
  pms_unavailable: "Hotel reservation data is temporarily unavailable. Please contact reception.",
  no_availability: "This room category is unavailable for the full extension.",
  checkout_date_changed: "Your checkout date has changed. Reload your reservations and try again.",
  stay_not_active: "This reservation is not an active stay.",
  invalid_date_range: "Choose a checkout date after check-in, within one year.",
  rate_limited: "Too many sign-in attempts. Try again shortly.",
  version_conflict: "This record changed. Reload it and try again.",
  draft_expired: "This draft expired. Update it and review the new version.",
  draft_confirmed: "This draft was already sent.",
  idempotency_conflict: "This submission key was already used for another action.",
  public_reason_required: "Enter the public reason for rejection.",
  priority_below_minimum: "Choose a priority at or above the minimum for this issue.",
};

async function api(path, options = {}) {
  const response = await fetch(path, options);
  if (response.status === 204) return;
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(errors[data.code] || "This request could not be completed.");
    error.code = data.code;
    throw error;
  }
  return data;
}

function bindForm(selector, handler) {
  const form = document.querySelector(selector);
  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector("button");
    submit.disabled = true;
    statusMessage.hidden = true;
    try {
      await handler(form, Object.fromEntries(new FormData(form)));
    } catch (error) {
      statusMessage.textContent = error.message;
      statusMessage.hidden = false;
    } finally {
      submit.disabled = false;
    }
  });
}

bindForm("#login", async (_form, data) => {
  await api("/api/v1/session", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
  });
  window.location.reload();
});

bindForm("#logout", async (form) => {
  await api("/api/v1/session", {method: "DELETE", headers: {"X-CSRF-Token": form.dataset.csrf}});
  window.location.reload();
});

bindForm("#availability", async (_form, data) => {
  const results = document.querySelector("#availability-results");
  results.replaceChildren();
  const {hotel_id, ...dates} = data;
  const response = await api("/api/v1/hotels/" + encodeURIComponent(hotel_id) + "/availability?"
    + new URLSearchParams(dates));
  for (const category of response.categories) {
    const row = document.createElement("li");
    row.textContent = category.name + ": " + (category.available ? "Available" : "Unavailable");
    results.append(row);
  }
});

function money(value, currency) {
  const formatter = new Intl.NumberFormat("en", {style: "currency", currency, currencyDisplay: "code"});
  const digits = formatter.resolvedOptions().maximumFractionDigits;
  return formatter.format(value / 10 ** digits);
}

async function showReservations(container) {
  try {
    const reservations = await api("/api/v1/me/reservations");
    if (!reservations.length) {
      container.textContent = "No reservations.";
      return;
    }
    const list = document.createElement("ul");
    const form = document.querySelector("#quote");
    const selector = form.elements.reservation_id;
    for (const booking of reservations) {
      const row = document.createElement("li");
      row.textContent = booking.id + " · " + booking.check_in + " to " + booking.check_out;
      if (booking.cancellation_deadline) {
        row.textContent += " · Cancellation deadline: " + booking.cancellation_deadline
          + " (" + booking.hotel_timezone + ")";
      }
      if (booking.cancellation_fee_minor !== null) {
        row.textContent += " · Cancellation fee: " + money(booking.cancellation_fee_minor, booking.currency);
      }
      list.append(row);
      if (booking.status === "in_house") {
        const option = document.createElement("option");
        option.value = booking.id;
        option.textContent = booking.id;
        option.dataset.checkout = booking.check_out;
        option.dataset.zone = booking.hotel_timezone;
        selector.append(option);
        document.querySelector("#service-draft")?.elements.reservation_id.append(option.cloneNode(true));
      }
    }
    container.replaceChildren(list);
    if (selector.options.length) {
      const chooseReservation = () => {
        const checkout = selector.selectedOptions[0].dataset.checkout;
        form.elements.start_date.value = checkout;
        form.elements.end_date.min = checkout;
        form.elements.end_date.value = "";
      };
      selector.addEventListener("change", chooseReservation);
      chooseReservation();
      document.querySelector("#extension").hidden = false;
      document.querySelector("#service-form").hidden = false;
    }
  } catch (error) {
    container.textContent = error.message;
  }
}

const reservations = document.querySelector("#reservations");
if (reservations) showReservations(reservations);

const chat = document.querySelector("#chat");

function chatKey(hotel, csrf) {
  return "stayops-chat:" + hotel + ":" + csrf;
}

function appendTurn(question, result, threadId) {
  const log = document.querySelector("#chat-messages");
  const entry = document.createElement("p");
  entry.textContent = question;
  const reply = document.createElement("p");
  reply.textContent = (result.author === "reception" ? "Reception: " : "") + result.message;
  for (const item of result.sources) {
    const link = document.createElement("a");
    link.href = "/knowledge/" + encodeURIComponent(item.id);
    link.textContent = "Source " + item.id + " · v" + item.version;
    reply.append(document.createElement("br"), link);
  }
  if (question) log.append(entry);
  log.append(reply);
  if (result.service_request) {
    const link = document.createElement("a");
    link.href = "/requests/" + encodeURIComponent(result.service_request.id);
    link.textContent = "Open " + result.service_request.number;
    log.append(link);
  }
  if (result.draft) renderDraft(log.appendChild(document.createElement("div")), result.draft, chat.dataset.csrf);
  if (result.next_action === "offer_handoff") {
    const key = "offer-" + result.request_id;
    log.append(actionButton("Send to reception", async (button) => {
      const item = await requestWrite("/api/v1/conversations/" + encodeURIComponent(threadId) + "/handoffs",
        chat.dataset.csrf, {confirmed: true, reason: question || result.message}, key);
      if (item.status === "pending_reconciliation") {
        button.replaceWith("Awaiting provider confirmation · ", ticketLink(item));
      } else {
        button.replaceWith(ticketLink(item));
      }
      await refreshRequests();
    }));
  }
  log.scrollTop = log.scrollHeight;
}

let chatSnapshot;

async function restoreChat(form) {
  const key = chatKey(form.elements.hotel_id.value, form.dataset.csrf);
  const id = sessionStorage.getItem(key);
  if (!id) return;
  try {
    const history = await api("/api/v1/conversations/" + encodeURIComponent(id) + "/messages");
    const snapshot = JSON.stringify(history);
    if (snapshot === chatSnapshot) return;
    chatSnapshot = snapshot;
    document.querySelector("#chat-messages").replaceChildren();
    for (const turn of history) appendTurn(turn.question, turn.result, id);
  } catch (error) {
    if (error.code === "not_found" || error.code === "unauthorized") sessionStorage.removeItem(key);
  }
}

if (chat) {
  window.addEventListener("DOMContentLoaded", () => {
    restoreChat(chat);
    window.setInterval(() => {
      const log = document.querySelector("#chat-messages");
      if (!log.matches(":focus-within")) restoreChat(chat);
    }, 5000);
  });
}

bindForm("#chat", async (form, data) => {
  let csrf = form.dataset.csrf;
  let id = sessionStorage.getItem(chatKey(data.hotel_id, csrf));
  if (!id) {
    const thread = await api("/api/v1/conversations", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf},
      body: JSON.stringify({hotel_id: data.hotel_id}),
    });
    csrf = thread.csrf_token;
    form.dataset.csrf = csrf;
    id = thread.id;
    sessionStorage.setItem(chatKey(data.hotel_id, csrf), id);
    if (form.elements.hotel_id instanceof HTMLSelectElement) {
      for (const option of form.elements.hotel_id.options) {
        option.disabled = option.value !== data.hotel_id;
      }
    }
  }
  const result = await api("/api/v1/conversations/" + encodeURIComponent(id) + "/messages", {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf},
    body: JSON.stringify({text: data.text}),
  });
  appendTurn(data.text, result, id);
  form.elements.text.value = "";
});

bindForm("#knowledge-import", async (form) => {
  const result = await api("/api/v1/knowledge/imports", {
    method: "POST", headers: {"X-CSRF-Token": form.dataset.csrf}, body: new FormData(form),
  });
  document.querySelector("#knowledge-preview").textContent = result.preview;
  document.querySelector("#knowledge-action").elements.id.value = result.id;
});

bindForm("#knowledge-action", async (form, data) => {
  const result = await api("/api/v1/knowledge/versions/" + encodeURIComponent(data.id) + "/" + data.operation, {
    method: "POST", headers: {"X-CSRF-Token": form.dataset.csrf},
  });
  document.querySelector("#knowledge-preview").textContent = "Version " + result.version + " · " + result.status;
});
