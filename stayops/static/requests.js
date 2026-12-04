const requestBase = "/api/v1/service-requests";
const draftBase = "/api/v1/service-request-drafts";

function requestWrite(path, csrf, payload, key, method = "POST") {
  const headers = {"Content-Type": "application/json", "X-CSRF-Token": csrf};
  if (key) headers["Idempotency-Key"] = key;
  return api(path, {method, headers, body: JSON.stringify(payload)});
}

function ticketLink(item) {
  const link = document.createElement("a");
  link.href = "/requests/" + encodeURIComponent(item.id);
  link.textContent = item.number;
  return link;
}

function showRequestError(error) {
  statusMessage.textContent = error.message;
  statusMessage.hidden = false;
}

function actionButton(label, run) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", async () => {
    button.disabled = true;
    statusMessage.hidden = true;
    try {
      await run(button);
    } catch (error) {
      showRequestError(error);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

function renderDraft(output, draft, csrf, edit) {
  const summary = document.createElement("p");
  const zone = document.querySelector("#request-list")?.dataset.timezone;
  const formatter = new Intl.DateTimeFormat("en", {timeStyle: "short", timeZone: zone});
  summary.textContent = ["Draft v" + draft.draft_version, draft.category || "Unclassified",
    draft.place_id || "Place unspecified", draft.description,
    "Confirm by " + formatter.format(new Date(draft.expires_at))].join(" · ");
  const confirm = actionButton("Confirm and send", async () => {
    const item = await requestWrite(requestBase, csrf, {
      draft_id: draft.draft_id, draft_version: draft.draft_version, confirmed: true,
    }, "draft-" + draft.draft_id + "-" + draft.draft_version);
    const label = item.status === "pending_reconciliation" ? "Awaiting provider confirmation" : "Request registered";
    output.replaceChildren(label + " · ", ticketLink(item));
    edit?.(null);
    await refreshRequests();
  });
  const renew = actionButton("Refresh draft", async () => {
    const path = draftBase + "/" + encodeURIComponent(draft.draft_id);
    const latest = await api(path);
    const version = new Date(latest.expires_at) <= new Date() ? await requestWrite(path, csrf, {
      expected_version: latest.draft_version, category: latest.category, place_id: latest.place_id,
      description: latest.description,
    }, null, "PUT") : latest;
    edit?.(version);
    renderDraft(output, version, csrf, edit);
  });
  output.replaceChildren(summary, confirm, " ", renew);
}

let reviewedDraft;
const draftForm = document.querySelector("#service-draft");
draftForm?.elements.reservation_id.addEventListener("change", () => {
  reviewedDraft = null;
  document.querySelector("#service-review").replaceChildren();
});
bindForm("#service-draft", async (form, data) => {
  const details = {category: data.category || null, place_id: reviewedDraft?.place_id || null,
    description: data.description};
  const draft = reviewedDraft ? await requestWrite(draftBase + "/" + encodeURIComponent(reviewedDraft.draft_id),
    form.dataset.csrf, {...details, expected_version: reviewedDraft.draft_version}, null, "PUT")
    : await requestWrite(draftBase, form.dataset.csrf, {...details, reservation_id: data.reservation_id});
  reviewedDraft = draft;
  renderDraft(document.querySelector("#service-review"), draft, form.dataset.csrf, (version) => {
    reviewedDraft = version;
    if (!version) form.elements.description.value = "";
  });
});

async function refreshRequests() {
  const filters = document.querySelector("#request-filters");
  if (!filters) return;
  const values = [...new FormData(filters)].filter(([, value]) => value);
  const rows = await api(requestBase + "?" + new URLSearchParams(values));
  const output = document.querySelector("#request-results");
  const formatter = new Intl.DateTimeFormat("en", {dateStyle: "medium", timeStyle: "short",
    timeZone: document.querySelector("#request-list")?.dataset.timezone});
  output.replaceChildren();
  for (const item of rows) {
    const row = document.createElement("li");
    const details = [item.type, item.status.replaceAll("_", " "), item.priority, item.assignee_id];
    const sync = item.synchronization;
    if (sync?.state === "stale") details.push("Synchronization delayed");
    if (sync?.last_confirmed_at) details.push("Last confirmed " + formatter.format(new Date(sync.last_confirmed_at)));
    if (item.overdue?.length) details.push("Overdue: " + item.overdue.join(", "));
    const waiting = item.reopen_requests?.filter((entry) => entry.status === "pending").length;
    if (waiting) details.push("Reopen decision pending");
    if (item.related_request_ids?.length) details.push(`${item.related_request_ids.length} related`);
    row.append(ticketLink(item), " · " + details.filter(Boolean).join(" · "));
    output.append(row);
  }
  if (!rows.length) output.textContent = "No requests.";
}

bindForm("#request-filters", refreshRequests);
refreshRequests().catch(showRequestError);

const detail = document.querySelector("#request-detail");
if (detail) {
  const formatter = new Intl.DateTimeFormat("en", {dateStyle: "medium", timeStyle: "short", timeZone: detail.dataset.timezone});
  for (const time of detail.querySelectorAll("time")) time.textContent = formatter.format(new Date(time.dateTime));
  for (const [index, form] of [...detail.querySelectorAll(".request-action")].entries()) {
    form.id = "request-action-" + index;
    bindForm("#" + form.id, async (form, data) => {
      const path = requestBase + "/" + encodeURIComponent(detail.dataset.id);
      const action = form.dataset.action;
      if (action === "request_reopen") {
        if (form.dataset.comment !== data.comment) {
          form.dataset.comment = data.comment;
          form.dataset.key = crypto.randomUUID();
        }
        await requestWrite(path + "/reopen-requests", detail.dataset.csrf,
          {cycle: Number(form.dataset.cycle), comment: data.comment}, form.dataset.key);
      } else {
        for (const key of Object.keys(data)) {
          if (data[key] === "") data[key] = null;
        }
        await requestWrite(path + "/transitions", detail.dataset.csrf,
          {...data, action, expected_version: Number(form.dataset.version)});
      }
      window.location.reload();
    });
  }
  for (const [index, form] of [...detail.querySelectorAll(".reopen-decision")].entries()) {
    form.id = "reopen-decision-" + index;
    bindForm("#" + form.id, async (form, data) => {
      await requestWrite(requestBase + "/" + encodeURIComponent(detail.dataset.id) + "/reopen-requests/"
        + encodeURIComponent(form.dataset.id) + "/decision", detail.dataset.csrf,
        {...data, public_reason: data.public_reason || null, expected_version: Number(form.dataset.version)});
      window.location.reload();
    });
  }
}

const staffDialog = document.querySelector("#reception-dialog");
if (staffDialog) {
  const path = requestBase + "/" + encodeURIComponent(detail.dataset.id);
  const csrf = detail.dataset.csrf;
  const control = document.querySelector("#reception-control button");
  const reply = document.querySelector("#reception-reply");
  let handler;
  async function refreshDialogue() {
    const thread = await api(path + "/conversation");
    const history = document.querySelector("#reception-history");
    handler = thread.handler;
    reply.hidden = handler !== staffDialog.dataset.user;
    control.disabled = !!handler && handler !== staffDialog.dataset.user;
    control.textContent = !handler ? "Take over conversation"
      : control.disabled ? "Handled by " + handler : "Return to assistant";
    history.replaceChildren();
    for (const turn of thread.history) {
      const row = document.createElement("p");
      row.textContent = turn.question ? "Guest: " + turn.question : turn.result.message;
      if (turn.result.author === "reception") row.textContent = "Reception: " + turn.result.message;
      history.append(row);
    }
  }
  bindForm("#reception-control", async () => {
    await requestWrite(path + "/conversation/" + (handler ? "resume" : "takeover"), csrf, {});
    window.location.reload();
  });
  bindForm("#reception-reply", async (form, data) => {
    await requestWrite(path + "/conversation-replies", csrf, data);
    form.reset();
    await refreshDialogue();
  });
  refreshDialogue().catch(showRequestError);
  window.setInterval(() => refreshDialogue().catch(showRequestError), 5000);
}
