const extensionSection = document.querySelector("#extension-operations");
const extensionBase = "/api/v1/extension-operations";
const extensionStates = {
  awaiting_guest: "Awaiting guest confirmation",
  awaiting_staff: "Awaiting reception approval",
  approved: "Approved · awaiting execution",
  executing: "Awaiting PMS confirmation",
  executed: "Stay extended",
  declined: "Declined",
  expired: "Offer expired",
  failed: "Extension could not be completed",
};
const extensionFailures = {
  quote_changed: "The price or currency changed. Request a new offer.",
  quote_expired: "Request a new offer.",
  authorization_changed: "Authorization changed. Contact reception.",
  no_availability: errors.no_availability,
  checkout_date_changed: errors.checkout_date_changed,
  stay_not_active: errors.stay_not_active,
};

function extensionAction(item, action) {
  const labels = {confirm: "Confirm this offer", decline: "Decline", approve: "Approve",
    execute: "Execute approved extension", reconcile: "Check PMS result"};
  return actionButton(labels[action], async () => {
    const isGuest = item.state === "awaiting_guest";
    let endpoint = "execution";
    const payload = {expected_version: item.version};
    if (action === "confirm" || (action === "decline" && isGuest)) {
      endpoint = "confirmation";
      payload.confirmed = action === "confirm";
    } else if (action === "approve" || action === "decline") {
      endpoint = "decision";
      payload.approved = action === "approve";
    }
    await requestWrite(extensionBase + "/" + encodeURIComponent(item.id) + "/" + endpoint,
      extensionSection.dataset.csrf, payload);
    await refreshExtensions();
  });
}

async function refreshExtensions() {
  if (!extensionSection) return;
  const items = await api(extensionBase);
  const list = document.querySelector("#extension-results");
  const formatter = new Intl.DateTimeFormat("en", {
    dateStyle: "medium", timeStyle: "short", timeZone: extensionSection.dataset.timezone,
  });
  list.replaceChildren();
  for (const item of items) {
    const {quote} = item;
    const row = document.createElement("li");
    const terms = document.createElement("p");
    terms.textContent = [extensionStates[item.state], quote.reservation_id,
      quote.start_date + " → " + quote.end_date, money(quote.total_minor, quote.currency),
      "Offer valid until " + formatter.format(new Date(quote.expires_at)),
    ].join(" · ");
    row.append(terms);
    if (item.failure && extensionFailures[item.failure]) {
      const message = document.createElement("p");
      message.textContent = extensionFailures[item.failure];
      row.append(message);
    }
    for (const action of item.allowed_actions) row.append(extensionAction(item, action), " ");
    list.append(row);
  }
  if (!items.length) list.textContent = "No extension requests.";
}

bindForm("#quote", async (form, data) => {
  await requestWrite(extensionBase, form.dataset.csrf, data);
  await refreshExtensions();
  extensionSection.scrollIntoView({block: "nearest"});
});
bindForm("#extension-agent", async (form, data) => {
  const output = document.querySelector("#extension-agent-result");
  output.textContent = "";
  const result = await requestWrite("/api/v1/me/extension-agent", form.dataset.csrf, data);
  if (result.state === "review") {
    await refreshExtensions();
    extensionSection.scrollIntoView({block: "nearest"});
  } else {
    output.textContent = result.state === "clarify"
      ? "Include the reservation ID and the requested checkout date in YYYY-MM-DD format."
      : "The assistant is temporarily unavailable. Use the estimate form or contact reception.";
  }
});
bindForm("#extension-refresh", refreshExtensions);
refreshExtensions().catch(showRequestError);
