/* =========================================================================
   OrderCart - app.js
   UI logic for the cosmic dashboard. All heavy lifting happens in Python
   (main_web.py) over the pywebview js_api bridge.
   ========================================================================= */
"use strict";

const $ = (id) => document.getElementById(id);

/* Labels is intentionally parked until the OCR + order-ID extraction work is
   finished.  Flip this to false (and enable the two entry points in
   index.html) when the label feature should go live again. */
const LABELS_UNDER_DEVELOPMENT = true;

/* -------------------------------------------------------------- state */
let isRunning = false;
let isPaused = false;
/* Orders view: "Needs review" filter + inline correction state */
let reviewOnly = false;
let editing = null;   /* { tr, input } while an Order ID cell is being edited */
/* Every row the last load brought in, regardless of the search / review filter. */
let allOrderRows = [];
/* The Orders view is live while it is open: the table re-reads the output file
   every few seconds and the Live indicator spins during each read. */
let ordersRefreshTimer = null;
let ordersLoadSeq = 0;

/* Terminal Pac-Man: one animated line at the foot of both terminal surfaces.
   The frames advance on a timer so the mouth chomps even while OCR blocks. */
const PAC_FRAMES = ["C", "c", "ᗧ", "●"];
const PAC_WIDTH = 28;
const PAC_TICK_MS = 120;
let pacDone = 0;
let pacTotal = 0;
let pacFrame = 0;
let pacTimer = null;

/* ------------------------------------------------ launch splash (4 s) */
/* The title card in ui/index.html (mark + wordmark + one line of copy) is held
   over the whole window for four seconds, then fades out and leaves the DOM.
   It runs on its own timer, so the bridge, the config and the account probes
   all boot underneath it - the splash never gates them and they never gate it.

   The sniff test, in order:
     * SPLASH_HOLD_MS - the four-second confidence beat;
     * BOOT_SPLASH_MIN_MS - a floor so a cached/fast start cannot flash it;
     * BOOT_SPLASH_MAX_MS - the hard cap that always reveals the UI;
     * sessionStorage "splash_shown" - a navigation or hot-reload inside the
       same session skips the wait entirely. */
const BOOT_SPLASH_MIN_MS = 1100;
const BOOT_SPLASH_MAX_MS = 6000;
const SPLASH_HOLD_MS = 4000;
/* Matches the .splash-hide transition in style.css (0.6s ease-out). */
const SPLASH_FADE_MS = 600;
const SPLASH_SESSION_KEY = "splash_shown";
const bootStartedAt = Date.now();

/* Was the card already shown in this session?  Read once, at load, before the
   flag is written - a hot-reload must not restart the four seconds. */
function splashShownBefore() {
  try {
    return sessionStorage.getItem(SPLASH_SESSION_KEY) === "1";
  } catch (err) {
    return false;   /* storage blocked: just show the card */
  }
}

function markSplashShown() {
  try {
    sessionStorage.setItem(SPLASH_SESSION_KEY, "1");
  } catch (err) { /* private mode / disabled storage: nothing to remember */ }
}

const splashSeenBefore = splashShownBefore();
let bootHidden = false;

function hideBootSplash() {
  if (bootHidden) return;
  bootHidden = true;
  /* #startup-splash is the fixed overlay; the inner #boot-splash is the stage
     that carries the mark, so the fade and the removal both hit the overlay. */
  const splash = $("startup-splash") || document.querySelector(".boot-splash");
  if (!splash) return;
  // A first launch holds for the full four seconds; a fast start never dips
  // below the floor, so a warm cache cannot flash the card for 200ms.
  const wait = Math.max(0, Math.max(SPLASH_HOLD_MS, BOOT_SPLASH_MIN_MS) - (Date.now() - bootStartedAt));
  setTimeout(() => {
    splash.classList.add("splash-hide");
    splash.classList.add("boot-done");
    // Take it out of the DOM once the 0.6s fade is over: nothing left to paint
    // or animate in the background, and no invisible layer over the clicks.
    setTimeout(() => splash.remove(), SPLASH_FADE_MS);
  }, wait);
}

/* Decoration only - the card is pure CSS/SVG, so there is no clip to decode and
   nothing to autoplay.  The cap is what guarantees the UI appears even when the
   bridge never calls back. */
function initBootSplash() {
  markSplashShown();
  if (splashSeenBefore) {
    // Same session (a view switch, a hot-reload): the card has already been
    // seen, so it goes without a second four-second wait and without a fade
    // that would read as a glitch.
    bootHidden = true;
    const splash = $("startup-splash") || document.querySelector(".boot-splash");
    if (splash) splash.remove();
    return;
  }
  setTimeout(hideBootSplash, SPLASH_HOLD_MS);
  // Belt and braces: if a paused/throttled timer swallowed the hold, this
  // still reveals the UI.
  setTimeout(hideBootSplash, BOOT_SPLASH_MAX_MS);
}

initBootSplash();

/* --------------------------------------------------------- brand eyes
   The rail mark carries the logo's party trick - the pupils lean towards the
   cursor - without ever leaving the white of the eye (max travel is the gap
   between the sclera and the iris).  The loop parks itself as soon as the
   eyes settle, so an idle window costs nothing; moving the pointer or the
   pointer leaving the window wakes it again.  Reduced motion keeps them
   centred: no loop at all. */
function initBrandEyes() {
  /* Both copies of the mark carry the party trick: the workspace mark and the
     boot splash (the splash leaves the DOM once the bridge is up, and its eyes
     are simply dropped from the loop at that point). */
  const marks = Array.from(document.querySelectorAll(".brand-logo, .boot-logo"));
  if (!marks.length) return;
  /* No prefers-reduced-motion gate: Windows often ships with animation effects
     off, and Chromium then reports reduce - which used to leave the pupils
     frozen.  The eyes track a deliberate pointer, so they stay alive. */

  const eyes = marks
    .map((mark) => Array.from(mark.querySelectorAll(".brand-pupil, .boot-pupil")))
    .reduce((all, list) => all.concat(list), [])
    .map((pupil) => {
      const sclera = pupil.parentElement.querySelector("circle");
      const iris = pupil.querySelector("circle");
      if (!sclera || !iris) return null;
      return {
        pupil,
        sclera,
        /* user units of the 200-wide viewBox, one unit of clearance */
        max: Math.max(
          0,
          parseFloat(sclera.getAttribute("r")) -
          parseFloat(iris.getAttribute("r")) - 1
        ),
        x: 0,
        y: 0,
        tx: 0,
        ty: 0,
      };
    })
    .filter(Boolean);
  if (!eyes.length) return;

  let cursor = null;   /* viewport point the pupils lean towards */
  let running = false;

  function frame() {
    let moving = false;

    eyes.forEach((eye) => {
      /* the boot splash is removed from the DOM once the UI is up */
      if (!eye.sclera.isConnected) return;
      if (cursor) {
        const r = eye.sclera.getBoundingClientRect();
        const dx = cursor.x - (r.left + r.width / 2);
        const dy = cursor.y - (r.top + r.height / 2);
        const d = Math.hypot(dx, dy) || 1;
        const k = Math.min(1, d / (r.width * 1.5)) * eye.max;
        eye.tx = (dx / d) * k;
        eye.ty = (dy / d) * k;
      } else {
        eye.tx = 0;
        eye.ty = 0;
      }

      eye.x += (eye.tx - eye.x) * 0.18;
      eye.y += (eye.ty - eye.y) * 0.18;
      if (Math.abs(eye.tx - eye.x) + Math.abs(eye.ty - eye.y) > 0.04) moving = true;

      /* "px" in a transform on an SVG element means user units, so the same
         numbers keep the pupils inside the eye at every rail size. */
      eye.pupil.style.transform =
        "translate(" + eye.x.toFixed(2) + "px," + eye.y.toFixed(2) + "px)";
    });

    if (moving) requestAnimationFrame(frame);
    else running = false;
  }

  function wake(x, y) {
    cursor = x === null ? null : { x, y };
    if (!running) {
      running = true;
      requestAnimationFrame(frame);
    }
  }

  window.addEventListener("pointermove", (e) => wake(e.clientX, e.clientY), {
    passive: true,
  });
  window.addEventListener("pointerdown", (e) => wake(e.clientX, e.clientY), {
    passive: true,
  });
  document.addEventListener("mouseleave", () => wake(null));
  window.addEventListener("blur", () => wake(null));
}

/* ---------------------------------------------------- log terminal */
/* Build one colourised console line.  Every piece is a text node or a span
   filled with textContent, so a log message can never inject markup. */
function buildTermLine(message) {
  const raw = String(message);
  const line = document.createElement("div");

  let cls = "term-line";
  if (/ERROR|Traceback|crash/i.test(raw) || /\bFAILED\b/.test(raw)) cls += " err";
  else if (/WARN|dry run|REVIEW|TRUNC|needs review/i.test(raw)) cls += " warn";
  else if (/OK\b|Done|finished|complete/i.test(raw)) cls += " ok";
  else if (/^[—–-]\s|^##|^\/\//.test(raw)) cls += " dim";
  line.className = cls;

  let rest = raw;

  // File-log prefix: "2026-11-12 11:36:50,456 INFO    ordercart: ..."
  const prefix = /^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(INFO|WARNING|WARN|ERROR|DEBUG|CRITICAL)\s+([\s\S]*)$/.exec(raw);
  if (prefix) {
    const ts = document.createElement("span");
    ts.className = "term-ts";
    ts.textContent = prefix[1] + " ";
    const lvl = document.createElement("span");
    lvl.className = "term-lvl term-lvl-" + prefix[2].toLowerCase();
    lvl.textContent = prefix[2] + " ";
    line.append(ts, lvl);
    rest = prefix[3];
  }

  // Orchestrator chat prefix: "12988: ..."
  const idMatch = /^(\d{3,})(\s*:\s*)([\s\S]+)$/.exec(rest);
  if (idMatch) {
    const id = document.createElement("span");
    id.className = "term-id";
    id.textContent = idMatch[1];
    const sep = document.createElement("span");
    sep.className = "term-punct";
    sep.textContent = idMatch[2];
    line.append(id, sep);
    rest = idMatch[3];
  }

  // `event=...`, Meesho-band numbers and the status words the seller watches.
  const tokenRe = /(\bevent=[A-Za-z0-9_]+\b|\b\d{6,}\b|\b(?:OK|FAILED|REVIEW|TRUNC|MULTI|WARN|ERROR)\b)/g;
  let last = 0;
  let match;
  while ((match = tokenRe.exec(rest)) !== null) {
    if (match.index > last) {
      line.appendChild(document.createTextNode(rest.slice(last, match.index)));
    }
    const token = match[0];
    const span = document.createElement("span");
    if (token.startsWith("event=")) span.className = "term-event";
    else if (/^\d+$/.test(token)) span.className = "term-oid";
    else span.className = "term-status-" + token.toLowerCase();
    span.textContent = token;
    line.appendChild(span);
    last = match.index + token.length;
  }
  if (last < rest.length) line.appendChild(document.createTextNode(rest.slice(last)));

  return line;
}

function appendLog(message) {
  const term = $("terminal");
  const termLogs = $("terminal-logs");
  const msg = String(message);
  const line = buildTermLine(msg);

  term.appendChild(line);
  if (termLogs) termLogs.appendChild(line.cloneNode(true));
  noteCurrentChat(msg);

  // Keep the terminal from growing without bound (mirrors main_tk's cap).
  while (term.childElementCount > 4000) term.removeChild(term.firstElementChild);
  while (termLogs && termLogs.childElementCount > 4000)
    termLogs.removeChild(termLogs.firstElementChild);

  term.scrollTop = term.scrollHeight;
  if (termLogs) termLogs.scrollTop = termLogs.scrollHeight;
}

/* The prompt/status line at the foot of both terminal surfaces.  It mirrors
   the run controls so the terminal says what the engine is doing even when
   the user is on the Logs view. */
function updateTerminalState() {
  const state = isRunning ? (isPaused ? "paused" : "running") : "idle";
  document.querySelectorAll(".term-status-state").forEach((el) => {
    el.classList.remove("is-idle", "is-running", "is-paused", "is-done");
    el.classList.add("is-" + state);
    el.textContent = state;
  });
}

/* Local clock in the terminal chrome.  Decoration only; a missing element is
   simply skipped. */
function initTerminalChrome() {
  const tick = () => {
    const text = new Date().toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
    document.querySelectorAll(".term-clock").forEach((el) => {
      el.textContent = text;
    });
  };
  tick();
  setInterval(tick, 1000);
  updateTerminalState();
}

/* ------------------------------------------------- dashboard widgets
   Two read-only bits of the Dashboard that make a long run legible: which
   chat the engine is on (parsed from the log — the orchestrator prefixes
   every chat line with "<internal id>: ") and the freshest rows. */
const CHAT_LINE = /^(\d{3,})\s*:\s*(.+)$/;

function noteCurrentChat(message) {
  const id = $("now-chat-id");
  const line = $("now-chat-line");
  if (!id || !line) return;
  const match = CHAT_LINE.exec(String(message || "").trim());
  if (!match) return;
  id.textContent = match[1];
  line.textContent = match[2];
  line.title = match[2];
}

function recentBadgeClass(row) {
  if (rowNeedsReview(row)) {
    return String(row.status || "").toUpperCase() === "FAILED"
      ? "recent-badge r-bad"
      : "recent-badge r-warn";
  }
  return "recent-badge r-ok";
}

/* The newest rows of the output file.  Clicking one opens
   the Orders view with that internal id in the search box. */
function renderRecentOrders() {
  const wrap = $("recent-orders");
  if (!wrap) return;
  wrap.textContent = "";
  const rows = (allOrderRows || []).slice(0, 6);

  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "dim recent-empty";
    empty.textContent = "No orders yet.";
    wrap.appendChild(empty);
    return;
  }

  rows.forEach((row) => {
    const item = document.createElement("div");
    item.className = "recent-row";
    item.title = "Open this order in the Orders view";

    const orderId = String(row.order_id || "").trim();
    const name = String(row.name || "").trim();
    const internalId = String(row.internal_id || "").trim();

    const oid = document.createElement("span");
    oid.className = "recent-oid";
    oid.textContent = orderId || "—";

    const badge = document.createElement("span");
    badge.className = recentBadgeClass(row);
    badge.textContent = orderId ? (row.status || "ok") : "no id";

    const nameEl = document.createElement("span");
    nameEl.className = "recent-name";
    nameEl.textContent = (name ? name + " · " : "") + "#" + internalId;

    item.appendChild(oid);
    item.appendChild(badge);
    item.appendChild(nameEl);
    item.addEventListener("click", () => {
      switchView("orders");
      const search = $("orders-search");
      if (search) { search.value = internalId; filterOrders(); }
    });
    wrap.appendChild(item);
  });
}

/* Prepend a newly extracted order during live collection so the preview
   updates immediately without waiting for the next file poll. */
function prependRecentOrder(order) {
  if (!order || !order.internal_id) return;
  const isDuplicate = allOrderRows.length > 0 &&
    String(allOrderRows[0].internal_id) === String(order.internal_id) &&
    String(allOrderRows[0].order_id || "") === String(order.order_id || "");
  if (!isDuplicate) {
    allOrderRows.unshift(order);
    renderRecentOrders();
  }
}

/* --------------------------------------------------------- KPI updates */
/* 1,204 reads faster than 1204 — Indian digit grouping (1,20,400). */
function countText(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("en-IN") : String(value);
}

function updateStats(total, success, failed) {
  $("kpi-total").textContent = countText(total);
  $("kpi-success").textContent = countText(success);
  $("kpi-failed").textContent = countText(failed);
  // The KPI card borrows the amber accent only when there is something to
  // review — a clean run must not look like a warning.
  const reviewCard = $("kpi-review-card");
  if (reviewCard) reviewCard.classList.toggle("has-risk", Number(failed) > 0);
  // The nav column carries the same count next to "Needs review".
  wpSetCount("wp-review-count", failed);
}

/* Terminal Pac-Man render helpers: the shared state is painted into whatever
   terminal surface is on screen. */
function pacElements() {
  return [$("term-pac"), $("term-pac-logs")].filter(Boolean);
}

function paintPacman() {
  const pct = pacTotal > 0
    ? Math.min(100, Math.round((pacDone / pacTotal) * 100))
    : 0;
  const eaten = Math.round((PAC_WIDTH * pct) / 100);
  const track = "-".repeat(eaten) + "•".repeat(PAC_WIDTH - eaten);
  const chomp = pacFrame % 2 === 1;
  const meta = pacTotal > 0
    ? pacDone + "/" + pacTotal + " " + pct + "%"
    : pacDone + " processed";
  pacElements().forEach((el) => {
    const f = el.querySelector(".term-pac-face");
    const t = el.querySelector(".term-pac-track");
    const m = el.querySelector(".term-pac-meta");
    if (f) f.classList.toggle("is-chomp", chomp);
    if (t) t.textContent = track;
    if (m) m.textContent = meta;
    el.classList.toggle("is-done", pacTotal > 0 && pacDone >= pacTotal);
  });
}

function setPacmanVisible(show) {
  pacElements().forEach((el) => {
    el.hidden = !show;
  });
}

function startPacmanLoop() {
  if (pacTimer) return;
  pacTimer = setInterval(() => {
    if (!isRunning) return;
    pacFrame = (pacFrame + 1) % PAC_FRAMES.length;
    paintPacman();
  }, PAC_TICK_MS);
}

function stopPacmanLoop() {
  if (!pacTimer) return;
  clearInterval(pacTimer);
  pacTimer = null;
}

function updateProgress(index, total, elapsed) {
  const card = $("progress-card");
  const fill = $("progress-fill");
  const text = $("progress-text");
  if (!card || !fill || !text) return;

  const done = Math.max(0, parseInt(index, 10) || 0);
  const all = Math.max(0, parseInt(total, 10) || 0);
  pacDone = done;
  pacTotal = all;
  paintPacman();
  const pct = all > 0 ? Math.min(100, Math.round((done / all) * 100)) : 0;
  const elapsedSec = parseFloat(elapsed) || 0;

  fill.style.width = pct + "%";

  // Format elapsed time
  let timeStr = "";
  if (elapsedSec > 0) {
    const mins = Math.floor(elapsedSec / 60);
    const secs = Math.floor(elapsedSec % 60);
    if (mins > 0) {
      timeStr = "  ·  " + mins + "m " + secs + "s";
    } else {
      timeStr = "  ·  " + secs + "s";
    }
  }

  text.textContent = all > 0
    ? done + " / " + all + "  ·  " + pct + "%" + timeStr
    : done + " processed" + timeStr;
  card.hidden = false;
  card.classList.toggle("done", all > 0 && done >= all);
}

/* -------------------------------------------------------- orders table */
const BADGE_CLASS = {
  ok: "badge badge-ok",
  failed: "badge badge-failed",
  trunc: "badge badge-trunc",
  partial: "badge badge-partial",
  missing: "badge badge-missing",
  name: "badge badge-name",
  addr: "badge badge-addr",
  // The stored CSV statuses for a name / address fallback row.
  fallback_name: "badge badge-name",
  fallback_address: "badge badge-addr",
  // A chat the app refuses to guess on (its title holds several order ids).
  review: "badge badge-review",
};
function badgeClass(status) {
  return BADGE_CLASS[String(status).toLowerCase()] || "badge badge-other";
}

function makeCell(cls, text) {
  const td = document.createElement("td");
  if (cls) td.className = cls;
  td.textContent = text;
  return td;
}

/* --------------------------------------------------------------------
   Review filter: a row needs review when the run flagged it
   ambiguous / partial / repeat-chat, or when it persisted as TRUNC: / FAILED.
   -------------------------------------------------------------------- */
function rowNeedsReview(row) {
  const status = String(row.status || "").trim().toUpperCase();
  const orderId = String(row.order_id || "").trim().toUpperCase();
  return (
    row.ambiguous === true ||
    row.partial === true ||
    status === "TRUNC" ||
    status === "FAILED" ||
    status === "REVIEW" ||
    orderId.startsWith("TRUNC:")
  );
}

function updateReviewCount(n) {
  const el = $("review-count");
  if (el) el.textContent = String(n);
}

/* How many orders the list holds (and how many the filters leave visible). */
function updateOrdersTotal(n, total) {
  const el = $("orders-total");
  if (!el) return;
  const count = Number(n) || 0;
  const all = Number(total) || 0;
  el.textContent = all && all !== count
    ? count + " of " + all + " orders"
    : (count === 1 ? "1 order" : count + " orders");
}

/* The Order ID cell: value + copy + inline correction button (rewritten by
   the editor while a correction is in flight — see fillOrderCell). */
/* Every row is editable — including a collapsed MULTI row and a row whose
   Order ID is still "—".  The editor pins by the row's own primary key
   (`row_key`), so there is no ambiguity for the backend to refuse. */

function fillOrderCell(td, tr) {
  td.textContent = "";
  const val = document.createElement("span");
  val.className = "order-val";
  const currentId = String(tr.dataset.orderId || "").trim();
  /* An id-less chat (FAILED / a name or address fallback) shows "—".  That
     dash is a real edit target: the seller fills exactly those rows by hand.
     The span carries the click handler; the empty state is only a hint. */
  val.textContent = currentId || "—";
  if (!currentId) {
    val.classList.add("is-empty");
    val.title = "Add an Order ID — click to enter one";
  }
  td.appendChild(val);

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "row-edit";
  copyBtn.title = "Copy this row (internal id, order id, name, address)";
  copyBtn.setAttribute(
    "aria-label",
    "Copy row for internal id " + (tr.dataset.internalId || "?")
  );
  copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i>';
  copyBtn.addEventListener("click", () => copyRow(tr));
  td.appendChild(copyBtn);

  const editBtn = document.createElement("button");
  editBtn.type = "button";
  editBtn.className = "row-edit";
  editBtn.title = currentId ? "Correct this Order ID" : "Add an Order ID";
  editBtn.setAttribute(
    "aria-label",
    "Correct Order ID for internal id " + (tr.dataset.internalId || "?")
  );
  editBtn.innerHTML = '<i class="fa-solid fa-pen"></i>';
  if (!currentId) editBtn.classList.add("row-edit-empty");
  editBtn.addEventListener("click", () => startRowEdit(tr));
  td.appendChild(editBtn);

  val.addEventListener("click", () => {
    if (editing) return;
    startRowEdit(tr);
  });
}

/* Name and Address are editable too: the cell carries the value, a copy
   button and a pencil, exactly like the Order ID cell.  A click on the value
   itself opens the same editor (no need to hunt for the tiny pencil). */
function fillFieldCell(field, tr) {
  const td = document.createElement("td");
  td.className = "cell-" + field;
  const raw = field === "address"
    ? String(tr.dataset.rawAddress || "")
    : String(tr.dataset[field] || "");
  const shown = field === "address"
    ? raw.split("|").map((part) => part.trim()).filter(Boolean).join(", ")
    : raw;
  const empty = !shown;
  const label = field === "name" ? "Name" : "Address";

  const val = document.createElement("span");
  val.className = "field-val";
  val.textContent = shown || "—";
  if (empty) {
    val.classList.add("is-empty");
    val.title = "No " + label + " yet — click to add one";
  } else {
    val.title = shown;
  }
  td.appendChild(val);

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "row-edit";
  copyBtn.title = "Copy this row (internal id, order id, name, address)";
  copyBtn.setAttribute(
    "aria-label", "Copy row for internal id " + (tr.dataset.internalId || "?")
  );
  copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i>';
  copyBtn.addEventListener("click", () => copyRow(tr));
  td.appendChild(copyBtn);

  const editBtn = document.createElement("button");
  editBtn.type = "button";
  editBtn.className = "row-edit";
  if (empty) editBtn.classList.add("row-edit-empty");
  editBtn.title = empty
    ? "Add a " + label
    : "Correct this " + label;
  editBtn.setAttribute(
    "aria-label",
    (empty ? "Add " : "Correct ") + field
      + " for internal id " + (tr.dataset.internalId || "?")
  );
  editBtn.innerHTML = '<i class="fa-solid fa-pen"></i>';
  editBtn.addEventListener("click", () => startFieldEdit(tr, field));
  td.appendChild(editBtn);

  /* Both the dash and the blank space around it open the editor.  The pencil
     is a subtle always-visible affordance on empty cells; nothing here reads
     or toggles the row's checkbox. */
  val.addEventListener("click", () => {
    if (editing) return;
    startFieldEdit(tr, field);
  });
  td.addEventListener("click", (e) => {
    if (e.target === td && !editing) startFieldEdit(tr, field);
  });
  return td;
}

function rowDate(row, mode) {
  const raw = mode === "order"
    ? row.timestamp
    : (row.last_scanned || row.timestamp);
  return String(raw || "").trim().slice(0, 10);
}

function dateMode() {
  const el = $("orders-date-mode");
  return el && el.value === "order" ? "order" : "last";
}

/* --------------------------------------------------------------------
   Row ticks — the tick box in the first column is what Delete acts on.
   The amber row highlight and the box are one state (`row-selected`), so
   a row clicked, ticked or reached with J / K looks the same.  The header
   box ticks every *visible* row and goes indeterminate on a partial pick.
   -------------------------------------------------------------------- */
function isRowSelected(tr) {
  return Boolean(tr) && tr.classList.contains("row-selected");
}

function rowCheckbox(tr) {
  return tr ? tr.querySelector("input.row-check") : null;
}

function setRowSelected(tr, on) {
  if (!tr || tr.classList.contains("table-empty")) return;
  tr.classList.toggle("row-selected", Boolean(on));
  const box = rowCheckbox(tr);
  if (box) box.checked = Boolean(on);
}

function selectedRows() {
  return Array.from(document.querySelectorAll("#orders-tbody tr.row-selected"))
    .filter((tr) => !tr.classList.contains("table-empty"));
}

/* The tick cell built for every order row. */
function makeSelectCell(tr, internalId) {
  const td = document.createElement("td");
  td.className = "cell-select";

  const box = document.createElement("input");
  box.type = "checkbox";
  box.className = "row-check";
  box.checked = isRowSelected(tr);
  box.title = "Tick this order — Delete removes the ticked rows";
  box.setAttribute(
    "aria-label",
    "Select the order of internal id " + (internalId || "?")
  );
  box.addEventListener("change", () => {
    tr.classList.toggle("row-selected", box.checked);
    updateSelectionState();
  });

  td.appendChild(box);
  return td;
}

/* Keep the header box, the "N selected" pill and Delete in step. */
function updateSelectionState() {
  const rows = visibleOrderRows();
  const picked = selectedRows().length;
  const all = $("orders-select-all");
  if (all) {
    all.disabled = rows.length === 0;
    all.checked = rows.length > 0 && picked === rows.length;
    all.indeterminate = picked > 0 && picked < rows.length;
  }

  const pill = $("orders-selected");
  if (pill) {
    pill.textContent = picked + " selected";
    pill.hidden = picked === 0;
  }

  updateDeleteState();
}

/* Header tick box: every row the filters leave visible, nothing else. */
function onOrdersSelectAll() {
  const box = $("orders-select-all");
  const on = Boolean(box && box.checked);
  visibleOrderRows().forEach((tr) => setRowSelected(tr, on));
  updateSelectionState();
}

function renderOrderRow(row) {
  const tr = document.createElement("tr");
  tr.dataset.search = [row.internal_id, row.order_id, row.name, row.address, row.status]
    .join(" ").toLowerCase();

  const internalId = String(row.internal_id || "").trim();
  const orderId = String(row.order_id || "").trim();
  const name = String(row.name || "").trim();
  // The CSV stores a multi-line address with "|" separators.
  const rawAddress = String(row.address || "").trim();
  const address = rawAddress.split("|")
    .map((part) => part.trim()).filter(Boolean).join(", ");

  tr.dataset.internalId = internalId;
  /* The row's primary key in SQLite.  All editors send it, so a save finds
     this exact row even when the Order ID is blank or the chat is a MULTI. */
  tr.dataset.rowKey = String(row.row_key || "").trim();
  tr.dataset.orderId = orderId;
  tr.dataset.status = String(row.status || "").trim().toUpperCase();
  tr.dataset.name = name;
  tr.dataset.address = address;
  tr.dataset.rawAddress = rawAddress;
  tr.dataset.review = rowNeedsReview(row) ? "1" : "0";
  tr.dataset.reviewReason = String(row.review_reason || "").trim();
  /* Two dates for the two filter modes: when the row was first written
     ("order") and when its chat was last scanned ("last", from the state DB;
     older rows fall back to the row timestamp). */
  tr.dataset.dateOrder = String(row.timestamp || "").trim().slice(0, 10);
  tr.dataset.dateLast = rowDate(row, "last");
  tr.dataset.date = tr.dataset.dateOrder;

  tr.appendChild(makeSelectCell(tr, internalId));
  tr.appendChild(makeCell("cell-id", internalId || "—"));

  const orderTd = document.createElement("td");
  orderTd.className = "cell-order";
  /* Clicking the empty space of the cell (not a button) is the same as
     clicking the dash: a FAILED row is meant to be filled by the seller.  The
     listener is attached to the <td> once, so rebuilding the cell on cancel
     can never stack a second handler. */
  orderTd.addEventListener("click", (e) => {
    if (e.target === orderTd && !editing) {
      startRowEdit(tr);
    }
  });
  fillOrderCell(orderTd, tr);
  tr.appendChild(orderTd);

  const nameTd = fillFieldCell("name", tr);
  tr.appendChild(nameTd);

  const addressTd = fillFieldCell("address", tr);
  tr.appendChild(addressTd);

  const statusTd = document.createElement("td");
  statusTd.className = "cell-status";
  const badge = document.createElement("span");
  badge.className = badgeClass(row.status);
  badge.textContent = statusLabel(row.status);
  statusTd.appendChild(badge);

  /* The typed review flag ("MULTI: names differ" / "MULTI: name missing" /
     "MULTI: no name"): a small amber chip so the row says *which* check it
     needs, not just that it needs one. */
  const reason = String(row.review_reason || "").trim();
  if (reason) {
    const note = document.createElement("span");
    note.className = "review-note";
    note.textContent = reason;
    note.title = reason + " - open this chat and check the orders";
    statusTd.appendChild(note);
  }
  tr.appendChild(statusTd);
  tr.appendChild(makeActionsCell(tr));

  return tr;
}

/* The status column reads a short word, not the file's storage value
   (``FALLBACK_NAME`` is a name fallback, ``REVIEW`` a repeat-chat flag). */
const STATUS_LABEL = {
  OK: "OK",
  FAILED: "FAILED",
  TRUNC: "TRUNC",
  REVIEW: "REVIEW",
  FALLBACK_NAME: "NAME",
  FALLBACK_ADDRESS: "ADDRESS",
  UNKNOWN: "—",
};
function statusLabel(status) {
  const raw = String(status || "").trim();
  return STATUS_LABEL[raw.toUpperCase()] || raw || "—";
}

/* The right-hand Actions cell: one quiet ``⋯`` that opens the row editor for
   Order ID, Name and Address.  The pencil inside the Order ID cell stays as
   the fast path for a single field. */
function makeActionsCell(tr) {
  const td = document.createElement("td");
  td.className = "cell-actions";

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "row-actions";
  btn.textContent = "\u22EF";
  btn.title = "Edit order id, name and address";
  btn.disabled = false;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    startRowEditor(tr);
  });
  btn.setAttribute(
    "aria-label",
    "Edit the row of internal id " + (tr.dataset.internalId || "?")
  );
  td.appendChild(btn);
  return td;
}

/* The Orders table is read by internal id, highest first.

   ``Api.get_orders`` answers newest-scanned first (the Dashboard's "Latest
   orders" card needs that), but a run with several chat workers writes rows
   in completion order: 1950, 1948, 1945, 1949… looked shuffled.  Internal ids
   grow over time, so id-descending is also chronological and a reprocessed
   old chat no longer jumps to the top.  Multi-order rows of one chat share
   the id and keep their file order (the sort is stable). */
function sortOrdersForTable(rows) {
  const asNumber = (row) => {
    const raw = String(row.internal_id || "").trim();
    return /^\d+$/.test(raw) ? Number(raw) : null;
  };
  return rows.slice().sort((a, b) => {
    const na = asNumber(a);
    const nb = asNumber(b);
    if (na !== null && nb !== null) return nb - na;
    if (na !== null) return -1;      // numeric ids above named ones
    if (nb !== null) return 1;
    return String(b.internal_id || "").localeCompare(String(a.internal_id || ""));
  });
}

/* A run can skip internal ids (no chat, or no order).  Up to nine missing ids
   get one quiet placeholder each, so the internal-id column stays in step
   with the seller's Notepad++ gutter.  Ten or more collapse into ONE compact
   separator: a 500-id hole must not push the real orders off screen.  The
   Notepad export never uses this helper — it pads every single line so line
   N always means chat N (see Api._selected_notepad_lines). */
const GAP_COLLAPSE_AT = 10;

function renderGapRow(id, count, from, to) {
  const collapsed = Number(count) >= GAP_COLLAPSE_AT;
  const tr = document.createElement("tr");
  tr.className = "gap-row" + (collapsed ? " is-collapsed" : "");
  tr.dataset.gap = "1";
  if (collapsed) tr.dataset.gapCollapsed = String(count);
  for (let i = 0; i < 7; i++) {
    const td = document.createElement("td");
    if (i === 1) {
      const span = document.createElement("span");
      span.className = "gap-id" + (collapsed ? " is-collapsed" : "");
      span.textContent = collapsed
        ? count + " IDs hidden (" + from + "–" + to + ")"
        : String(id);
      if (collapsed) {
        span.title = "Internal ids " + from + " to " + to
          + " are not in this list — the Notepad export keeps their blank lines";
      }
      td.appendChild(span);
    }
    tr.appendChild(td);
  }
  return tr;
}

function renderOrders(rows) {
  /* An open editor is a draft the seller is still typing: capture it before
     the table is rebuilt and put it back afterwards, so a background refresh
     (a run finishing, a save elsewhere) can never eat the keystrokes. */
  const draft = captureOpenEditor();
  const tbody = $("orders-tbody");
  tbody.innerHTML = "";
  editing = null;          // the table was rebuilt — no cell is open any more
  clearRowSelection();
  allOrderRows = Array.isArray(rows) ? rows.slice() : [];
  populateDateFilter(allOrderRows);
  updateOrdersTotal(allOrderRows.length);
  renderRecentOrders();

  if (!rows || !rows.length) {
    const tr = document.createElement("tr");
    tr.className = "table-empty";
    tr.appendChild(makeCell("", "No orders yet — press RUN on the Dashboard."));
    tr.firstElementChild.colSpan = 7;
    tbody.appendChild(tr);
    updateReviewCount(0);
    return;
  }

  let reviewCount = 0;
  const sorted = sortOrdersForTable(rows);
  const asId = (value) => {
    const raw = String(value || "").trim();
    return /^\d+$/.test(raw) ? Number(raw) : NaN;
  };
  sorted.forEach((row, index) => {
    const tr = renderOrderRow(row);
    if (tr.dataset.review === "1") reviewCount += 1;
    tbody.appendChild(tr);
    const currentId = asId(row.internal_id);
    const nextId = sorted[index + 1] ? asId(sorted[index + 1].internal_id) : NaN;
    if (!Number.isFinite(currentId) || !Number.isFinite(nextId)) return;
    const gap = currentId - nextId - 1;
    if (gap <= 0) return;
    if (gap >= GAP_COLLAPSE_AT) {
      tbody.appendChild(
        renderGapRow(nextId + 1, gap, nextId + 1, currentId - 1)
      );
      return;
    }
    for (let missing = currentId - 1; missing > nextId; missing--) {
      tbody.appendChild(renderGapRow(missing, 1));
    }
  });
  if (draft) restoreOpenEditor(draft);
  updateReviewCount(reviewCount);
  filterOrders();
}

function setOrdersRefreshing(on) {
  const live = $("orders-live");
  if (live) live.classList.toggle("is-refreshing", Boolean(on));
}

async function loadOrders() {
  /* A live poll or a run ending is never allowed to rebuild the table under
     an open editor: that would destroy the input node and every keystroke in
     it.  The edit's own save path refreshes the table once it is confirmed.
     Same rule inside the await: a poll submitted just before a save can
     resolve after it, and the old snapshot would repaint the table over the
     correction - so the seq / editing guards are re-checked after the bridge
     answers, before anything is painted. */
  if (editing) return;
  const seq = ++ordersLoadSeq;
  setOrdersRefreshing(true);
  try {
    const result = await callBridge((a) => a.get_orders());
    if (seq !== ordersLoadSeq || editing) return;
    renderOrders(result);
    const el = $("orders-updated");
    if (el) {
      el.textContent = "updated " + new Date().toLocaleTimeString([], {
        hour: "2-digit", minute: "2-digit", second: "2-digit",
      });
    }
  } finally {
    if (seq === ordersLoadSeq) setOrdersRefreshing(false);
  }
}

/* Paint a confirmed server-side result (save / delete).  A newer poll may be
   in flight: bump ``ordersLoadSeq`` so that poll's stale snapshot cannot
   repaint the table over this fresher answer. */
function applyServerOrders(result) {
  if (!Array.isArray(result)) { loadOrders(); return; }
  ordersLoadSeq++;
  renderOrders(result);
}

/* The date filter is filled from the dates actually in the file, so it
   never offers an empty date.  The current selection survives a refresh.
   "Last scanned" uses the state DB's processed timestamp, so a re-scan of
   an already-saved order still shows up under today's date. */
function populateDateFilter(rows) {
  const sel = $("orders-date");
  if (!sel) return;
  const mode = dateMode();
  const counts = new Map();
  (rows || []).forEach((row) => {
    const date = rowDate(row, mode);
    if (date) counts.set(date, (counts.get(date) || 0) + 1);
  });
  const previous = new Set(
    Array.from(sel.selectedOptions || []).map((option) => option.value).filter(Boolean)
  );
  sel.innerHTML = "";
  sel.add(new Option("Select a date to export", ""));
  // One positional list for the whole file: line N = internal chat N,
  // blank lines kept in the gaps (same rule as a single-date export).
  sel.add(new Option("All data (all dates)", "__all__"));
  Array.from(counts.keys()).sort().reverse().forEach((date) => {
    sel.add(new Option(date + " (" + counts.get(date) + ")", date));
  });
  // A refresh keeps every date that is still in the file.
  Array.from(sel.options).forEach((option) => {
    option.selected = Boolean(option.value) && previous.has(option.value);
  });
}

/* The Orders view is live while it is open, whether or not a run is active.
   An open inline edit or a selected row is never clobbered. */
const ORDERS_LIVE_MS = 5000;

function startOrdersLiveRefresh() {
  if (ordersRefreshTimer) return;
  ordersRefreshTimer = setInterval(() => {
    const view = $("view-orders");
    if (!view || view.classList.contains("hidden")) {
      stopOrdersLiveRefresh();
      return;
    }
    if (editing) return;
    if (document.querySelector("#orders-tbody tr.row-selected")) return;
    loadOrders();
    if (isRunning) refreshFailedCount();
  }, ORDERS_LIVE_MS);
}

function stopOrdersLiveRefresh() {
  if (ordersRefreshTimer) {
    clearInterval(ordersRefreshTimer);
    ordersRefreshTimer = null;
  }
}

/* How many pictures the last run put into the failed/ folder. */
async function refreshFailedCount() {
  await callBridge(async (a) => {
    const info = await a.get_failed_info();
    const el = $("failed-count");
    if (el && info) el.textContent = String(info.count || 0);
  });
}

function filterOrders() {
  const term = $("orders-search").value.trim().toLowerCase();
  const dates = new Set(selectedOrderDates());
  const mode = dateMode();
  let visible = 0;
  document.querySelectorAll("#orders-tbody tr").forEach((tr) => {
    if (tr.classList.contains("table-empty")) return;
    if (tr.classList.contains("row-editor")) return;   // never hidden mid-edit
    if (tr.dataset.gap === "1") {
      tr.classList.toggle("hidden", Boolean(term || reviewOnly || dates.size));
      return;
    }
    const matchTerm = !term || (tr.dataset.search || "").includes(term);
    const matchReview = !reviewOnly || tr.dataset.review === "1";
    const rowDateValue = mode === "order" ? tr.dataset.dateOrder : tr.dataset.dateLast;
    const matchDate = dates.size === 0 || dates.has("__all__") || dates.has(rowDateValue || "");
    /* The row an editor is open on is never hidden: hiding it would leave the
       editor dangling under an invisible row (and the seller's draft with it). */
    const show = (matchTerm && matchReview && matchDate) ||
      Boolean(editing && editing.tr === tr);
    tr.classList.toggle("hidden", !show);
    if (show) visible += 1;
  });
  updateOrdersTotal(visible, allOrderRows.length);
  // A row hidden by the new filter is not deleted by accident: drop its tick.
  document.querySelectorAll("#orders-tbody tr.row-selected").forEach((tr) => {
    if (tr.classList.contains("hidden")) setRowSelected(tr, false);
  });
  updateSelectionState();
}

function toggleReviewFilter() {
  reviewOnly = !reviewOnly;
  const btn = $("btn-review-filter");
  btn.classList.toggle("active", reviewOnly);
  btn.setAttribute("aria-pressed", String(reviewOnly));
  filterOrders();
  appendLog(
    reviewOnly
      ? "— Orders: showing rows that need review —"
      : "— Orders: showing all rows —"
  );
}

/* --------------------------------------------------------------------
   Copy a single row, and export the list in the chosen format.
   -------------------------------------------------------------------- */
function rowToLine(row) {
  return [
    String(row.internal_id || "").trim(),
    String(row.order_id || "").trim(),
    String(row.name || "").trim(),
    String(row.address || "").trim(),
  ].join("\t");
}

/* Copy a block of text to the clipboard: the browser API first, the old
   execCommand route second, the Python side (which owns the Windows
   clipboard) last. */
async function copyText(text, label) {
  const payload = String(text || "");
  if (!payload.trim()) {
    appendLog("ERROR: there is nothing to copy.");
    return false;
  }

  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(payload);
      appendLog("✓ " + (label || "Text") + " copied to the clipboard.");
      return true;
    }
  } catch (err) { /* the API can be blocked — try the next route */ }

  try {
    const area = document.createElement("textarea");
    area.value = payload;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    if (ok) {
      appendLog("✓ " + (label || "Text") + " copied to the clipboard.");
      return true;
    }
  } catch (err) { /* fall through to the Python route */ }

  const res = await callBridge((a) => a.copy_to_clipboard(payload));
  if (res && res.ok) {
    appendLog("✓ " + (label || "Text") + " copied to the clipboard.");
    return true;
  }
  appendLog("ERROR: could not copy to the clipboard.");
  return false;
}

function copyRow(tr) {
  if (!tr) return;
  const line = rowToLine({
    internal_id: tr.dataset.internalId || "",
    order_id: tr.dataset.orderId || "",
    name: tr.dataset.name || "",
    address: tr.dataset.address || "",
  });
  copyText(line, "Row");
}

/* The seller pressed Export before choosing a date: say it in the log *and*
   point at the control, so the fix is one click away. */
function promptForDate(action) {
  appendLog("ERROR: select a date before " + action + ".");
  const select = $("orders-date");
  const wrap = select && select.closest ? select.closest(".cs") : null;
  const target = wrap || select;
  if (!target) return;
  target.classList.add("needs-date");
  const trigger = wrap ? wrap.querySelector(".cs-trigger") : null;
  if (trigger && typeof trigger.focus === "function") trigger.focus();
  window.setTimeout(() => target.classList.remove("needs-date"), 1600);
}

function selectedOrderDates() {
  const select = $("orders-date");
  if (!select) return [];
  const picked = Array.from(select.selectedOptions || [])
    .map((option) => String(option.value || "").trim())
    .filter(Boolean);
  return Array.from(new Set(picked));
}

function clearDateWarning() {
  const select = $("orders-date");
  const wrap = select && select.closest ? select.closest(".cs") : null;
  const target = wrap || select;
  if (target) target.classList.remove("needs-date");
}

async function onExport(format) {
  const selected = selectedRows();
  if (selected.length) {
    clearDateWarning();
    const rows = selected.map((tr) => ({
      internal_id: tr.dataset.internalId || "",
      order_id: tr.dataset.orderId || "",
      name: tr.dataset.name || "",
      address: tr.dataset.rawAddress || tr.dataset.address || "",
      status: tr.dataset.status || "",
      source: "",
      confidence: "",
      account: "",
    }));
    const res = await callBridge((a) => a.export_selected_orders(format, rows));
    if (res && res.ok) {
      appendLog("✓ Exported " + res.rows + " selected order(s) to " + res.path);
    } else {
      appendLog("ERROR: export failed — " + ((res && res.error) || "unknown error"));
    }
    return;
  }
  const idRange = exportIdRange();
  const isNotepad = format === "notepad" || format === "txt";
  let dates = isNotepad ? selectedOrderDates() : [];
  if (isNotepad && !dates.length && !idRange) {
    promptForDate("exporting to Notepad++");
    return;
  }
  if (isNotepad && !dates.length && idRange) dates = ["__all__"];
  clearDateWarning();
  const mode = dateMode();
  const account = exportAccount();
  const res = await callBridge((a) => a.export_orders_as(format, dates, mode, account, idRange));
  if (res && res.ok) {
    const files = res.files || [{ path: res.path, rows: res.rows }];
    files.forEach((file) => appendLog("✓ Exported " + file.rows + " order(s) to " + file.path));
  } else {
    appendLog("ERROR: export failed — " + ((res && res.error) || "unknown error"));
  }
}

function exportAccount() {
  const input = $("export-account");
  return input && input.value ? input.value.trim() : "";
}

function exportIdRange() {
  const from = $("export-range-from");
  const to = $("export-range-to");
  const low = from && from.value.trim() ? from.value.trim() : null;
  const high = to && to.value.trim() ? to.value.trim() : null;
  if (low === null && high === null) return null;
  return [low, high];
}

function exportFormat() {
  const select = $("export-format");
  return select && select.value ? select.value : "xlsx";
}

function syncExportControl() {
  const btn = $("btn-export");
  if (!btn) return;
  btn.title = exportFormat() === "notepad"
    ? "Export the selected date as a line-aligned Notepad list"
    : "Export the whole list to an Excel workbook";
}

function onExportSelected() {
  return onExport(exportFormat());
}

/* --- merge an old Notepad list with our order IDs -----------------------
   The seller uploads the old positional file (line N = internal chat N),
   picks a scope (dates / all / a chat-id range), checks for duplicate raw
   numbers and exports one merged positional list.  Nothing is written to
   disk until the warning has been acknowledged. */
let mergeText = "";
let mergeFileName = "";

function mergeScope() {
  const sel = $("merge-dates");
  const dates = sel
    ? Array.from(sel.selectedOptions || [])
        .map((o) => String(o.value || "").trim())
        .filter(Boolean)
    : [];
  const fromEl = $("merge-range-from");
  const toEl = $("merge-range-to");
  const from = fromEl && fromEl.value.trim() ? fromEl.value.trim() : null;
  const to = toEl && toEl.value.trim() ? toEl.value.trim() : null;
  const modeEl = $("merge-date-mode");
  const range = from || to ? [from, to] : null;
  let scopeLabel = "all dates";
  if (dates.length && !(dates.length === 1 && dates[0] === "__all__")) {
    scopeLabel = dates.length + " dates";
  }
  if (range) {
    scopeLabel += ", chat id " + (range[0] || "any") + "–" + (range[1] || "any");
  }
  return {
    dates,
    mode: modeEl && modeEl.value === "order" ? "order" : "last",
    range,
    label: scopeLabel,
  };
}

function populateMergeDates(rows) {
  const sel = $("merge-dates");
  if (!sel) return;
  const modeEl = $("merge-date-mode");
  const mode = modeEl && modeEl.value === "order" ? "order" : "last";
  const counts = new Map();
  (rows || []).forEach((row) => {
    const date = rowDate(row, mode);
    if (date) counts.set(date, (counts.get(date) || 0) + 1);
  });
  const previous = new Set(
    Array.from(sel.selectedOptions || []).map((o) => o.value).filter(Boolean)
  );
  sel.innerHTML = "";
  sel.add(new Option("Select a date", ""));
  sel.add(new Option("All data (all dates)", "__all__"));
  Array.from(counts.keys()).sort().reverse().forEach((date) => {
    sel.add(new Option(date + " (" + counts.get(date) + ")", date));
  });
  Array.from(sel.options).forEach((option) => {
    option.selected = Boolean(option.value) && previous.has(option.value);
  });
}

function showMergeEmpty() {
  const empty = $("merge-empty");
  const report = $("merge-report");
  if (empty) empty.classList.remove("hidden");
  if (report) report.classList.add("hidden");
}

function renderMergeReading(res, scope) {
  const host = $("merge-reading");
  if (!host) return;
  host.textContent = "";

  const title = document.createElement("div");
  title.className = "merge-reading-title";
  title.textContent = "Reading your numbers";
  host.appendChild(title);

  const table = document.createElement("table");
  table.className = "merge-reading-table";
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["Chip", "Meaning"].forEach((text) => {
    const th = document.createElement("th");
    th.textContent = text;
    headRow.appendChild(th);
  });
  head.appendChild(headRow);
  table.appendChild(head);

  const body = document.createElement("tbody");
  const name = mergeFileName || "your old file";
  const rows = [
    [res.uploaded_count + " uploaded",
     res.uploaded_count + " non-empty lines in your old " + name],
    [res.our_count + " our IDs",
     res.our_count + " chat IDs with values in " + (scope ? scope.label : "the selected scope")],
    [res.merged_count + " merged",
     "Final count of filled lines — not " + res.uploaded_count + " + " + res.our_count],
    [res.highest_id + " highest chat",
     "The largest internal chat ID found, so the file is padded to line " + res.highest_id],
  ];
  rows.forEach(([chip, meaning]) => {
    const tr = document.createElement("tr");
    const chipCell = document.createElement("td");
    const strong = document.createElement("strong");
    strong.textContent = chip;
    chipCell.appendChild(strong);
    const meaningCell = document.createElement("td");
    meaningCell.textContent = meaning;
    tr.append(chipCell, meaningCell);
    body.appendChild(tr);
  });
  table.appendChild(body);
  host.appendChild(table);

  const why = document.createElement("div");
  why.className = "merge-reading-why";
  const heading = document.createElement("h4");
  heading.textContent = "Why " + res.uploaded_count + " + " + res.our_count +
    " = " + res.merged_count + ", not " + (res.uploaded_count + res.our_count);
  why.appendChild(heading);
  const para = document.createElement("p");
  const b = res.breakdown || {};
  para.textContent =
    "The merge is keyed by internal chat id, not appended. Your " + res.uploaded_count +
    " old lines and " + res.our_count + " from the app point at chat numbers — " +
    (b.same_value || 0) + " are the same chat with the same value, " +
    (b.old_only || 0) + " are old-only, " + (b.app_only || 0) + " are app-only and " +
    (b.conflicts || 0) + " conflict. Only distinct chat ids get a line, and line N is always " +
    "chat N, so the file is padded to line " + res.highest_id + " with blank lines in the gaps.";
  why.appendChild(para);
  host.appendChild(why);
}

function renderMergeReport(res, scope) {
  const empty = $("merge-empty");
  const report = $("merge-report");
  if (empty) empty.classList.add("hidden");
  if (report) report.classList.remove("hidden");

  const stats = $("merge-stats");
  if (stats) {
    stats.textContent = "";
    [
      ["old file lines", res.uploaded_count],
      ["from app chats", res.our_count],
      ["filled lines", res.merged_count],
      ["padded to line", res.highest_id],
      ["total lines", res.total_lines],
    ].forEach(([label, value]) => {
      const chip = document.createElement("span");
      chip.className = "merge-stat";
      const strong = document.createElement("strong");
      strong.textContent = String(value == null ? "—" : value);
      chip.append(strong, document.createTextNode(" " + label));
      stats.appendChild(chip);
    });
  }

  renderMergeReading(res, scope);

  const problems = []
    .concat(res.warnings || [])
    .concat((res.conflicts || []).map((c) =>
      "Chat " + c.internal_id + ": old '" + c.old + "' vs new '" + c.new + "'"
    ));
  const warning = $("merge-warning");
  const list = $("merge-warning-list");
  if (warning && list) {
    list.textContent = "";
    problems.slice(0, 40).forEach((text) => {
      const li = document.createElement("li");
      li.textContent = text;
      list.appendChild(li);
    });
    if (problems.length > 40) {
      const li = document.createElement("li");
      li.textContent = "…and " + (problems.length - 40) + " more";
      list.appendChild(li);
    }
    warning.classList.toggle("hidden", problems.length === 0);
  }
  const confirm = $("merge-confirm");
  if (confirm) {
    confirm.checked = false;
    confirm.disabled = problems.length === 0;
  }

  const lines = $("merge-preview-lines");
  const count = $("merge-preview-count");
  if (lines) {
    lines.textContent = "";
    (res.preview || []).forEach((item) => {
      const row = document.createElement("div");
      row.className = "merge-preview-row";
      const gutter = document.createElement("span");
      gutter.className = "merge-gutter";
      gutter.textContent = String(item.line);
      const value = document.createElement("span");
      value.className = "mono";
      value.textContent = item.value;
      row.append(gutter, value);
      lines.appendChild(row);
    });
    if (!(res.preview || []).length) {
      const row = document.createElement("div");
      row.className = "dim";
      row.textContent = "No values in the merged list yet.";
      lines.appendChild(row);
    }
  }
  if (count) count.textContent = "(" + (res.merged_count || 0) + " non-blank)";
}

function wireMergeFile() {
  // WebView2 sometimes sends the wheel to the view instead of the inner box;
  // scroll the preview explicitly so its own scrollbar always responds.
  const preview = $("merge-preview-lines");
  if (preview) {
    preview.addEventListener("wheel", (e) => {
      const max = preview.scrollHeight - preview.clientHeight;
      if (max <= 0) return;
      const before = preview.scrollTop;
      preview.scrollTop = Math.max(0, Math.min(max, before + e.deltaY));
      if (preview.scrollTop !== before) e.preventDefault();
    }, { passive: false });
  }

  const input = $("merge-file");
  if (!input) return;
  input.addEventListener("change", () => {
    const file = input.files && input.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      mergeText = String(reader.result || "");
      mergeFileName = file.name;
      const label = $("merge-file-name");
      if (label) {
        const count = mergeText.split(/\r?\n/).filter((l) => l.trim()).length;
        label.textContent = file.name + " · " + count + " lines";
      }
      showMergeEmpty();
    };
    reader.readAsText(file);
  });
}

async function onMergeCheck() {
  if (!mergeText) {
    appendLog("ERROR: choose the old Notepad file first.");
    return;
  }
  const scope = mergeScope();
  const res = await callBridge((a) =>
    a.preview_merge(mergeText, scope.dates, scope.mode, scope.range)
  );
  if (!res || !res.ok) {
    appendLog("ERROR: merge check failed — " + ((res && res.error) || "unknown error"));
    return;
  }
  renderMergeReport(res, scope);
  appendLog("— Merge check: " + res.uploaded_count + " old, " + res.our_count +
    " ours, " + res.merged_count + " merged —");
}

async function onMergeExport() {
  if (!mergeText) {
    appendLog("ERROR: choose the old Notepad file first.");
    return;
  }
  const scope = mergeScope();
  const check = await callBridge((a) =>
    a.preview_merge(mergeText, scope.dates, scope.mode, scope.range)
  );
  if (!check || !check.ok) {
    appendLog("ERROR: merge check failed — " + ((check && check.error) || "unknown error"));
    return;
  }
  const problems = [].concat(check.warnings || [], check.conflicts || []);
  // Read the confirmation BEFORE renderMergeReport(): it resets the checkbox,
  // so checking it after a failed export would make every re-click abort too.
  const confirmed = Boolean($("merge-confirm") && $("merge-confirm").checked);
  renderMergeReport(check, scope);
  if (problems.length && !confirmed) {
    appendLog("ERROR: duplicate numbers found — review the warning and tick “I understand — export anyway” first.");
    return;
  }
  const res = await callBridge((a) =>
    a.export_merge(mergeText, scope.dates, scope.mode, scope.range, true)
  );
  if (!res || !res.ok) {
    appendLog("ERROR: merge export failed — " + ((res && res.error) || "unknown error"));
    return;
  }
  appendLog("✓ Exported " + res.rows + " merged line(s) to " + res.path);
}

/* --- delete the ticked order rows (Orders → Delete) --------------------
   Delete works on every **ticked** row and asks **twice**: the first click
   spells out what will go, the second one is the point of no return.  The
   Python side refuses to delete while a run is active, and the button is
   disabled then too. */
let deleteTarget = null;   // [{ internalId, orderId }, …] — the ticked rows
let deleteByDate = null;   // { dates: ["YYYY-MM-DD", …], mode } — the filter
let deleteStep = 0;        // 1 = explain, 2 = final confirmation

function monoText(text) {
  const span = document.createElement("span");
  span.className = "mono";
  span.textContent = String(text || "");
  return span;
}

/* Enable Delete only when a real row is ticked and no run is active.
   Delete-by-date follows the date filter: it needs a concrete date (the
   "All data" pseudo-date is not a day to delete). */
function updateDeleteState() {
  const btn = $("btn-delete-order");
  const sel = document.querySelector("#orders-tbody tr.row-selected");
  if (btn) btn.disabled = isRunning || !sel || sel.classList.contains("table-empty");
  const dateBtn = $("btn-delete-date");
  if (dateBtn) {
    const dates = selectedOrderDates().filter((day) => day && day !== "__all__");
    dateBtn.disabled = isRunning || dates.length === 0;
  }
}

/* Click a row to tick / untick it — J/K stay the keyboard way to move. */
function onOrdersRowClick(e) {
  const tr = e.target.closest ? e.target.closest("tr") : null;
  if (!tr || tr.closest("#orders-tbody") !== $("orders-tbody")) return;
  if (tr.classList.contains("table-empty") || tr.dataset.gap === "1") return;
  if (tr.classList.contains("row-editor")) return;   // the editor is not a row
  if (e.target.closest("button") || e.target.closest("input")) return;
  setRowSelected(tr, !isRowSelected(tr));
  updateSelectionState();
}

function onDeleteClick() {
  const rows = selectedRows();
  if (!rows.length) {
    appendLog("Tick a row first — click it, or press J / K.");
    return;
  }
  if (isRunning) {
    appendLog("A run is in progress — stop it before deleting.");
    return;
  }
  deleteByDate = null;
  deleteTarget = rows.map((tr) => ({
    internalId: tr.dataset.internalId || "",
    orderId: tr.dataset.orderId || "",
    status: tr.dataset.status || "",
  }));
  deleteStep = 1;
  renderDeleteConfirm();
  $("delete-overlay").classList.remove("hidden");
}

/* Delete every order the date filter is showing.  The filter is the
   selection here, so this never needs a row tick — but it does need one
   concrete date ("All data" is not a day). */
function onDeleteByDateClick() {
  const dates = selectedOrderDates().filter((day) => day && day !== "__all__");
  if (!dates.length) {
    appendLog("Select a date first — Delete by date acts on the date filter.");
    promptForDate("deleting by date");
    return;
  }
  if (isRunning) {
    appendLog("A run is in progress — stop it before deleting.");
    return;
  }
  deleteTarget = null;
  deleteByDate = { dates, mode: dateMode() };
  deleteStep = 1;
  renderDeleteConfirm();
  $("delete-overlay").classList.remove("hidden");
}

function renderDeleteConfirm() {
  const byDate = deleteByDate;
  const targets = deleteTarget;
  const title = $("delete-title");
  const body = $("delete-body");
  const action = $("btn-delete-confirm");
  if (!title || !body || !action) return;
  if (!byDate && (!targets || !targets.length)) return;
  action.disabled = false;

  const count = byDate ? 0 : targets.length;
  body.textContent = "";

  if (byDate) {
    body.appendChild(document.createTextNode(
      "Every order from " + byDate.dates.join(", ") + " is removed."
    ));
    const hint = document.createElement("span");
    hint.className = "fine";
    hint.textContent =
      "The date filter is the selection. To delete only a few rows, tick them instead.";
    body.appendChild(hint);
  } else if (count === 1) {
    body.appendChild(document.createTextNode("Internal id "));
    body.appendChild(monoText(targets[0].internalId || "?"));
    body.appendChild(document.createTextNode(" — order "));
    body.appendChild(monoText(targets[0].orderId || "—"));
    body.appendChild(document.createTextNode("."));
  } else {
    body.appendChild(document.createTextNode(count + " order rows are ticked:"));
    const list = document.createElement("div");
    list.className = "confirm-list";
    targets.slice(0, 8).forEach((t) => {
      const line = document.createElement("div");
      line.appendChild(monoText(t.internalId || "?"));
      line.appendChild(document.createTextNode(" / "));
      line.appendChild(monoText(t.orderId || "—"));
      list.appendChild(line);
    });
    if (count > 8) {
      const more = document.createElement("div");
      more.className = "fine";
      more.textContent = "… and " + (count - 8) + " more";
      list.appendChild(more);
    }
    body.appendChild(list);
  }

  const note = document.createElement("span");
  note.className = "fine";

  if (deleteStep === 1) {
    title.textContent = byDate
      ? "Delete every order from this date?"
      : (count === 1 ? "Delete this order?" : "Delete these orders?");
    note.textContent = byDate
      ? "The matching rows are removed from the Orders table and from the " +
        "output file. Click Continue, then confirm once more."
      : "The row" + (count === 1 ? " is" : "s are") +
        " removed from the Orders table and from the output file. " +
        "Click Continue, then confirm once more.";
    action.textContent = "Continue";
  } else {
    title.textContent = "Are you sure? This cannot be undone.";
    note.textContent = byDate
      ? "Every matching row is deleted right now. Tick Reprocess and run the " +
        "chats again if you want them scanned afresh."
      : "The row" + (count === 1 ? " is" : "s are") + " deleted right now. " +
        "Tick Reprocess and run the chat again if you want it" +
        (count === 1 ? "" : "s") + " scanned afresh.";
    action.textContent = byDate
      ? "Yes, delete these dates"
      : (count === 1 ? "Yes, delete" : "Yes, delete all " + count);
  }
  body.appendChild(note);
}

function onDeleteConfirm() {
  if (!deleteTarget && !deleteByDate) { closeDeleteConfirm(); return; }
  if (deleteStep === 1) {
    deleteStep = 2;          // second confirmation — nothing deleted yet
    renderDeleteConfirm();
    return;
  }
  runDelete();
}

async function runDelete() {
  const byDate = deleteByDate;
  const targets = deleteTarget;
  if (!byDate && (!targets || !targets.length)) { closeDeleteConfirm(); return; }
  const action = $("btn-delete-confirm");
  const count = byDate ? 0 : targets.length;
  if (action) { action.disabled = true; action.textContent = "Deleting…"; }

  // One row → the single-row bridge call; several → one atomic rewrite.
  // The bridge takes the Python field names (internal_id / order_id), so the
  // camelCase row state is mapped here — sending it raw made the bulk call
  // answer "no rows selected" and nothing was ever deleted.  The status pins
  // a row that has no order id (FAILED / name / address), so deleting it can
  // never take the chat's extracted order with it.
  let res;
  if (byDate) {
    res = await callBridge((a) =>
      a.delete_orders_by_date(byDate.dates, byDate.mode));
  } else {
    res = count === 1
      ? await callBridge((a) => a.delete_order(
          targets[0].internalId, targets[0].orderId, targets[0].status || ""))
      : await callBridge((a) => a.delete_orders(targets.map((t) => ({
          internal_id: t.internalId,
          order_id: t.orderId,
          status: t.status || "",
        }))));
  }

  if (!res || res.ok !== true) {
    if (action) {
      action.disabled = false;
      action.textContent = deleteStep === 1
        ? "Continue"
        : (byDate ? "Yes, delete these dates" : "Yes, delete");
    }
    appendLog("ERROR: delete failed — " + ((res && res.error) || "unknown error"));
    return;
  }

  if (byDate) {
    appendLog("Deleted " + (res.deleted || 0) + " row(s) from " +
      (res.dates || byDate.dates).join(", "));
  } else {
    const where = targets
      .map((t) => (t.orderId ? t.internalId + "/" + t.orderId : t.internalId))
      .join(", ");
    appendLog("Deleted " + (res.deleted || count) + " row(s) — " + where);
  }
  if (res.warning) appendLog("WARNING: " + res.warning);
  closeDeleteConfirm();
  applyServerOrders(res.orders);
}

function closeDeleteConfirm() {
  $("delete-overlay").classList.add("hidden");
  deleteTarget = null;
  deleteByDate = null;
  deleteStep = 0;
  updateDeleteState();
}

/* --------------------------------------------------------------------
   Shipping labels — a dedicated view with its own order picker.
   The table is de-duplicated by (internal_id, order_id) and mirrors the
   generator's rules: a row is printable only with a usable Order ID *and*
   a customer address.
   -------------------------------------------------------------------- */
let labelAllRows = [];        // every order, merged + de-duplicated
let labelSelection = new Set(); // keys of the rows ticked for the PDF
let labelRows = [];           // the selection handed to the bridge

function labelRowKey(row) {
  return String(row.internal_id || "").trim() + "\u0000" +
    String(row.order_id || "").trim();
}

function labelUsableOrderId(value) {
  const text = String(value || "").trim();
  if (!text) return "";
  const upper = text.toUpperCase();
  if (upper.startsWith("TRUNC:")) return "";
  if (["FAILED", "MISSING", "NONE", "N/A", "NA", "-", "—"].includes(upper)) {
    return "";
  }
  return text;
}

function labelHasAddress(row) {
  return Boolean(String(row.raw_address || row.address || "").trim());
}

/* Merge duplicates the way labels/generator.py does: a later row with an
   address/name fills in an earlier id-only row from before a reprocess. */
function mergeLabelRows(rows) {
  const merged = new Map();
  (rows || []).forEach((row) => {
    if (!row) return;
    const orderId = labelUsableOrderId(row.order_id);
    if (!orderId) return;
    const internalId = String(row.internal_id || "").trim();
    const key = internalId + "\u0000" + orderId;
    const status = String(row.status || "").trim();
    const blocked = ["FAILED", "TRUNC", "MISSING"].includes(status.toUpperCase());
    const rawAddress = String(row.raw_address || row.address || "").trim();
    let item = merged.get(key);
    if (!item) {
      item = {
        internal_id: internalId,
        order_id: orderId,
        name: String(row.name || "").trim(),
        address: String(row.address || "").trim(),
        raw_address: rawAddress,
        status: status,
        timestamp: String(row.timestamp || "").trim(),
        _key: key,
        _ok: !blocked,
      };
      merged.set(key, item);
    } else {
      if (!blocked) item._ok = true;
      if (!item.name && row.name) item.name = String(row.name).trim();
      if (!item.address && row.address) item.address = String(row.address).trim();
      if (!item.raw_address && rawAddress) item.raw_address = rawAddress;
      if (!item.status && status) item.status = status;
      if (!item.timestamp && row.timestamp) item.timestamp = String(row.timestamp).trim();
    }
  });
  const list = Array.from(merged.values());
  list.forEach((row) => { row._ready = row._ok && labelHasAddress(row); });
  return list;
}

function labelDisplayAddress(row) {
  return String(row.raw_address || row.address || "").trim()
    .split("|").map((part) => part.trim()).filter(Boolean).join(", ");
}

function labelReadyRows() {
  return labelAllRows.filter((row) => row._ready);
}

function updateLabelCounts() {
  const ready = labelReadyRows();
  const selected = ready.filter((row) => labelSelection.has(row._key)).length;
  $("labels-ready-count").textContent = ready.length + " ready";
  $("labels-selected-count").textContent = selected + " selected";

  const box = $("labels-select-all");
  box.disabled = ready.length === 0;
  box.checked = ready.length > 0 && selected === ready.length;
  box.indeterminate = selected > 0 && selected < ready.length;
}

function updateLabelEmptyMessage() {
  const msg = $("labels-msg");
  const ready = labelReadyRows().length;
  if (!ready) {
    msg.textContent = labelAllRows.length
      ? "⚠ None of these orders has a customer address. Press Use name + address, " +
      "tick Reprocess on the Dashboard, and run the chats again."
      : "No orders yet — press RUN on the Dashboard first.";
    return;
  }
  // Only the "no addresses" warning is cleared here; a generation result
  // printed by onGenerateLabels stays visible.
  if (msg.textContent.startsWith("⚠ None of these orders")) msg.textContent = "";
}

function renderLabelTable() {
  const tbody = $("labels-tbody");
  tbody.innerHTML = "";
  const term = $("labels-search").value.trim().toLowerCase();
  const visible = labelAllRows.filter((row) => {
    if (!term) return true;
    return [row.internal_id, row.order_id, row.name, row.raw_address, row.status]
      .join(" ").toLowerCase().includes(term);
  });

  if (!visible.length) {
    const tr = document.createElement("tr");
    tr.className = "table-empty";
    const td = document.createElement("td");
    td.colSpan = 5;
    td.textContent = labelAllRows.length
      ? "No order matches this search."
      : "No orders yet — press RUN on the Dashboard first.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    updateLabelCounts();
    updateLabelEmptyMessage();
    return;
  }

  visible.forEach((row) => {
    const tr = document.createElement("tr");
    tr.dataset.key = row._key;
    if (!row._ready) tr.classList.add("labels-row-disabled");

    const pickTd = document.createElement("td");
    pickTd.className = "labels-pick-col";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.className = "labels-row-check";
    box.disabled = !row._ready;
    box.checked = row._ready && labelSelection.has(row._key);
    box.title = row._ready
      ? "Include this order in the PDF"
      : "No usable Order ID or no customer address";
    box.setAttribute(
      "aria-label",
      "Include order " + (row.order_id || "?") + " in the PDF"
    );
    box.addEventListener("change", () => {
      if (box.checked) labelSelection.add(row._key);
      else labelSelection.delete(row._key);
      updateLabelCounts();
      updateLabelEmptyMessage();
    });
    pickTd.appendChild(box);
    tr.appendChild(pickTd);

    const orderTd = document.createElement("td");
    orderTd.className = "cell-order";
    orderTd.textContent = row.order_id;
    tr.appendChild(orderTd);

    tr.appendChild(makeCell("cell-name", row.name || "—"));

    const addressTd = makeCell("cell-address", labelDisplayAddress(row) || "—");
    if (!labelHasAddress(row)) addressTd.classList.add("labels-address-missing");
    tr.appendChild(addressTd);

    const statusTd = document.createElement("td");
    const badge = document.createElement("span");
    if (!labelHasAddress(row)) {
      badge.className = "badge badge-missing";
      badge.textContent = "NO ADDRESS";
    } else {
      badge.className = badgeClass(row.status);
      badge.textContent = row.status || "OK";
    }
    statusTd.appendChild(badge);
    tr.appendChild(statusTd);

    tbody.appendChild(tr);
  });

  updateLabelCounts();
  updateLabelEmptyMessage();
}

async function loadLabelSettings() {
  const cfg = await callBridge((a) => a.get_label_settings());
  if (!cfg) return;
  $("label-brand").value = cfg.brand || "MEESHO";
  $("label-seller-name").value = cfg.seller_name || "";
  $("label-seller-address").value = cfg.seller_address || "";
  $("label-seller-phone").value = cfg.seller_phone || "";
  $("label-seller-gstin").value = cfg.seller_gstin || "";
  $("label-footer").value = cfg.footer || "";
  $("label-copies").value = String(cfg.copies || 1);
  $("label-barcode").checked = cfg.show_barcode !== false;
}

async function loadLabelsView() {
  $("labels-msg").textContent = "";
  const rows = await callBridge((a) => a.get_orders());
  if (rows === undefined) {
    updateLabelEmptyMessage();
    return;
  }
  labelAllRows = mergeLabelRows(Array.isArray(rows) ? rows : []);
  // Opening the view selects every printable order; the seller unticks the
  // few that should not be printed.
  labelSelection = new Set(labelReadyRows().map((row) => row._key));
  renderLabelTable();
  await loadLabelSettings();
}

function labelSettings() {
  return {
    brand: $("label-brand").value.trim(),
    seller_name: $("label-seller-name").value.trim(),
    seller_address: $("label-seller-address").value.trim(),
    seller_phone: $("label-seller-phone").value.trim(),
    seller_gstin: $("label-seller-gstin").value.trim(),
    footer: $("label-footer").value.trim(),
    copies: parseInt($("label-copies").value, 10) || 1,
    show_barcode: $("label-barcode").checked,
  };
}

function onLabelSelectAll() {
  if ($("labels-select-all").checked) {
    labelSelection = new Set(labelReadyRows().map((row) => row._key));
  } else {
    labelSelection.clear();
  }
  renderLabelTable();
}

async function onSaveLabelSettings() {
  const res = await callBridge((a) => a.save_label_settings(labelSettings()));
  if (res && res.ok) {
    $("labels-msg").textContent = "✓ Seller details saved.";
    appendLog("— Labels: seller details saved —");
  } else {
    const msg = (res && res.error) || "could not save the seller details";
    $("labels-msg").textContent = "✗ " + msg;
    appendLog("ERROR: " + msg);
  }
}

async function onCollectAll() {
  const res = await callBridge((a) => a.set_collect_mode("all"));
  if (res && res.ok) {
    $("set-collect").value = "all";
    $("labels-msg").textContent =
      "✓ Collect per row is now All. Tick Reprocess on the Dashboard and run the chats again " +
      "so every row carries the customer name and address; then generate the labels.";
    appendLog("— Settings: Collect per row → All (reprocess the chats to fill name/address) —");
  } else {
    const msg = (res && res.error) || "could not change the collect mode";
    $("labels-msg").textContent = "✗ " + msg;
    appendLog("ERROR: " + msg);
  }
}

async function onGenerateLabels() {
  labelRows = labelReadyRows().filter((row) => labelSelection.has(row._key));
  if (!labelRows.length) {
    $("labels-msg").textContent = "Select at least one order with an address.";
    return;
  }
  const btn = $("btn-labels-generate");
  btn.disabled = true;
  $("labels-msg").textContent = "Generating " + labelRows.length + " label(s)…";

  const res = await callBridge((a) => a.generate_labels(labelRows, labelSettings()));
  btn.disabled = false;

  if (!res) {
    $("labels-msg").textContent = "✗ Generation failed — see the terminal.";
    return;
  }
  if (!res.ok) {
    const msg = res.error || "unknown error";
    $("labels-msg").textContent = "✗ " + msg;
    appendLog("ERROR: labels — " + msg);
    return;
  }

  const skipped = Number(res.skipped || 0);
  const incomplete = Number(res.incomplete || 0);
  $("labels-msg").textContent =
    "✓ " + res.labels + " label(s), " + res.pages + " page(s) → " + res.path;
  appendLog("✓ Labels: " + res.labels + " order(s) → " + res.path);
  if (skipped) {
    appendLog("— Labels: skipped " + skipped + " row(s) without a usable Order ID");
  }
  if (incomplete) {
    appendLog(
      "— Labels: skipped " + incomplete + " row(s) without a customer address — " +
      "set Settings → Collect per row → All, tick Reprocess, and run again"
    );
  }
}

/* --------------------------------------------------------------------
   Row selection — keyboard J / K only (no other shortcuts).
   -------------------------------------------------------------------- */
function visibleOrderRows() {
  return Array.from(document.querySelectorAll("#orders-tbody tr")).filter(
    (tr) => !tr.classList.contains("table-empty") && !tr.classList.contains("hidden")
      && tr.dataset.gap !== "1" && !tr.classList.contains("row-editor")
  );
}

function clearRowSelection() {
  document
    .querySelectorAll("#orders-tbody tr.row-selected")
    .forEach((tr) => setRowSelected(tr, false));
  updateSelectionState();
}

function moveRowSelection(delta) {
  if ($("view-orders").classList.contains("hidden")) return;
  const rows = visibleOrderRows();
  if (!rows.length) return;
  const current = document.querySelector("#orders-tbody tr.row-selected");
  let idx = rows.indexOf(current);
  idx = idx < 0 ? (delta > 0 ? 0 : rows.length - 1) : idx + delta;
  idx = Math.max(0, Math.min(rows.length - 1, idx));
  clearRowSelection();
  setRowSelected(rows[idx], true);
  rows[idx].scrollIntoView({ block: "nearest" });
  updateSelectionState();
}

/* --------------------------------------------------------------------
   Inline correction — click the pencil, Enter saves, Esc cancels.
   -------------------------------------------------------------------- */
/* WebView2 delivers mousedown -> blur -> click when a button inside a cell is
   pressed.  If focus leaves the input first, any focus-out handler can tear
   the editor down before `click` lands and the ✓ appears dead.  Preventing the
   mousedown default keeps focus in the input; stopping propagation keeps the
   table's row / checkbox click handler out of it.  The native `click` still
   fires and stays the single save entry point (one save per press). */
function bindEditorButton(button, action) {
  button.addEventListener("mousedown", (e) => {
    e.preventDefault();
    e.stopPropagation();
  });
  button.addEventListener("pointerdown", (e) => e.stopPropagation());
  button.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    action();
  });
}

function startRowEdit(tr) {
  if (!tr || tr.classList.contains("table-empty")) return;
  if (isRunning) {
    showToast("Stop the run before editing an order.");
    return;
  }
  if (editing && editing.busy) return;      // a save is still in flight
  if (editing) cancelRowEdit();
  const cell = tr.querySelector(".cell-order");
  if (!cell) return;

  const current = tr.dataset.orderId || "";
  const input = document.createElement("input");
  input.type = "text";
  input.className = "row-edit-input";
  input.value = current.toUpperCase().startsWith("TRUNC:") ? current.slice(6) : current;
  input.placeholder = "paste the real Order ID";
  input.setAttribute("aria-label", "Corrected Order ID");
  input.spellcheck = false;
  input.autocomplete = "off";

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "row-edit row-edit-save";
  saveBtn.title = "Save this Order ID (Enter)";
  saveBtn.setAttribute("aria-label", "Save the corrected Order ID");
  /* Plain glyph, not a Font Awesome icon: this button must be visible even
     when the CDN that serves the icon font is unreachable. */
  saveBtn.textContent = "\u2713";
  bindEditorButton(saveBtn, () => saveRowEdit());

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "row-edit row-edit-cancel";
  cancelBtn.title = "Cancel (Esc)";
  cancelBtn.setAttribute("aria-label", "Cancel the correction");
  cancelBtn.textContent = "\u2715";
  bindEditorButton(cancelBtn, () => cancelRowEdit());

  const error = document.createElement("span");
  error.className = "field-edit-error";
  error.setAttribute("role", "alert");
  error.hidden = true;

  cell.textContent = "";
  cell.appendChild(input);
  cell.appendChild(saveBtn);
  cell.appendChild(cancelBtn);
  cell.appendChild(error);
  editing = { tr, input, saveBtn, cancelBtn, error };

  /* Enter / Esc handled on the input itself, not only on the document: in
     WebView2 the click that opened the editor can leave focus on the pencil
     button, so a document-level shortcut never sees the keys the seller types
     (the editor then looked like it could not be saved). */
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      saveRowEdit();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelRowEdit();
    }
  });

  const focusInput = () => {
    if (editing && editing.input === input) {
      input.focus();
      input.select();
    }
  };
  focusInput();
  /* The browser moves focus to the clicked button *after* this handler runs;
     focus once more when the click has settled so typing always lands in the
     input. */
  setTimeout(focusInput, 0);
}

function cancelRowEdit() {
  if (!editing || editing.busy) return;   // never cancel a save in flight
  if (editing.kind === "panel") {
    const panel = editing;
    editing = null;
    if (panel.editorTr && panel.editorTr.parentNode) {
      panel.editorTr.parentNode.removeChild(panel.editorTr);
    }
    return;
  }
  if (editing.kind === "field") {
    const { tr, field } = editing;
    editing = null;
    const cell = tr.querySelector(".cell-" + field);
    if (cell) {
      /* fillFieldCell returns a NEW <td>: replacing the old node is what
         actually puts the value back (mutating the discarded node does not). */
      tr.replaceChild(fillFieldCell(field, tr), cell);
    }
    return;
  }
  const { tr } = editing;
  editing = null;
  const cell = tr.querySelector(".cell-order");
  if (cell) fillOrderCell(cell, tr);
}

async function saveRowEdit() {
  if (!editing) return;
  if (editing.kind === "panel") return saveRowEditor();
  if (editing.kind === "field") return saveFieldEdit();

  const session = editing;
  const { tr, input, error } = session;
  const showError = (message) => {
    if (!error) return;
    error.textContent = message;
    error.hidden = false;
  };
  const internalId = tr.dataset.internalId || "";
  const rowKey = tr.dataset.rowKey || "";
  const value = input.value.trim();

  /* The row's primary key is the only pin the bridge needs.  A blank value is
     a legitimate edit (clear the field) — never a reason to block the save. */
  if (!rowKey) { showError("This row has no row id — reload the Orders table."); return; }
  if (error) { error.hidden = true; error.textContent = ""; }

  input.disabled = true;
  /* Keep the session in ``editing`` while the bridge is in flight: the live
     order refresh skips the table whenever an edit is open, so the seller's
     draft cannot be rebuilt away underneath the await. */
  session.busy = true;
  editing = session;                   // one save per edit session

  const res = await callBridge((a) => a.save_order_row(rowKey, { order_id: value }));
  if (!res) {
    /* The bridge error is already in the terminal: keep the seller's draft
       instead of reloading the table over it, and say so in the cell. */
    session.busy = false;
    input.disabled = false;
    editing = session;
    showError("The app did not answer — your changes are still here.");
    input.focus();
    input.select();
    return;
  }
  if (res.ok) {
    editing = null;                    // only a confirmed save closes the editor
    appendLog(
      "✓ Correction saved: " + (internalId || rowKey) + " → " + value +
      (res.changed ? "" : " (no change)")
    );
    if (res.warning) appendLog("WARNING: " + res.warning);
    // Orders table refreshes immediately with the server-side rows.
    applyServerOrders(res.orders);
    return;
  }
  appendLog("ERROR: correction failed — " + (res.error || "unknown error"));
  session.busy = false;
  input.disabled = false;
  editing = session;
  showError(res.error || "Could not save this Order ID.");
  input.focus();
  input.select();
}

/* --------------------------------------------------------------------
   Inline cell editor for Name and Address (Order ID keeps its own pencil
   path through apply_correction).  The editor replaces the cell's contents
   in place, so no column moves and no row is re-sorted while typing.  There
   is deliberately no blur handler: clicking elsewhere, a checkbox or the
   row itself can never silently discard a draft.  Only ✓ / Enter save and
   ✕ / Escape cancel.
   -------------------------------------------------------------------- */
function fieldCurrentValues(tr) {
  return {
    order_id: tr.dataset.orderId || "",
    name: tr.dataset.name || "",
    address: String(tr.dataset.rawAddress || "").split("|").join("\n"),
  };
}

function startFieldEdit(tr, field) {
  if (!tr || tr.classList.contains("table-empty")) return;
  if (isRunning) {
    showToast("Stop the run before editing an order.");
    return;
  }
  if (editing && editing.busy) return;      // a save is still in flight
  if (editing) cancelRowEdit();
  const td = tr.querySelector(".cell-" + field);
  if (!td) return;

  const current = fieldCurrentValues(tr);
  const isAddress = field === "address";
  const input = document.createElement(isAddress ? "textarea" : "input");
  if (!isAddress) input.type = "text";
  input.className = "row-edit-input field-edit-input";
  input.value = current[field] || "";
  input.placeholder = isAddress ? "Street, city, PIN" : "Enter the " + field;
  input.setAttribute("aria-label", "Edit " + field + " for internal id "
    + (tr.dataset.internalId || "?"));
  input.spellcheck = false;
  input.autocomplete = "off";
  if (isAddress) input.rows = 3;

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "row-edit row-edit-save";
  saveBtn.textContent = "\u2713";
  saveBtn.title = "Save this " + field + " (Enter)";
  saveBtn.setAttribute("aria-label", "Save the " + field);
  bindEditorButton(saveBtn, () => saveFieldEdit());

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "row-edit row-edit-cancel";
  cancelBtn.textContent = "\u2715";
  cancelBtn.title = "Cancel (Esc)";
  cancelBtn.setAttribute("aria-label", "Cancel editing the " + field);
  bindEditorButton(cancelBtn, () => cancelRowEdit());

  const error = document.createElement("span");
  error.className = "field-edit-error";
  error.setAttribute("role", "alert");
  error.hidden = true;

  td.textContent = "";
  td.appendChild(input);
  td.appendChild(saveBtn);
  td.appendChild(cancelBtn);
  td.appendChild(error);
  editing = {
    kind: "field", tr, field, input, saveBtn, cancelBtn, error, busy: false,
  };

  /* Enter (or Ctrl/Cmd+Enter) saves; Shift+Enter adds a newline to an
     address.  stopPropagation keeps J/K and the document shortcuts out. */
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelRowEdit();
      return;
    }
    if (e.key !== "Enter") return;
    if (isAddress && e.shiftKey && !(e.ctrlKey || e.metaKey)) {
      e.stopPropagation();
      return;                            // a real newline in the address
    }
    e.preventDefault();
    e.stopPropagation();
    saveFieldEdit();
  });

  const focusInput = () => {
    if (editing && editing.input === input) {
      input.focus();
      input.select();
    }
  };
  focusInput();
  setTimeout(focusInput, 0);
}

function fieldDraftError(field, draft) {
  /* No client-side field rules: the seller may paste any value, including a
     blank one.  Only a real bridge / database error is reported. */
  return "";
}

async function saveFieldEdit() {
  if (!editing || editing.kind !== "field" || editing.busy) return;
  const session = editing;
  const { tr, field, input, error } = session;
  const internalId = tr.dataset.internalId || "";
  const rowKey = tr.dataset.rowKey || "";
  if (!rowKey) { cancelRowEdit(); return; }

  const draft = fieldCurrentValues(tr);
  draft[field] = input.value;
  const problem = fieldDraftError(field, draft);
  if (problem) {
    error.textContent = problem;
    error.hidden = false;
    return;
  }

  error.hidden = true;
  input.disabled = true;
  session.busy = true;                   // keep the draft through the await
  editing = session;

  const res = await callBridge((a) => a.save_order_row(rowKey, {
    [field]: input.value,
  }));

  if (!res) {
    session.busy = false;
    input.disabled = false;
    editing = session;
    error.textContent = "The app did not answer — your changes are still here.";
    error.hidden = false;
    input.focus();
    input.select();
    return;
  }
  if (!res.ok) {
    session.busy = false;
    input.disabled = false;
    editing = session;
    error.textContent = res.error || "Could not save this value.";
    error.hidden = false;
    appendLog("ERROR: " + field + " edit failed — " + (res.error || "unknown error"));
    input.focus();
    input.select();
    return;
  }

  editing = null;                        // only a confirmed save closes it
  appendLog("✓ Saved " + field + ": " + internalId);
  if (res.warning) appendLog("WARNING: " + res.warning);
  applyServerOrders(res.orders);
}

/* --------------------------------------------------------------------
   Row editor — Order ID, Name and Address in one save.

   The ``⋯`` in the Actions cell opens one editor row under the row it
   belongs to (no layout shift inside the table, no cell jumps).  Enter
   saves a single-line field, Ctrl/Cmd+Enter saves the address, Escape
   cancels.  A save is only closed once the bridge answered ``ok`` — a
   failure keeps every keystroke and shows the reason inline.
   -------------------------------------------------------------------- */
function rowEditorValues(tr) {
  return {
    order_id: tr.dataset.orderId || "",
    name: tr.dataset.name || "",
    address: String(tr.dataset.rawAddress || "").split("|").join("\n"),
  };
}

/* The seller owns the data: any text is a valid Order ID / name / address,
   including a blank field.  The row editor reports a problem only when the
   browser or the bridge actually refuses the write; it never guesses what a
   customer's id should look like and blocks a plausible value. */
function validateRowDraft(draft, original) {
  return "";
}

function showRowEditorError(panel, message) {
  if (!panel || !panel.error) return;
  panel.error.textContent = message || "";
  panel.error.hidden = !message;
}

function setRowEditorBusy(panel, busy) {
  if (!panel) return;
  panel.busy = Boolean(busy);
  if (panel.saveBtn) {
    panel.saveBtn.disabled = Boolean(busy);
    panel.saveBtn.textContent = busy ? "Saving…" : "Save";
  }
  if (panel.cancelBtn) panel.cancelBtn.disabled = Boolean(busy);
}

function startRowEditor(tr) {
  if (!tr || tr.classList.contains("table-empty")) return;
  if (isRunning) {
    showToast("Stop the run before editing an order.");
    return;
  }
  if (editing) {
    if (editing.busy) return;           // a save is in flight
    cancelRowEdit();
  }

  const values = rowEditorValues(tr);
  const form = document.createElement("form");
  form.className = "row-editor-form";
  form.noValidate = true;

  const fields = {};
  const addField = (key, labelText, value, options) => {
    const opts = options || {};
    const wrap = document.createElement("label");
    wrap.className = "re-field" + (opts.wide ? " re-field-wide" : "");
    const caption = document.createElement("span");
    caption.className = "re-label";
    caption.textContent = labelText;
    const input = document.createElement(opts.multiline ? "textarea" : "input");
    input.className = "re-input" + (opts.mono ? " re-mono" : "");
    if (opts.multiline) input.rows = 2;
    else input.type = "text";
    input.value = value;
    input.spellcheck = false;
    input.autocomplete = "off";
    input.dataset.field = key;
    input.setAttribute("aria-label", labelText + " for internal id "
      + (tr.dataset.internalId || "?"));
    wrap.appendChild(caption);
    wrap.appendChild(input);
    form.appendChild(wrap);
    fields[key] = input;
  };

  addField("order_id", "Order ID", values.order_id, { mono: true });
  addField("name", "Name", values.name, {});
  addField("address", "Address", values.address, { multiline: true, wide: true });

  const actions = document.createElement("div");
  actions.className = "re-actions";

  const error = document.createElement("span");
  error.className = "re-error";
  error.setAttribute("role", "alert");
  error.hidden = true;

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "btn-ghost re-cancel";
  cancelBtn.textContent = "Cancel";
  cancelBtn.title = "Cancel (Esc)";
  bindEditorButton(cancelBtn, () => cancelRowEdit());

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "btn-primary re-save";
  saveBtn.textContent = "Save";
  saveBtn.title = "Save this row (Enter)";
  bindEditorButton(saveBtn, () => saveRowEditor());

  actions.appendChild(error);
  actions.appendChild(cancelBtn);
  actions.appendChild(saveBtn);
  form.appendChild(actions);

  const editorTr = document.createElement("tr");
  editorTr.className = "row-editor";
  editorTr.dataset.editor = "1";
  const cell = document.createElement("td");
  cell.className = "row-editor-cell";
  cell.colSpan = 7;
  cell.appendChild(form);
  editorTr.appendChild(cell);
  tr.parentNode.insertBefore(editorTr, tr.nextSibling);

  editing = {
    kind: "panel", tr, editorTr, fields, error, saveBtn, cancelBtn, busy: false,
  };

  /* One listener for the whole editor: Enter saves a single-line field,
     Ctrl/Cmd+Enter saves the address, Escape cancels.  stopPropagation keeps
     the document-level J/K/Enter/Escape shortcuts out of the way. */
  form.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelRowEdit();
      return;
    }
    if (e.key !== "Enter") return;
    const multiline = e.target && e.target.tagName === "TEXTAREA";
    if (multiline && !(e.ctrlKey || e.metaKey)) {
      // A plain Enter in the address is a new line, not a save.
      e.stopPropagation();
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    saveRowEditor();
  });
  form.addEventListener("submit", (e) => e.preventDefault());

  const focusFirst = () => {
    if (editing && editing.kind === "panel" && editing.editorTr === editorTr) {
      fields.order_id.focus();
      fields.order_id.select();
    }
  };
  focusFirst();
  setTimeout(focusFirst, 0);
}

async function saveRowEditor() {
  if (!editing || editing.kind !== "panel") return;
  const panel = editing;
  if (panel.busy) return;

  const draft = {
    order_id: panel.fields.order_id.value,
    name: panel.fields.name.value,
    address: panel.fields.address.value,
  };
  const problem = validateRowDraft(draft, {
    order_id: panel.tr.dataset.orderId || "",
  });
  if (problem) {
    showRowEditorError(panel, problem);
    return;
  }

  showRowEditorError(panel, "");
  setRowEditorBusy(panel, true);

  const internalId = panel.tr.dataset.internalId || "";
  const rowKey = panel.tr.dataset.rowKey || "";
  if (!rowKey) {
    setRowEditorBusy(panel, false);
    showRowEditorError(panel, "This row has no row id — reload the Orders table.");
    return;
  }

  const res = await callBridge((a) => a.save_order_row(rowKey, draft));

  if (!res) {
    // Bridge failure (already logged): keep every keystroke.
    setRowEditorBusy(panel, false);
    showRowEditorError(panel, "The app did not answer — your changes are still here.");
    return;
  }
  if (!res.ok) {
    setRowEditorBusy(panel, false);
    showRowEditorError(panel, res.error || "Could not save this row.");
    appendLog("ERROR: edit failed — " + (res.error || "unknown error"));
    return;
  }

  appendLog(
    "✓ Saved: " + internalId +
    (res.changed
      ? " (" + (res.fields || []).join(", ") + ")"
      : " (no change)")
  );
  if (res.warning) appendLog("WARNING: " + res.warning);
  editing = null;                       // only a confirmed save closes it
  applyServerOrders(res.orders);
}

/* Capture an open editor before the table is rebuilt, and put it back on the
   same row afterwards.  The row's primary key is what identifies it, because
   the internal id alone can name several orders (and a MULTI row has no id). */
function captureOpenEditor() {
  if (!editing || editing.busy) return null;
  const tr = editing.tr;
  if (!tr || !tr.isConnected) return null;
  return {
    kind: editing.kind,
    field: editing.field || "",
    rowKey: tr.dataset.rowKey || "",
    internalId: tr.dataset.internalId || "",
    orderId: tr.dataset.orderId || "",
    status: tr.dataset.status || "",
    values: editing.kind === "panel"
      ? {
        order_id: editing.fields.order_id.value,
        name: editing.fields.name.value,
        address: editing.fields.address.value,
      }
      : editing.kind === "field"
        ? {
          order_id: tr.dataset.orderId || "",
          name: tr.dataset.name || "",
          address: String(tr.dataset.rawAddress || "").split("|").join("\n"),
          edited: editing.input.value,
        }
        : { order_id: editing.input.value },
  };
}

function restoreOpenEditor(draft) {
  if (!draft) return;
  const tr = Array.from(document.querySelectorAll("#orders-tbody tr")).find(
    (row) => !row.classList.contains("row-editor")
      && (draft.rowKey
        ? (row.dataset.rowKey || "") === draft.rowKey
        : (row.dataset.internalId || "") === draft.internalId
          && (row.dataset.orderId || "") === (draft.orderId || "")
          && (row.dataset.status || "") === (draft.status || ""))
  );
  if (!tr) return;                        // the row is gone — the draft is stale
  if (draft.kind === "field") {
    startFieldEdit(tr, draft.field);
    if (editing && editing.input) editing.input.value = draft.values.edited;
    return;
  }
  if (draft.kind === "panel") {
    startRowEditor(tr);
    if (!editing || editing.kind !== "panel") return;
    editing.fields.order_id.value = draft.values.order_id;
    editing.fields.name.value = draft.values.name;
    editing.fields.address.value = draft.values.address;
    return;
  }
  startRowEdit(tr);
  if (editing && editing.input) editing.input.value = draft.values.order_id;
}

function setStatusRunning(mode) {
  // mode: "idle" | "running" | "paused" | "stopped"
  // The Order Control card carries the live state pill; it reads exactly the
  // mode setRunning() passes, so Idle / Running / Paused never drift from the
  // buttons.  The old engine pill elements are optional (removed with the rail).
  const dashState = $("dash-run-state");
  if (dashState) {
    dashState.dataset.state = mode;
    dashState.textContent = mode === "stopped" ? "Stopped"
      : mode === "running" ? "Running"
        : mode === "paused" ? "Paused" : "Idle";
  }
  const pill = $("engine-status");
  const text = $("engine-text");
  if (!pill || !text) return;
  pill.classList.remove("running", "paused");
  if (mode === "running") { pill.classList.add("running"); text.textContent = "Running…"; }
  else if (mode === "paused") { pill.classList.add("paused"); text.textContent = "Paused"; }
  else if (mode === "stopped") { text.textContent = "Stopped"; }
  else text.textContent = "Idle";
}

function setRunning(running, paused) {
  const wasRunning = isRunning;
  isRunning = running;
  isPaused = !!paused;
  $("btn-run").disabled = running;
  $("btn-pause").disabled = !running;
  $("btn-stop").disabled = !running;
  $("start-id").disabled = running;
  $("end-id").disabled = running;
  $("dry-run").disabled = running;
  $("reprocess").disabled = running;

  $("btn-pause").innerHTML = running && isPaused
    ? '<i class="fa-solid fa-play"></i>&nbsp;Resume'
    : '<i class="fa-solid fa-pause"></i>&nbsp;Pause';
  $("btn-pause").classList.toggle("btn-paused", running && isPaused);
  updateDeleteState();

  setStatusRunning(running ? (isPaused ? "paused" : "running") : "idle");
  updateTerminalState();

  if (running) {
    if (!wasRunning) {
      pacDone = 0;
      pacTotal = 0;
      pacFrame = 0;
      paintPacman();
    }
    setPacmanVisible(true);
    startPacmanLoop();
  } else {
    setPacmanVisible(false);
    stopPacmanLoop();
  }

  // A fresh run starts the progress bar over — the card hides again until the
  // orchestrator's first tick re-reveals it with real numbers.
  if (running && !wasRunning) {
    const fill = $("progress-fill");
    const text = $("progress-text");
    const card = $("progress-card");
    if (fill) fill.style.width = "0%";
    if (text) text.textContent = "0 / 0";
    if (card) card.hidden = true;
  }

  // The Orders view refreshes itself while it is open; starting a run just
  // makes sure the live loop is alive if the view is already on screen.
  if (running) {
    const view = $("view-orders");
    if (view && !view.classList.contains("hidden")) startOrdersLiveRefresh();
  }

  // A run just finished (or was stopped) - refresh the orders table so the
  // freshly extracted rows appear immediately.
  if (wasRunning && !running) loadOrders();
}

/* ----------------------------------------------------------- bridge ---- */
function api() {
  return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
}

async function callBridge(fn) {
  const a = api();
  if (!a) {
    const message = "Python engine not connected yet.";
    appendLog("ERROR: " + message);
    console.error("bridge:", message);
    return undefined;
  }
  try { return await fn(a); }
  catch (err) {
    const message = err && err.message ? err.message : String(err);
    appendLog("ERROR: " + message);
    console.error("bridge call failed:", err);
    return undefined;
  }
}

/* ------------------------------------------------ frameless window chrome */
/* The native title bar is gone: these are the only window controls.  The drag
   strip is marked `pywebview-drag-region` in the markup; pywebview listens for
   mousedown on that class even with easy_drag=False, so buttons and inputs
   everywhere else keep their clicks.  The buttons are SIBLINGS of the strip,
   never children, and the eight edge handles drive a physical-pixel
   SetWindowPos loop in Python (no native frame, no DPI jitter). */

function paintWindowMaximized(maximized) {
  const on = !!maximized;
  const btn = $("win-max");
  if (btn) {
    btn.classList.toggle("is-max", on);
    btn.title = on ? "Restore" : "Maximize";
    btn.setAttribute("aria-label", btn.title);
  }
  // Flatten the page frame and stand the edge handles down while maximized.
  document.documentElement.classList.toggle("window-maximized", on);
  if (document.body) document.body.classList.toggle("window-maximized", on);
}

function wireWindowChrome() {
  if (wireWindowChrome.done) return;
  wireWindowChrome.done = true;
  const min = $("win-min");
  const max = $("win-max");
  const close = $("win-close");
  const drag = $("window-drag");

  function toggleMax() {
    return callBridge((a) => a.window_toggle_maximize()).then((result) => {
      if (result && typeof result.maximized === "boolean") {
        paintWindowMaximized(result.maximized);
      }
      return result;
    });
  }

  if (min) {
    min.addEventListener("click", (event) => {
      event.stopPropagation();
      callBridge((a) => a.window_minimize()).then((result) => {
        if (result && result.ok === false) console.error("minimize failed:", result.error);
      });
    });
  }
  if (close) {
    close.addEventListener("click", (event) => {
      event.stopPropagation();
      callBridge((a) => a.window_close()).then((result) => {
        if (result && result.ok === false) console.error("close failed:", result.error);
      });
    });
  }
  if (max) {
    max.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleMax();
    });
  }
  if (drag) {
    drag.addEventListener("dblclick", (event) => {
      const target = event.target;
      if (target && target.closest && target.closest(".window-controls")) return;
      event.preventDefault();
      toggleMax();
    });
  }

  // Windows can also snap or restore the window (drag to a screen edge, Win+Up).
  // Re-read the state after the resulting DOM resize so □ / ❐ stay honest.
  let syncTimer = null;
  window.addEventListener("resize", () => {
    if (syncTimer) clearTimeout(syncTimer);
    syncTimer = setTimeout(() => {
      callBridge((a) => a.window_state()).then((result) => {
        if (result && typeof result.maximized === "boolean") {
          paintWindowMaximized(result.maximized);
        }
      });
    }, 180);
  });

  // Eight invisible handles: capture the pointer and let Python read the real
  // cursor + window rect once per animation frame.  Nothing here uses CSS
  // pixels, so a 125 % / 150 % display cannot make the edge drift.
  document.querySelectorAll("[data-window-resize]").forEach((el) => {
    el.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      if (document.documentElement.classList.contains("window-maximized")) return;
      event.preventDefault();
      event.stopPropagation();

      const direction = el.dataset.windowResize;
      const pointerId = event.pointerId;
      let frame = 0;
      let active = false;
      let finished = false;
      let beginDone = false;
      let inFlight = false;
      let pending = false;
      let pendingEnd = false;

      function endResize() {
        callBridge((a) => a.window_resize_end());
      }

      function step() {
        frame = 0;
        if (finished) return;
        if (inFlight) { pending = true; return; }
        inFlight = true;
        callBridge((a) => a.window_resize_step()).then((result) => {
          inFlight = false;
          if (finished) {
            if (pendingEnd) { pendingEnd = false; endResize(); }
            return;
          }
          if (!result || result.ok === false) {
            console.error("resize failed:", result && result.error);
            finish();
            return;
          }
          if (pending) { pending = false; schedule(); }
        });
      }

      function schedule() {
        if (finished || frame) return;
        frame = requestAnimationFrame(step);
      }

      function onMove(ev) {
        if (ev.pointerId !== pointerId || !active) return;
        if (inFlight) { pending = true; return; }
        schedule();
      }

      function finish() {
        if (finished) return;
        finished = true;
        active = false;
        if (frame) { cancelAnimationFrame(frame); frame = 0; }
        el.removeEventListener("pointermove", onMove);
        el.removeEventListener("pointerup", finish);
        el.removeEventListener("pointercancel", finish);
        el.removeEventListener("lostpointercapture", finish);
        try { el.releasePointerCapture(pointerId); } catch (err) { /* already gone */ }
        // `window_resize_end` must never overtake `window_begin_resize`: the
        // end would clear the anchor first and leave a stale drag behind.  If
        // the press was released before the begin resolved, the begin callback
        // ends it instead.
        if (inFlight) { pendingEnd = true; }
        else if (beginDone) { endResize(); }
      }

      try { el.setPointerCapture(pointerId); } catch (err) { /* synthetic event */ }
      el.addEventListener("pointermove", onMove);
      el.addEventListener("pointerup", finish);
      el.addEventListener("pointercancel", finish);
      el.addEventListener("lostpointercapture", finish);

      callBridge((a) => a.window_begin_resize(direction)).then((result) => {
        beginDone = true;
        if (!result || result.ok === false) {
          console.error("resize failed:", result && result.error);
          finish();
          return;
        }
        if (finished) { endResize(); return; }
        active = true;
        // A pointermove may have arrived while the begin was in flight; the
        // window has not moved yet, so apply the current cursor once.
        schedule();
      });
    });
  });

  callBridge((a) => a.window_state()).then((result) => {
    if (result && typeof result.maximized === "boolean") {
      paintWindowMaximized(result.maximized);
    }
  });
}

/* --------------------------------------------------- in-app confirmation */
/* WebView2 (pywebview) does not implement window.confirm(): the call returns
   false without showing anything, which made the Dashboard's remove button
   look broken.  Every "are you sure?" asks with this dialog instead and
   resolves a promise with the seller's answer. */
let askConfirmResolve = null;

function askConfirm(message, options) {
  const opts = options || {};
  const overlay = $("ask-overlay");
  if (!overlay) return Promise.resolve(false);
  const title = $("ask-title");
  const body = $("ask-body");
  const ok = $("btn-ask-ok");
  if (title) title.textContent = opts.title || "Are you sure?";
  if (body) body.textContent = message || "";
  if (ok) ok.textContent = opts.confirmLabel || "Continue";
  overlay.classList.remove("hidden");
  overlay.setAttribute("aria-hidden", "false");
  const cancel = $("btn-ask-cancel");
  if (cancel) cancel.focus();
  return new Promise((resolve) => { askConfirmResolve = resolve; });
}

function closeAskConfirm(result) {
  const overlay = $("ask-overlay");
  if (overlay) {
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }
  const resolve = askConfirmResolve;
  askConfirmResolve = null;
  if (resolve) resolve(result === true);
}

/* ------------------------------------------------------------- actions */
function onStart() {
  if (isRunning) return;
  // A disabled RUN button means the bridge is not up yet (pre-reveal) —
  // pressing Enter in the ID fields must not start a doomed run.
  if ($("btn-run").disabled) return;
  const start = parseInt($("start-id").value, 10);
  const end = parseInt($("end-id").value, 10);

  if (Number.isNaN(start) || Number.isNaN(end)) {
    appendLog("ERROR: Start ID and End ID must be whole numbers.");
    return;
  }
  setRunning(true, false);
  const dryRun = $("dry-run").checked;
  const reprocess = $("reprocess").checked;
  appendLog(
    `▶ Starting extraction ${start} → ${end}` +
    `${dryRun ? " (dry run)" : ""}${reprocess ? " (reprocess)" : ""} …`
  );
  callBridge((a) => a.start_extraction(start, end, dryRun, reprocess)).then((res) => {
    // The bridge refuses a run it must not accept (a licence problem is the
    // usual reason).  Drop out of "running" instead of waiting for a progress
    // tick that will never come, and show why in the terminal.  A missing
    // result (`res === undefined`) is the same case: the engine never answered
    // at all, so no worker's `finally` will un-stick the UI either.
    if (!res || res.ok === false) {
      setRunning(false, false);
      appendLog("ERROR: " + ((res && res.error) ||
        "the Python engine did not answer — the run was not started."));
    }
  });
}

function onPause() {
  if (!isRunning) return;
  callBridge((a) => a.pause());
}

function onStop() {
  if (!isRunning) return;
  appendLog("■ Stop requested — finishing the current chat…");
  callBridge((a) => a.stop());
}

function onClearLog() {
  $("terminal").innerHTML = "";
  const tl = $("terminal-logs");
  if (tl) tl.innerHTML = "";
}

/* The WhatsApp pane no longer has API URL / key / session fields: neonize is
   built in.  Remember what Settings loaded so the Processing Save can keep
   writing the same config block without those inputs. */
let savedWhatsAppSettings = { base_url: "", api_key: "", session_name: "default" };

const ACCOUNTS_REFRESH_MIN_MS = 2000;
const ACCOUNTS_REFRESH_DONE_MS = 2000;
let accountsRefreshRun = 0;

function waitMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function setRefreshButtonState(state, text) {
  const btn = $("btn-wa-check");
  const label = $("wa-refresh-label");
  if (!btn) return;
  btn.classList.toggle("is-refreshing", state === "refreshing");
  btn.classList.toggle("is-updated", state === "updated");
  btn.classList.toggle("is-error", state === "error");
  btn.setAttribute("aria-busy", state === "refreshing" ? "true" : "false");
  btn.disabled = state !== "idle";
  if (label) label.textContent = text || "Refresh status";
}

async function onWhatsAppCheck() {
  const btn = $("btn-wa-check");
  if (!btn || btn.disabled || accountsLoading || accountBusy) return;
  if (accountsDirty) {
    showAccountsMessage(
      "Save the ticked accounts first — a refresh would clear your changes.",
      "error"
    );
    return;
  }

  // A manual read only: no background polling.  The two-second floor makes
  // the spinner visible even when the local neonize store answers instantly,
  // then the green confirmation stays for another two seconds.
  const run = ++accountsRefreshRun;
  setRefreshButtonState("refreshing", "Refreshing...");
  const started = Date.now();
  let loaded = false;
  try {
    await checkConnection(true);
    loaded = await loadAccounts({ manual: true });
  } finally {
    const remaining = ACCOUNTS_REFRESH_MIN_MS - (Date.now() - started);
    if (remaining > 0) await waitMs(remaining);
  }
  if (run !== accountsRefreshRun) return;

  if (loaded) {
    setRefreshButtonState("updated", "✓ Updated");
    await waitMs(ACCOUNTS_REFRESH_DONE_MS);
  } else {
    setRefreshButtonState("error", "Refresh failed");
    await waitMs(ACCOUNTS_REFRESH_DONE_MS);
  }
  if (run !== accountsRefreshRun) return;
  setRefreshButtonState("idle", "Refresh status");
}

function onSaveSettings(msgId) {
  const collect = $("set-collect") ? $("set-collect").value : "";
  const chatWorkers = $("set-chat-workers") ? $("set-chat-workers").value : "";
  const ocrWorkers = $("set-ocr-workers") ? $("set-ocr-workers").value : "";
  const skipLensEl = $("set-skip-lens-empty");
  const skipLens = skipLensEl ? (skipLensEl.checked ? "true" : "false") : "";
  const msg = $(msgId || "processing-msg");
  const wa = savedWhatsAppSettings || {};
  callBridge(async (a) => {
    const res = await a.save_settings(
      wa.base_url || "", wa.api_key || "", wa.session_name || "default",
      collect, chatWorkers, ocrWorkers, skipLens
    );
    if (msg) msg.textContent = res && res.ok ? "✓ Saved to config.yaml" : "✗ Could not save";
    setTimeout(() => { if (msg) msg.textContent = ""; }, 3500);
    if (res && res.ok) {
      appendLog(`— Settings saved (collect="${collect}", chats=${chatWorkers}, ` +
                `screenshots=${ocrWorkers}, skip Lens on empty local OCR=` +
                `${skipLensEl ? (skipLensEl.checked ? "on" : "off") : "unchanged"}) —`);
    }
  });
}

/* --------------------------------------------------------------------
   WhatsApp accounts — tick the ones to collect from.
   -------------------------------------------------------------------- */
let accountRows = [];   /* the accounts as the server knows them */
let accountsRenderSignature = "";  /* skip a repaint when nothing changed */
let accountsDirty = false;  /* a tick changed but Save accounts was not pressed */
let accountsLoading = false;  /* one read at a time, even on a manual refresh */
let accountBusy = false;      /* Add / Remove is running: hold the refresh */
/* Did the last read actually reach the WhatsApp transport?  "The store has no
   account called Jeetu1" and a broken local session both come back as an empty
   list, and only the first one means the account is really gone. */
let accountsServerOk = false;
/* A QR scan can land before the next account-list read says WORKING.  Remember
   the account as linked right away so the QR button and code cannot reappear in
   the meantime.  The timestamp lets a genuine disconnect surface again. */
const qrLinkedAccounts = new Map();
const QR_LINKED_GRACE_MS = 5 * 60 * 1000;

/* Live = the server answered and lists that session.  A configured account
   the server no longer knows (the seller deleted it in WAHA) must never read
   as if a run would collect from it. */
function accountIsLive(account) {
  return !!account && (account.live === true || account.known === true);
}

/* The rows a Dashboard may show.  While the engine is offline nothing is
   known, so the configured list is shown as it is (the offline badge explains
   why); once the server answers, only the sessions it lists survive. */
function liveAccountRows(accounts) {
  const rows = Array.isArray(accounts) ? accounts.slice() : [];
  if (!accountsServerOk) return rows;
  return rows.filter(accountIsLive);
}

function setAccountsDirty(dirty) {
  accountsDirty = dirty === true;
  const badge = $("accounts-dirty");
  if (badge) badge.hidden = !accountsDirty;
}

function accountStatusClass(status) {
  const s = String(status || "").toUpperCase();
  if (s === "WORKING" || s === "STARTED") return "acc-dot acc-ok";
  if (s === "SCAN_QR_CODE" || s === "SCAN_QR" || s === "STARTING" || s === "CONNECTING") {
    return "acc-dot acc-warn";
  }
  if (!s) return "acc-dot acc-muted";
  return "acc-dot acc-muted";
}

/* Linked means WhatsApp already has this device.  A linked account has no QR,
   so the account row must not offer one and the overlay must close at once. */
function accountIsLinked(account) {
  if (!account) return false;
  const name = String(account.name || "").trim();
  if (name && qrLinkedAccounts.has(name)) {
    const at = qrLinkedAccounts.get(name) || 0;
    if (Date.now() - at < QR_LINKED_GRACE_MS) return true;
    qrLinkedAccounts.delete(name);
  }
  const status = String(account.status || "").toUpperCase();
  return status === "WORKING" || status === "STARTED";
}

function accountStatusLabel(account) {
  if (accountIsLinked(account)) return "Linked";
  const status = String((account && account.status) || "").toUpperCase();
  // The status tag says what *is* ("Not linked"); "Scan QR" is the name of
  // the action button.  Showing both on one row read as two different codes.
  if (status === "SCAN_QR_CODE" || status === "SCAN_QR") return "Not linked";
  if (status === "STARTING" || status === "CONNECTING") return "Starting";
  if (status === "DISCONNECTED" || status === "STOPPED") return "Offline";
  if (!status) return "Unknown";
  return status.charAt(0) + status.slice(1).toLowerCase();
}

function accountPillClass(account) {
  if (accountIsLinked(account)) return "acc-pill is-linked";
  const status = String((account && account.status) || "").toUpperCase();
  if (status === "SCAN_QR_CODE" || status === "SCAN_QR") return "acc-pill is-waiting";
  if (!status || status === "DISCONNECTED" || status === "STOPPED") {
    return "acc-pill is-offline";
  }
  return "acc-pill";
}

/* Fill the WhatsApp hero + the small count on the left nav.  Called from the
   live account reader, so it also stays fresh while Settings is closed. */
function renderWhatsAppSummary(accounts) {
  const rows = Array.isArray(accounts) ? accounts : [];
  const linked = rows.filter(accountIsLinked).length;
  const waiting = rows.filter((account) => {
    const status = String((account && account.status) || "").toUpperCase();
    return status === "SCAN_QR_CODE" || status === "SCAN_QR";
  }).length;

  const badge = $("settings-wa-badge");
  if (badge) {
    badge.hidden = rows.length === 0;
    badge.textContent = String(rows.length);
    badge.title = rows.length + " WhatsApp account" + (rows.length === 1 ? "" : "s");
  }

  const state = $("wa-hero-state");
  if (state) {
    let text = "No accounts";
    let tone = "idle";
    if (!accountsServerOk && rows.length) {
      text = "Engine offline";
      tone = "warn";
    } else if (linked) {
      text = linked + " linked";
      tone = "ok";
    } else if (waiting) {
      text = waiting + " need linking";
      tone = "warn";
    } else if (rows.length) {
      text = rows.length + " account" + (rows.length === 1 ? "" : "s");
    }
    state.textContent = text;
    state.dataset.state = tone;
  }

  const detail = $("wa-hero-detail");
  if (detail) {
    if (!rows.length) {
      detail.textContent =
        "No WhatsApp account yet — add a session below to link a phone.";
    } else if (!accountsServerOk) {
      detail.textContent = rows.length + " account" +
        (rows.length === 1 ? "" : "s") +
        " configured, but the WhatsApp transport is not connected. Use Refresh status, then try the QR again.";
    } else if (waiting) {
      detail.textContent = linked + " of " + rows.length + " linked · " +
        waiting + " waiting for a QR scan.";
    } else {
      detail.textContent = linked + " of " + rows.length +
        " linked and ready. Tick the accounts a run should collect from.";
    }
  }
}

function renderAccounts(accounts) {
  const next = Array.isArray(accounts) ? accounts.slice() : [];
  // A 2 s repaint must not rebuild every row (that steals hover / focus and
  // can swallow a click).  Rebuild only when something the seller can see
  // changed; the refresh arrows still move on every read.
    const signature = JSON.stringify({
    serverOk: accountsServerOk,
    rows: next.map((a) => [
      a.name, a.label, a.enabled, a.status, a.me,
      a.known === true, a.live === true, a.unknown === true,
      a.contacts | 0, a.contacts_syncing === true,
      accountIsLinked(a),
    ]),
  });
  if (signature === accountsRenderSignature) {
    accountRows = next;
    renderWhatsAppSummary(accountRows);
    return;
  }
  accountsRenderSignature = signature;
  const list = $("accounts-list");
  list.innerHTML = "";
  accountRows = next;
  renderWhatsAppSummary(accountRows);

  if (!accountRows.length) {
    const empty = document.createElement("div");
    empty.className = "dim";
    empty.textContent = "No WhatsApp account yet — add one below.";
    list.appendChild(empty);
    return;
  }

  accountRows.forEach((account, index) => {
    const linked = accountIsLinked(account);
    const row = document.createElement("div");
    row.className = "account-row" + (linked ? " is-linked" : "");

    const box = document.createElement("input");
    box.type = "checkbox";
    box.className = "account-check";
    box.checked = account.enabled === true;
    box.setAttribute(
      "aria-label", "Collect orders from " + (account.label || account.name)
    );
    box.addEventListener("change", () => {
      accountRows[index].enabled = box.checked;
      setAccountsDirty(true);
    });
    row.appendChild(box);

    const dot = document.createElement("span");
    dot.className = linked ? "acc-dot acc-ok" : accountStatusClass(account.status);
    dot.title = accountStatusLabel(account);
    row.appendChild(dot);

    const identity = document.createElement("span");
    identity.className = "account-identity";

    const label = document.createElement("span");
    label.className = "account-label";
    label.textContent = account.label || account.name;
    identity.appendChild(label);

    const sub = document.createElement("span");
    sub.className = "account-sub";
    const bits = [account.name];
    if (account.me) bits.push(account.me);
    if (account.unknown) {
      bits.push("status unknown");
    } else if (!accountIsLive(account) && accountsServerOk) {
      bits.push("not on the server");
    }
    sub.textContent = bits.filter(Boolean).join(" · ");
    identity.appendChild(sub);

    // Address-book state: until it lands, no one-to-one chat can be matched to
    // an order id, so say so instead of letting the run answer MISSING.
    if (account.contacts_syncing === true ||
        (linked && account.contacts === 0)) {
      const sync = document.createElement("span");
      sync.className = "acc-contacts is-syncing";
      sync.title = "WhatsApp is still copying the address book. Until it lands, " +
        "chats cannot be matched to an order id.";
      sync.innerHTML = '<i class="fa-solid fa-arrows-rotate"></i>&nbsp;contacts syncing…';
      identity.appendChild(sync);
    } else if (account.contacts > 0) {
      const sync = document.createElement("span");
      sync.className = "acc-contacts";
      sync.title = "Address book synced — chats can be matched to order ids.";
      sync.textContent = account.contacts + " contacts";
      identity.appendChild(sync);
    }

    row.appendChild(identity);

    const side = document.createElement("span");
    side.className = "account-side";

    const pill = document.createElement("span");
    pill.className = accountPillClass(account);
    pill.textContent = accountStatusLabel(account);
    side.appendChild(pill);

    if (linked) {
      // No QR for a linked device: the green badge replaces the scan action.
      const linkedMark = document.createElement("span");
      linkedMark.className = "account-linked";
      linkedMark.title = "Linked — no QR code is needed for this account.";
      linkedMark.setAttribute("aria-label", "Linked");
      linkedMark.innerHTML = '<i class="fa-solid fa-circle-check"></i>';
      side.appendChild(linkedMark);
    } else {
      const link = document.createElement("button");
      link.type = "button";
      link.className = "row-edit";
      link.title = "Show the QR code to link this WhatsApp account";
      link.setAttribute("aria-label", "Link " + (account.label || account.name));
      link.innerHTML = '<i class="fa-solid fa-qrcode"></i>';
      link.addEventListener("click", () => showAccountQr(account));
      side.appendChild(link);
    }

    // Per-account auto-reply mark ("enable for this WhatsApp").
    const arMark = document.createElement("button");
    arMark.type = "button";
    arMark.className = "row-edit ar-mark";
    arMark.dataset.account = account.name;
    arMark.dataset.linked = linked ? "1" : "";
    const arOn = accountAutoReplyOn(account.name, linked);
    arMark.classList.toggle("is-on", arOn);
    arMark.classList.toggle("is-offline", !linked);
    arMark.classList.toggle("is-idle", linked && !arOn);
    arMark.title = !linked
      ? "Link this WhatsApp first — auto reply cannot run without a login"
      : arOn
        ? "Auto reply is listening for this account — click to stop it"
        : "Linked, but auto reply is off for this account — click to start it";
    arMark.setAttribute("aria-label", arMark.title);
    arMark.innerHTML = '<i class="fa-solid fa-robot"></i>';
    arMark.addEventListener("click", () => toggleAccountAutoReply(account, arMark, linked));
    side.appendChild(arMark);

    // App state carries the contact names the run matches internal ids
    // against.  Refreshing it is the explicit fix for a renamed chat that
    // keeps answering MISSING after WhatsApp refused a patch.
    const repair = document.createElement("button");
    repair.type = "button";
    repair.className = "row-edit";
    repair.dataset.account = account.name;
    repair.title = linked
      ? "Re-sync WhatsApp data (contact names) for this account"
      : "Link this WhatsApp first — there is no app state to sync yet";
    repair.setAttribute("aria-label", repair.title);
    repair.innerHTML = '<i class="fa-solid fa-arrows-rotate"></i>';
    repair.disabled = !linked;
    repair.addEventListener("click", () => onRepairSync(account, repair));
    side.appendChild(repair);

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "row-edit row-remove";
    remove.title = "Remove this account — unlinks the device and deletes its local session";
    remove.setAttribute("aria-label", "Remove " + (account.label || account.name));
    remove.innerHTML = '<i class="fa-solid fa-xmark"></i>';
    remove.addEventListener("click", () => onRemoveAccount(account));
    side.appendChild(remove);

    row.appendChild(side);
    list.appendChild(row);
  });
  loadAutoReplyAccountMarks();
}

/* One status line for Add / Remove / Save.  Errors used to go only to the
   terminal, which made a failed Add look like a dead button in Settings. */
let accountsMsgTimer = null;
function showAccountsMessage(text, tone) {
  const msg = $("accounts-msg");
  if (!msg) return;
  msg.textContent = String(text || "");
  msg.classList.toggle("is-ok", tone === "ok");
  msg.classList.toggle("is-error", tone === "error");
  msg.classList.toggle("is-warn", tone === "warn");
  clearTimeout(accountsMsgTimer);
  if (text) {
    accountsMsgTimer = setTimeout(() => {
      msg.textContent = "";
      msg.classList.remove("is-ok", "is-error", "is-warn");
    }, 5000);
  }
}

async function loadAccounts(options) {
  const opts = options || {};
  if (accountsLoading) return false;
  if (accountsDirty && opts.force !== true) {
    if (opts.manual) {
      showAccountsMessage(
        "Save the ticked accounts first — a refresh would clear your changes.",
        "error"
      );
    }
    return false;
  }
  accountsLoading = true;
  let loaded = false;
  try {
    await callBridge(async (a) => {
      const info = await a.get_whatsapp_accounts();
      if (info) {
        accountsServerOk = info.server_ok === true;
        renderAccounts(info.accounts || []);
        renderAccountSummary(info.accounts || []);
        // A force read is an intentional replacement (after Add / Remove);
        // a normal read never clears a tick the seller just made while the
        // request was in flight.
        if (opts.force === true) setAccountsDirty(false);
        loaded = true;
      }
    });
  } finally {
    accountsLoading = false;
  }
  return loaded;
}

async function saveAccounts(silent) {
  const payload = accountRows.map((a) => ({
    name: a.name,
    label: a.label,
    enabled: a.enabled === true,
  }));
  const res = await callBridge((a) => a.save_whatsapp_accounts(payload));
  if (res && res.ok) {
    setAccountsDirty(false);
    if (!silent) showAccountsMessage("✓ Saved", "ok");
    appendLog("— WhatsApp accounts saved: " +
      (payload.filter((p) => p.enabled).map((p) => p.label).join(", ") ||
        "none ticked") + " —");
    loadAccountSummary();
    return true;
  }
  showAccountsMessage("✗ " + ((res && res.error) || "could not save"), "error");
  return false;
}

async function ensureAccountsSaved() {
  if (!accountsDirty) return true;
  return await saveAccounts(true);
}

async function onRemoveAccount(account) {
  const name = String((account && account.name) || "").trim();
  if (!name || accountBusy) return;
  const label = account.label || name;
  const confirmed = await askConfirm(
    "This logs the linked device out and deletes its local WhatsApp session. " +
    "Orders already collected are not touched.",
    { title: 'Remove "' + label + '"?', confirmLabel: "Remove" }
  );
  if (!confirmed) return;
  if (!(await ensureAccountsSaved())) return;

  accountBusy = true;
  showAccountsMessage("Removing " + label + "…");
  // The same action is available on the Dashboard card, where #accounts-msg
  // is hidden: the footer hint is the feedback in both places.
  showWaHint("Removing " + label + "…");
  try {
    const res = await callBridge((a) => a.delete_whatsapp_account(name));
    if (!res || !res.ok) {
      const reason = (res && res.error) || "could not remove the account";
      showAccountsMessage("✗ " + reason, "error");
      showWaHint("✗ " + reason, "error");
      appendLog("ERROR: could not remove the account '" + name + "' — " +
        ((res && res.error) || "unknown error"));
      if (res && res.auto_reply_stopped) {
        appendLog("Auto reply was stopped for '" + name + "'.");
      }
      return;
    }
    qrLinkedAccounts.delete(name);
    if (qrAccountName === name) closeAccountQr();
    const warning = String((res && res.warning) || "").trim();
    if (warning) {
      showAccountsMessage("✓ " + label + " removed — " + warning, "warn");
      showWaHint("✓ " + label + " removed — " + warning, "warn");
      appendLog("WARNING: " + warning);
    } else {
      showAccountsMessage("✓ " + label + " removed", "ok");
      showWaHint("✓ " + label + " removed", "ok");
    }
    if (res.auto_reply_stopped) {
      appendLog("Auto reply was stopped for '" + name + "'.");
    }
    appendLog("— Account '" + label + "' (" + name + ") removed —");
    await loadAccounts({ force: true });
  } finally {
    accountBusy = false;
  }
}

async function onRepairSync(account, btn) {
  const name = String((account && account.name) || "").trim();
  if (!name || !btn || btn.disabled) return;
  const label = account.label || name;
  showAccountsMessage("Re-syncing WhatsApp data for " + label + "…");
  appendLog("— Re-syncing WhatsApp data (contact names) for " + name + " —");
  btn.disabled = true;
  btn.classList.add("is-busy");
  try {
    const res = await callBridge((a) => a.repair_whatsapp_sync(name));
    if (!res || !res.ok) {
      showAccountsMessage(
        "✗ " + ((res && res.error) || "could not re-sync"), "error"
      );
      appendLog("ERROR: could not re-sync " + name + " — " +
        ((res && res.error) || "unknown error"));
      return;
    }
    const contacts = parseInt(res.contacts, 10) || 0;
    if (contacts > 0) {
      showAccountsMessage(
        "✓ Re-synced " + contacts.toLocaleString() + " contact(s) for " +
          label + " — new chats should now resolve", "ok"
      );
      appendLog("Re-synced " + contacts + " contact(s) for " + name +
        " (app-state repair running in the background)");
    } else {
      showAccountsMessage("✓ Re-sync started for " + label +
        " — keep WhatsApp open on the phone, then check again", "ok");
    }
    await loadAccounts({ force: true });
  } finally {
    setTimeout(() => {
      btn.disabled = false;
      btn.classList.remove("is-busy");
    }, 2500);
  }
}

/* ---- Dashboard: the accounts the next run will actually visit ------- */
function summaryChip(text, extraClass) {
  const chip = document.createElement("span");
  chip.className = "acc-chip" + (extraClass ? " " + extraClass : "");
  chip.textContent = text;
  return chip;
}

/* One line of address-book state for a panel row.  Until the book lands no
   one-to-one chat can be matched to an order id, so the panel says so instead
   of letting a run answer MISSING. */
function accountContactsText(account) {
  if (!account) return "";
  if (account.contacts_syncing === true) return "contacts syncing…";
  const count = parseInt(account.contacts, 10) || 0;
  if (count > 0) return count.toLocaleString() + " contacts synced";
  if (accountIsLinked(account)) return "contacts not synced yet";
  return "";
}

function setAccountsStripState(rows, ticked) {
  const nameEl = $("accounts-strip-name");
  if (!nameEl) return;

  let text = "";
  let tone = "acc-muted";
  let title = "";

  if (!rows.length) {
    text = accountsServerOk
      ? "No live WhatsApp session"
      : "No WhatsApp account yet";
    title = accountsServerOk
      ? "No live session — open the manager to link a phone"
      : "The WhatsApp transport did not answer — check the connection";
  } else if (!ticked.length) {
    text = "No account selected for this run";
    tone = "acc-warn";
    title = "Open the WhatsApp manager and press Use on an account";
  } else if (ticked.length === 1) {
    const a = ticked[0];
    text = "Collecting from " + (a.me || a.label || a.name);
    tone = accountIsLinked(a) ? "acc-ok" : "acc-warn";
    title = [a.me, a.label || a.name, a.name, accountStatusLabel(a),
      accountContactsText(a)].filter(Boolean).join(" · ");
  } else {
    text = "Collecting from " +
      ticked.map((a) => a.me || a.label || a.name).join(", ");
    tone = ticked.some(accountIsLinked) ? "acc-ok" : "acc-warn";
    title = ticked.map((a) => a.me || a.label || a.name).join(" · ");
  }

  nameEl.textContent = text;
  nameEl.title = title;
  const dot = $("accounts-strip-dot");
  if (dot) dot.className = "acc-dot " + tone;
  const strip = $("accounts-strip");
  if (strip) strip.title = title;
}

function renderAccountSummary(accounts) {
  // The Settings hero and the nav column read the same live account list.
  renderWhatsAppSummary(accounts);
  renderNavAccounts(accounts);

  const rows = liveAccountRows(accounts);
  const ticked = rows.filter((a) => a.enabled === true);

  setAccountsStripState(rows, ticked);
  renderWaPanel(accounts);
  renderWaDashCard(accounts);
}

async function loadAccountSummary() {
  await callBridge(async (a) => {
    const info = await a.get_whatsapp_accounts();
    if (info) {
      accountsServerOk = info.server_ok === true;
      renderAccountSummary(info.accounts || []);
    }
  });
}

/* ------------------------------------- WhatsApp manager (header pill) */
/* The pill in the top-right opens a live panel: every account with its real
   connection state, its address-book sync, a QR button while it still needs a
   phone, and **Use** — switching the next run to that one account.  The panel
   is the dashboard's own view of the same data Settings reads; it never
   writes anything except the tick boxes, through save_whatsapp_accounts. */

const WA_PANEL_POLL_MS = 8000;
let waPanelOpen = false;
let waPanelAccounts = [];
let waPanelSignature = "";
let waPanelTimer = null;
let waPanelBusy = false;
let waPanelLastRead = 0;
let waPanelHintTimer = null;

function waPanelPosition() {
  const panel = $("wa-panel");
  const btn = $("btn-accounts-strip");
  if (!panel || !btn) return;
  const rect = btn.getBoundingClientRect();
  const width = Math.min(392, Math.max(280, window.innerWidth - 24));
  panel.style.width = width + "px";
  const left = Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12));
  panel.style.left = Math.round(left) + "px";
  panel.style.top = Math.round(rect.bottom + 8) + "px";
}

function openWaPanel() {
  const panel = $("wa-panel");
  const btn = $("btn-accounts-strip");
  if (!panel) return;
  waPanelOpen = true;
  panel.classList.remove("hidden");
  if (btn) btn.setAttribute("aria-expanded", "true");
  waPanelPosition();
  renderWaPanel(waPanelAccounts);
  loadWaPanel();
  if (!waPanelTimer) {
    waPanelTimer = setInterval(() => {
      if (!waPanelOpen) return;
      loadWaPanel();
    }, WA_PANEL_POLL_MS);
  }
}

function closeWaPanel() {
  const panel = $("wa-panel");
  const btn = $("btn-accounts-strip");
  if (!panel) return;
  waPanelOpen = false;
  panel.classList.add("hidden");
  if (btn) btn.setAttribute("aria-expanded", "false");
  if (waPanelTimer) {
    clearInterval(waPanelTimer);
    waPanelTimer = null;
  }
}

function toggleWaPanel() {
  if (waPanelOpen) closeWaPanel();
  else openWaPanel();
}

/* Re-read the live account list for the panel.  renderAccountSummary() is the
   one painter: it updates the header pill, the nav leaves and the panel from
   the same answer, so they can never disagree. */
async function loadWaPanel() {
  await callBridge(async (a) => {
    const info = await a.get_whatsapp_accounts();
    if (!info) return;
    accountsServerOk = info.server_ok === true;
    waPanelLastRead = Date.now();
    renderAccountSummary(info.accounts || []);
  });
}

async function onWaPanelRefresh() {
  const btn = $("btn-wa-panel-refresh");
  if (btn) {
    btn.disabled = true;
    btn.classList.add("is-spinning");
  }
  try {
    await loadWaPanel();
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.classList.remove("is-spinning");
    }
  }
}

/* One status line for both surfaces (the popover and the dashboard card).
   The card's quiet line is normally its "Collecting from …" summary, so a
   transient success / error puts that summary back when it expires. */
let waHintActive = false;
let waDashDefaultHint = "Reading the accounts…";

function showWaHint(text, tone) {
  waHintActive = true;
  ["wa-panel-hint", "wa-dash-hint"].forEach((id) => {
    const hint = $(id);
    if (!hint) return;
    hint.textContent = String(text || "");
    hint.classList.toggle("is-ok", tone === "ok");
    hint.classList.toggle("is-error", tone === "error");
    hint.classList.toggle("is-warn", tone === "warn");
  });
  clearTimeout(waPanelHintTimer);
  waPanelHintTimer = setTimeout(() => {
    waHintActive = false;
    const panelHint = $("wa-panel-hint");
    if (panelHint) {
      panelHint.textContent = "Switching applies to the next run.";
      panelHint.classList.remove("is-ok", "is-error", "is-warn");
    }
    const dashHint = $("wa-dash-hint");
    if (dashHint) {
      dashHint.textContent = waDashDefaultHint;
      dashHint.classList.remove("is-ok", "is-error", "is-warn");
    }
  }, 6000);
}

function waPanelTimeText() {
  if (!waPanelLastRead) return "";
  const time = new Date(waPanelLastRead);
  return "updated " + time.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/* Switch the next run to one account: exactly one tick box stays on.  The
   save goes through the same bridge Settings uses, so config.yaml and the
   Settings list cannot drift apart. */
async function switchWhatsApp(name) {
  const account = String(name || "").trim();
  if (!account || waPanelBusy) return;
  const rows = waPanelAccounts.slice();
  const target = rows.find((a) => a.name === account);
  if (!target) return;
  const ticked = rows.filter((a) => a.enabled === true);
  if (target.enabled === true && ticked.length === 1) {
    showWaHint("Already collecting from " + (target.label || target.name), "ok");
    return;
  }

  waPanelBusy = true;
  renderWaPanel(rows);
  try {
    const payload = rows.map((a) => ({
      name: a.name,
      label: a.label,
      enabled: a.name === account,
    }));
    const res = await callBridge((a) => a.save_whatsapp_accounts(payload));
    if (!res || !res.ok) {
      const error = (res && res.error) || "could not switch the account";
      appendLog("ERROR: could not switch WhatsApp — " + error);
      showWaHint("✗ " + error, "error");
      return;
    }
    setAccountsDirty(false);
    const label = target.label || target.name;
    appendLog("— Collecting from '" + label + "' (" + target.name + ") —");
    // The Settings list carries the same tick.  Reload it only when it is on
    // screen; a hidden pane is read fresh when it opens.
    const settings = $("view-settings");
    if (settings && !settings.classList.contains("hidden")) {
      await loadAccounts({ force: true });
    }
    await loadAccountSummary();
    showWaHint("✓ Now collecting from " + label, "ok");
  } finally {
    waPanelBusy = false;
    if (waPanelOpen) renderWaPanel(waPanelAccounts);
  }
}

/* Address-book state in one shape, shared by the popover and the dashboard
   card: "contacts syncing…" until the book lands, then the real count. */
function waContactsInfo(account, isLinked) {
  if (account && account.contacts_syncing === true) {
    return { text: "contacts syncing…", syncing: true };
  }
  const count = parseInt(account && account.contacts, 10) || 0;
  if (count > 0) {
    return { text: count.toLocaleString() + " contacts synced", syncing: false };
  }
  if (isLinked) {
    return { text: "contacts not synced yet", syncing: false };
  }
  return { text: "not linked", syncing: false };
}

function renderWaPanel(accounts) {
  const list = $("wa-panel-list");
  if (!list) return;
  waPanelAccounts = liveAccountRows(accounts);

  const rows = waPanelAccounts;
  const ticked = rows.filter((a) => a.enabled === true);
  const linked = rows.filter(accountIsLinked).length;
  const syncing = rows.filter((a) => a.contacts_syncing === true).length;

  // Status line: the panel's own one-glance answer.
  const statusDot = $("wa-panel-status-dot");
  const statusText = $("wa-panel-status-text");
  if (statusDot) {
    statusDot.className = "acc-dot " + (
      !accountsServerOk ? "acc-muted"
        : rows.length && linked === rows.length ? "acc-ok"
          : "acc-warn"
    );
  }
  if (statusText) {
    let text = "No live WhatsApp session";
    if (!accountsServerOk) {
      text = rows.length
        ? "Transport offline — showing the saved list"
        : "WhatsApp transport not connected";
    } else if (rows.length) {
      text = linked + " of " + rows.length + " linked";
      if (syncing) text += " · " + syncing + " syncing contacts";
      if (!ticked.length) text += " · nothing selected";
    }
    statusText.textContent = text;
  }
  const synced = $("wa-panel-synced");
  if (synced) synced.textContent = waPanelTimeText();

  // Rebuild the rows only when something visible changed, so an 8 s poll can
  // never steal the hover or the focus from under the cursor.
  const signature = JSON.stringify({
    serverOk: accountsServerOk,
    busy: waPanelBusy,
    rows: rows.map((a) => [
      a.name, a.label, a.enabled, a.status, a.me,
      a.contacts | 0, a.contacts_syncing === true,
      a.live === true, a.known === true, a.unknown === true,
      accountIsLinked(a),
    ]),
  });
  if (signature === waPanelSignature) return;
  waPanelSignature = signature;
  list.innerHTML = "";

  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "wa-panel-empty";
    empty.textContent = accountsServerOk
      ? "No live session — link a phone to start collecting."
      : "No WhatsApp account yet — add one in Settings.";
    list.appendChild(empty);
    return;
  }

  rows.forEach((account) => {
    const isLinked = accountIsLinked(account);
    const active = account.enabled === true;
    // "Active" only means *the* account once it is the only ticked one; with
    // several ticked a click on any of them collapses the run to that one.
    const sole = active && ticked.length === 1;

    const row = document.createElement("div");
    row.className = "wa-panel-row" + (active ? " is-active" : "");
    row.dataset.account = account.name;
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.title = sole
      ? "A run collects from this account — choose another to switch"
      : active
        ? "Click to collect from only this account"
        : "Switch the next run to this account";

    const dot = document.createElement("span");
    dot.className = isLinked
      ? "acc-dot acc-ok"
      : accountStatusClass(account.status);
    dot.title = accountStatusLabel(account);
    row.appendChild(dot);

    const identity = document.createElement("span");
    identity.className = "wa-panel-identity";

    const label = document.createElement("span");
    label.className = "wa-panel-name";
    label.textContent = account.label || account.name;
    identity.appendChild(label);

    const sub = document.createElement("span");
    sub.className = "wa-panel-sub";
    const primary = account.me || account.name;
    sub.textContent = primary === account.name
      ? primary
      : primary + " · " + account.name;
    identity.appendChild(sub);

    const contacts = waContactsInfo(account, isLinked);
    const sync = document.createElement("span");
    sync.className = "wa-panel-sync" + (contacts.syncing ? " is-syncing" : "");
    if (contacts.syncing) {
      const icon = document.createElement("i");
      icon.className = "fa-solid fa-arrows-rotate";
      icon.setAttribute("aria-hidden", "true");
      sync.appendChild(icon);
      sync.appendChild(document.createTextNode(" " + contacts.text));
    } else {
      sync.textContent = contacts.text;
    }
    identity.appendChild(sync);
    row.appendChild(identity);

    const side = document.createElement("span");
    side.className = "wa-panel-side";

    const pill = document.createElement("span");
    pill.className = accountPillClass(account);
    pill.textContent = accountStatusLabel(account);
    side.appendChild(pill);

    if (!isLinked) {
      const qr = document.createElement("button");
      qr.type = "button";
      qr.className = "row-edit";
      qr.title = "Show the QR code to link this account";
      qr.setAttribute("aria-label", "Link " + (account.label || account.name));
      const icon = document.createElement("i");
      icon.className = "fa-solid fa-qrcode";
      icon.setAttribute("aria-hidden", "true");
      qr.appendChild(icon);
      qr.addEventListener("click", (event) => {
        event.stopPropagation();
        closeWaPanel();
        showAccountQr(account);
      });
      side.appendChild(qr);
    }

    const use = document.createElement("button");
    use.type = "button";
    use.className = "wa-panel-use" + (active ? " is-active" : "");
    use.textContent = active ? "Active" : "Use";
    use.disabled = sole || waPanelBusy;
    use.title = sole
      ? "This account is already the one a run collects from"
      : active
        ? "Collect from only this account"
        : "Collect from this account instead";
    use.addEventListener("click", (event) => {
      event.stopPropagation();
      switchWhatsApp(account.name);
    });
    side.appendChild(use);
    row.appendChild(side);

    row.addEventListener("click", () => {
      if (!sole) switchWhatsApp(account.name);
    });
    row.addEventListener("keydown", (event) => {
      const key = event.key;
      if (key !== "Enter" && key !== " ") return;
      event.preventDefault();
      if (!sole) switchWhatsApp(account.name);
    });
    list.appendChild(row);
  });
}

/* -------------------------- WhatsApp card (dashboard, right column) */
/* The Dashboard WhatsApp card, reduced to its two survivors: the state chip
   and the collecting target line (plus the Manage-accounts link in the
   markup).  It still paints from renderAccountSummary(), so it can never
   disagree with the popover and Settings. */
function renderWaDashCard(accounts) {
  /* The card keeps only the collecting target line, the state chip and the
     Manage-accounts link (the seller asked for exactly that).  The session
     rows, pairing drawer and auto-reply bar were removed from it; they live
     in Settings → WhatsApp and the accounts panel now. */
  const rows = liveAccountRows(accounts);
  const ticked = rows.filter((a) => a.enabled === true);
  const linked = rows.filter(accountIsLinked).length;

  const state = $("wa-dash-state");
  if (state) {
    let text = "No account";
    let tone = "idle";
    if (!accountsServerOk) {
      text = rows.length ? "Offline" : "Not connected";
      tone = "warn";
    } else if (rows.length) {
      text = linked + "/" + rows.length + " linked";
      tone = linked === rows.length ? "ok" : "warn";
    }
    state.textContent = text;
    state.dataset.state = tone;
  }

  // The card's quiet line is the collecting summary; a transient switch
  // message borrows it for a few seconds (showWaHint restores this string).
  let defaultHint;
  if (!accountsServerOk) {
    defaultHint = rows.length
      ? "WhatsApp is not answering — showing the saved accounts."
      : "WhatsApp is not connected yet.";
  } else if (!rows.length) {
    defaultHint = "Target: none — link a phone to start.";
  } else if (!ticked.length) {
    defaultHint = "Target: none selected for this run.";
  } else {
    defaultHint = "Target: " +
      ticked.map((a) => a.me || a.label || a.name).join(", ");
  }
  const syncingTicked = ticked.filter(
    (a) => a.contacts_syncing === true
  ).length;
  if (syncingTicked) {
    defaultHint += " · syncing contacts";
  }
  waDashDefaultHint = defaultHint;
  const dashHint = $("wa-dash-hint");
  if (dashHint && !waHintActive) dashHint.textContent = defaultHint;
}

/* Auto reply needs a real WhatsApp login: with no session — or a session that
   has not linked its phone yet — Start stays disabled instead of failing after
   the click.  A listener that is already running can always be stopped. */
function paintWaDashAutoReplyButton(rows) {
  const btn = $("btn-wa-dash-ar");
  if (!btn) return;
  const list = Array.isArray(rows) ? rows : liveAccountRows(accountRows);
  const ready = list.some(accountIsLinked);
  const running = autoReplyRunning === true;
  btn.disabled = !ready && !running;
  btn.title = running
    ? "Stop the auto-reply listener"
    : ready
      ? "Start the auto-reply listener for the linked accounts"
      : "Link a phone first — auto reply cannot run without a WhatsApp login";
}

/* The Dashboard's "Collecting from" strip gets one quiet summary a minute.
   Settings → WhatsApp is deliberately manual: it reads when the pane opens
   and when the seller presses **Refresh status**.  No background loop touches
   the account card, so an in-flight click is never replaced under the cursor. */
const ACCOUNTS_POLL_MS = 60000;
let accountsPollTimer = null;

function startAccountsPolling() {
  if (accountsPollTimer) return;
  accountsPollTimer = setInterval(() => {
    const badge = $("runtime-badge");
    if (badge && !badge.classList.contains("hidden")) return;
    const settings = $("view-settings");
    if (settings && !settings.classList.contains("hidden")) return;
    loadAccountSummary();
  }, ACCOUNTS_POLL_MS);
}

/* ------------------------------------------------- workspace nav tree */
/* The text column beside the icon rail is navigation only.  The quick rows
   reuse the Orders view's own filter, the account leaves and the counts are
   filled from data the app already loads, and the "+" buttons focus the run
   controls / start a fresh export.  The tree open/closed state survives a
   restart in localStorage. */

const WP_COLLAPSE_KEY = "ordercart.nav.collapsed";

function wpReadCollapsed() {
  try {
    const raw = localStorage.getItem(WP_COLLAPSE_KEY);
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list) ? list.map(String) : [];
  } catch (e) {
    return [];
  }
}

function wpWriteCollapsed(list) {
  try { localStorage.setItem(WP_COLLAPSE_KEY, JSON.stringify(list)); } catch (e) { /* private mode */ }
}

/* Show or hide one tree branch and keep the chevron in step. */
function wpSetTree(node, open) {
  if (!node) return;
  const body = $("wp-body-" + node.dataset.wpTree);
  node.classList.toggle("open", open);
  node.setAttribute("aria-expanded", String(open));
  if (body) body.hidden = !open;
}

function wpInitTrees() {
  const collapsed = wpReadCollapsed();
  document.querySelectorAll("[data-wp-tree]").forEach((node) => {
    const key = String(node.dataset.wpTree || "");
    wpSetTree(node, !collapsed.includes(key));
    node.addEventListener("click", () => {
      const open = !node.classList.contains("open");
      wpSetTree(node, open);
      const list = wpReadCollapsed().filter((k) => k !== key);
      if (!open) list.push(key);
      wpWriteCollapsed(list);
    });
  });
}

/* ------------------------------------------------ the full <-> rail sidebar */
/* The rail state lives on <html>: the inline head script restores it before the
   first paint, so a collapsed sidebar never flashes open.  The width animation
   is pure CSS - this only flips the class, remembers the choice and keeps the
   toggle's label honest. */

const SIDEBAR_RAIL_KEY = "ordercart_sidebar_collapsed";

function sidebarRailCollapsed() {
  return document.documentElement.classList.contains("sidebar--collapsed");
}

function paintSidebarRailToggle(collapsed) {
  const btn = $("btn-sidebar-toggle");
  if (!btn) return;
  btn.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
  btn.setAttribute("aria-label", btn.title);
  btn.setAttribute("aria-expanded", String(!collapsed));
}

function wpInitSidebarRail() {
  paintSidebarRailToggle(sidebarRailCollapsed());
  const btn = $("btn-sidebar-toggle");
  if (!btn) return;
  btn.addEventListener("click", () => {
    const collapsed = document.documentElement.classList.toggle("sidebar--collapsed");
    try {
      localStorage.setItem(SIDEBAR_RAIL_KEY, collapsed ? "1" : "0");
    } catch (e) { /* private mode: the class still applies for this session */ }
    paintSidebarRailToggle(collapsed);
  });
}

/* The section headers fold their own rows.  They start open, and the rail
   ignores them (CSS turns the header into a divider there, so every icon
   stays one click away). */
function wpInitGroupFolders() {
  document.querySelectorAll(".wp-group-title").forEach((head) => {
    const group = head.closest(".wp-group");
    if (!group) return;
    head.addEventListener("click", () => {
      if (sidebarRailCollapsed()) return;
      const folded = group.classList.toggle("is-collapsed");
      head.setAttribute("aria-expanded", String(!folded));
    });
  });
}

/* ------------------------------------------- "Collecting from" dropdown */
/* The account list collapses under its own header.  Only the wrapper state
   lives here: renderNavAccounts() still fills #wp-body-accounts, so ticking an
   account, its status dot and its click handler behave exactly as before. */

const OC_COLLECT_KEY = "oc_collecting_dropdown_open";

function ocReadCollectOpen() {
  try {
    const raw = localStorage.getItem(OC_COLLECT_KEY);
    if (raw === null) return true;
    return raw === "1" || raw === "true";
  } catch (e) {
    return true;
  }
}

function ocWriteCollectOpen(open) {
  try { localStorage.setItem(OC_COLLECT_KEY, open ? "1" : "0"); } catch (e) { /* private mode */ }
}

/* Paint the dropdown: header chevron, wrapper height and focus access. */
function ocSetCollecting(open) {
  const head = $("wp-acc-toggle");
  const body = $("wp-collapse-accounts");
  if (!head || !body) return;
  head.classList.toggle("open", open);
  head.setAttribute("aria-expanded", String(open));
  body.classList.toggle("open", open);
  body.setAttribute("aria-hidden", String(!open));
  try { body.inert = !open; } catch (e) { /* engine without inert */ }
}

function wpInitCollectingDropdown() {
  const head = $("wp-acc-toggle");
  if (!head) return;
  ocSetCollecting(ocReadCollectOpen());
  head.addEventListener("click", () => {
    const open = !head.classList.contains("open");
    ocSetCollecting(open);
    ocWriteCollectOpen(open);
  });
}

/* Count pills hide themselves at zero instead of showing a "0". */
function wpSetCount(id, value) {
  const el = $(id);
  if (!el) return;
  const n = Math.max(0, parseInt(value, 10) || 0);
  el.hidden = n === 0;
  el.textContent = String(n);
}

/* One leaf per WhatsApp account, under "Collecting from".
   Only sessions the server lists appear: an account deleted in WAHA is not
   part of the run any more (the strip beside the page title says so when it
   was ticked).  While the engine is offline the configured list is used. */
function renderNavAccounts(accounts) {
  const wrap = $("wp-body-accounts");
  if (!wrap) return;
  wrap.innerHTML = "";

  const all = Array.isArray(accounts) ? accounts : [];
  const rows = liveAccountRows(all);
  const ticked = rows.filter((a) => a.enabled === true);
  wpSetCount("wp-accounts-count", ticked.length);

  if (!rows.length) {
    const empty = document.createElement("button");
    empty.type = "button";
    empty.className = "wp-leaf";
    const text = document.createElement("span");
    text.className = "dim";
    // Two different nothings: no session anywhere, or a config that only
    // points at sessions WhatsApp does not have.
    text.textContent = accountsServerOk && all.length
      ? "no live session — link one"
      : "no account yet";
    empty.appendChild(text);
    empty.title = accountsServerOk && all.length
      ? "The configured accounts are not on the WhatsApp server — open Settings → Accounts"
      : "Add a WhatsApp account in Settings";
    empty.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("accounts");
    });
    wrap.appendChild(empty);
    return;
  }

  rows.forEach((account) => {
    const leaf = document.createElement("button");
    leaf.type = "button";
    leaf.className = "wp-leaf" + (account.enabled === true ? "" : " wp-leaf-off");

    const dot = document.createElement("span");
    dot.className = accountIsLinked(account) ? "acc-dot acc-ok" : accountStatusClass(account.status);
    dot.title = accountStatusLabel(account);
    leaf.appendChild(dot);

    const text = document.createElement("span");
    text.className = "wp-label";
    text.textContent = account.label || account.name;
    leaf.appendChild(text);

    leaf.title = [
      account.label || account.name,
      account.name,
      account.me,
      accountStatusLabel(account),
      account.enabled === true ? "collecting" : "not collected",
    ].filter(Boolean).join(" · ");
    leaf.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("accounts");
    });
    wrap.appendChild(leaf);
  });
}

/* Show the QR code of one account so the seller can link the phone. */
let qrRefreshTimer = null;
let qrCloseTimer = null;
let qrFetching = false;
let qrAccountName = "";

// The QR bridge call is deliberately direct (not callBridge): callBridge logs
// the exception and returns undefined, which used to surface as the useless
// "No QR code: unknown error".  The real exception belongs in the modal.
async function requestAccountQr(name) {
  const a = api();
  if (!a) throw new Error("the Python engine is not connected yet.");
  return await a.get_account_qr(name);
}

function showToast(message) {
  let host = document.getElementById("app-toasts");
  if (!host) {
    host = document.createElement("div");
    host.id = "app-toasts";
    document.body.appendChild(host);
  }
  const el = document.createElement("div");
  el.className = "app-toast";
  el.textContent = message;
  host.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 350);
  }, 3200);
}

function qrStopPolling() {
  clearInterval(qrRefreshTimer);
  qrRefreshTimer = null;
}

function qrRender(state, data) {
  const img = $("qr-image");
  const countdown = $("qr-countdown");
  const regen = $("btn-qr-regenerate");
  const pairing = $("qr-pairing");
  const success = $("qr-success");
  // Reset every panel before painting the requested state.
  img.classList.remove("is-expired");
  countdown.classList.add("hidden");
  countdown.classList.remove("is-warn");
  regen.classList.add("hidden");
  pairing.classList.add("hidden");
  success.classList.add("hidden");

  if (state === "linked") {
    const phone = String((data && data.phone) || "").trim();
    $("qr-linked-phone").textContent = phone ? "· " + phone : "";
    success.classList.remove("hidden");
    img.removeAttribute("src");
    return;
  }
  if (state === "pairing") {
    pairing.classList.remove("hidden");
    return;
  }
  if (state === "idle") {
    // No frame has landed yet: keep the "waiting" hint, never dim a code.
    $("qr-error").textContent =
      "Waiting for a fresh QR code — this can take up to 30 seconds…";
    return;
  }

  // waiting_qr / expired: paint the code (if it changed) and the countdown.
  const src = (data && data.qr_base64) ? data.qr_base64 : "";
  if (src && img.getAttribute("src") !== src) {
    img.src = src;
  }
  const secs = Number((data && data.seconds_left) != null
    ? data.seconds_left : 20);
  if (state === "expired" || secs <= 0) {
    img.classList.add("is-expired");
    countdown.classList.add("is-warn");
    countdown.textContent = "QR expired";
    regen.classList.remove("hidden");
    return;
  }
  // A live frame landed: clear the "Waiting for a fresh QR code…" line that
  // showAccountQr put up while the bridge was working.  Leaving it there made
  // a successfully opened QR look like a dead button.
  if (src && state === "waiting_qr") $("qr-error").textContent = "";
  countdown.classList.remove("hidden");
  countdown.textContent = "QR refreshes in " + secs + "s";
  if (secs <= 5) countdown.classList.add("is-warn");
}

function markAccountLinked(name, message) {
  const key = String(name || "").trim();
  if (!key) return;
  qrLinkedAccounts.set(key, Date.now());

  if (qrAccountName === key) {
    // The seller is looking at the modal: paint the success state, stop the
    // poll, toast, then close it after a short beat so the green check shows.
    qrStopPolling();
    qrRender("linked", { phone: "" });
    showToast("WhatsApp account '" + key + "' linked successfully");
    clearTimeout(qrCloseTimer);
    qrCloseTimer = setTimeout(closeAccountQr, 1500);
  }

  if (accountRows.length) renderAccounts(accountRows);
  if (!accountsDirty) loadAccounts();
  loadAccountSummary();
}

// Python pushes this from the neonize ConnectedEv / PairStatus(SUCCESS)
// handler, so the modal closes on the event instead of waiting for a poll.
function onWhatsAppLinked(name) {
  markAccountLinked(name);
}

async function refreshAccountQr(name) {
  if (qrFetching) return;
  qrFetching = true;
  try {
    let res;
    try {
      res = await requestAccountQr(name);
    } catch (err) {
      if (qrAccountName !== name) return;
      const detail = err && err.message ? err.message : String(err);
      appendLog("ERROR: could not read the QR code for '" + name + "' — " + detail);
      $("qr-image").removeAttribute("src");
      $("qr-error").textContent = "No QR code: " + detail;
      return;
    }

    // The seller may have closed this modal (or opened another account) while
    // the backend was waiting for a code.  Never paint a stale QR into it.
    if (qrAccountName !== name) return;

    if (res && res.ok && res.data_url) {
      // Even a slow backend answer must not repaint a QR after the link.
      if (accountIsLinked({ name: name })) {
        markAccountLinked(name, "Linked — this account is now connected.");
        return;
      }
      qrRender("waiting_qr", {
        qr_base64: res.data_url,
        seconds_left: res.seconds_left,
      });
      return;
    }

    if (!res) {
      $("qr-image").removeAttribute("src");
      $("qr-error").textContent =
        "No QR code: the Python engine did not answer — check the logs.";
      return;
    }

    const status = String(res.status || "").toUpperCase();
    const reason = String(res.error || res.hint || "").trim();
    const linked = status === "WORKING" || status === "STARTED" ||
      res.linked === true || /linked already/i.test(reason);
    if (linked) {
      markAccountLinked(name, "Linked — this account is now connected.");
      return;
    }

    // Never leave an expired/previous QR on screen while showing an error.
    $("qr-image").removeAttribute("src");
    $("qr-error").textContent = "No QR code: " +
      (reason || "the engine returned no reason — open the logs for details.");
  } finally {
    qrFetching = false;
  }
}

// 1-second live poll while the QR modal is open.  It drives the countdown,
// detects a rotated frame, and moves waiting_qr -> pairing -> linked.
async function pollQrStatus(name) {
  const a = api();
  if (!a || typeof a.get_qr_status !== "function") {
    // Very old bridge: fall back to the 2 s requestAccountQr poll.
    await refreshAccountQr(name);
    return;
  }
  let data;
  try {
    data = await a.get_qr_status(name);
  } catch (err) {
    return; // transient - keep the current frame; the next tick retries
  }
  if (qrAccountName !== name) return;
  if (!data || !data.ok) {
    if (!qrFetching) await refreshAccountQr(name);
    return;
  }

  const state = String(data.state || "waiting_qr");
  qrRender(state, data);

  if (state === "linked") {
    const phone = String(data.phone || "").trim();
    if (phone) qrRender("linked", { phone: phone });
    showToast("WhatsApp account '" + name + "' linked successfully" +
      (phone ? " (" + phone + ")" : ""));
    qrStopPolling();
    clearTimeout(qrCloseTimer);
    qrCloseTimer = setTimeout(closeAccountQr, 1500);
    if (accountRows.length) renderAccounts(accountRows);
    if (!accountsDirty) loadAccounts();
    loadAccountSummary();
  }
}

async function showAccountQr(account) {
  const name = (account && account.name) || "";
  if (!name) {
    appendLog("ERROR: this account has no session name.");
    return;
  }
  if (accountIsLinked(account)) {
    appendLog("— " + (account.label || name) +
      " is already linked — no QR code needed —");
    loadAccounts();
    return;
  }

  qrAccountName = name;
  $("qr-account-name").textContent = account.label || name;
  $("qr-error").textContent = "";
  $("qr-image").removeAttribute("src");
  $("qr-pairing").classList.add("hidden");
  $("qr-success").classList.add("hidden");
  $("btn-qr-regenerate").classList.add("hidden");
  // Restarting a dead session takes a few seconds - say so instead of
  // leaving the overlay blank.
  $("qr-error").textContent =
    "Waiting for a fresh QR code — this can take up to 30 seconds…";
  $("qr-overlay").classList.remove("hidden");

  qrStopPolling();
  clearTimeout(qrCloseTimer);
  qrCloseTimer = null;
  await refreshAccountQr(name);
  // The modal may have been closed (or switched to another account) while the
  // backend waited — never arm the timer for a name that is no longer shown.
  if (qrAccountName !== name || qrLinkedAccounts.has(name)) return;
  // WhatsApp rotates the pairing code every ~20 s.  Poll the live status once
  // a second while the modal is open (stopped on close / link).
  qrRefreshTimer = setInterval(() => pollQrStatus(name), 1000);
}

function closeAccountQr() {
  clearInterval(qrRefreshTimer);
  qrRefreshTimer = null;
  clearTimeout(qrCloseTimer);
  qrCloseTimer = null;
  qrAccountName = "";
  $("qr-overlay").classList.add("hidden");
  const img = $("qr-image");
  img.removeAttribute("src");
}

async function onAddAccount() {
  if (accountBusy) return;
  const name = $("account-new-name").value.trim();
  const label = $("account-new-label").value.trim() || name;
  if (!name) {
    showAccountsMessage("Give the new account a session name.", "error");
    appendLog("ERROR: give the new account a session name.");
    return;
  }
  if (!/^[A-Za-z0-9_.-]+$/.test(name)) {
    showAccountsMessage("Use letters, numbers, dots, dashes or underscores only.", "error");
    appendLog("ERROR: the session name '" + name + "' has unsupported characters.");
    return;
  }
  const existing = accountRows.find((a) => a.name === name);
  if (existing && accountIsLinked(existing)) {
    showAccountsMessage("'" + name + "' is already linked.", "error");
    appendLog("ERROR: the account '" + name + "' is already linked.");
    return;
  }
  if (!(await ensureAccountsSaved())) return;

  accountBusy = true;
  showAccountsMessage("Adding " + name + "…");
  try {
    // A name already in the list but not linked is a stale row: Add creates
    // that session again (the backend skips creation when it already exists).
    const res = await callBridge((a) => a.add_whatsapp_account(name, label));
    if (!res || !res.ok) {
      showAccountsMessage("✗ " + ((res && res.error) || "could not add the account"), "error");
      appendLog("ERROR: could not add the account — " +
        ((res && res.error) || "unknown error"));
      return;
    }
    $("account-new-name").value = "";
    $("account-new-label").value = "";
    showAccountsMessage(
      "✓ " + res.label + " " + (existing ? "re-created" : "added") + " — link it with the QR code.",
      "ok"
    );
    appendLog("— Account '" + res.label + "' " + (existing ? "re-created" : "added") +
      " (" + res.name + ")" + (res.status ? " — " + res.status : "") + " —");
    await loadAccounts({ force: true });
    const added = accountRows.find((a) => a.name === res.name);
    // Open the QR immediately: the seller pressed Add to link a phone, so an
    // extra click on the QR icon is exactly the step a new account got stuck on.
    // The list can lag a fresh session — the bridge answer is authoritative.
    if (!accountIsLinked(added || { name: res.name, label: res.label })) {
      showAccountQr(added || { name: res.name, label: res.label });
    }
  } finally {
    accountBusy = false;
  }
}

/* ------------------------------------------------- Test Image view --- */
/* Single-image playground: pick a screenshot → OCR + extract → show it. */

const TEST_IMAGE_BADGE = {
  OK: "badge badge-ok",
  TRUNC: "badge badge-trunc",
  NAME: "badge badge-name",
  ADDR: "badge badge-addr",
  FAILED: "badge badge-failed",
};

function setTestImageBadge(status) {
  const badge = $("test-image-badge");
  const key = String(status || "").toUpperCase();
  badge.className = TEST_IMAGE_BADGE[key] || "badge badge-other";
  badge.textContent = status || "—";
}

/* Show exactly one of: loader / result / empty / error. */
function setTestImagePanel(which) {
  $("test-image-loader").classList.toggle("hidden", which !== "loading");
  $("test-image-result").classList.toggle("hidden", which !== "result");
  $("test-image-empty").classList.toggle("hidden", which !== "empty");
  $("test-image-error").classList.toggle("hidden", which !== "error");
}

function clearTestImagePreview() {
  const img = $("test-image-preview");
  img.classList.add("hidden");
  img.removeAttribute("src");
  $("test-image-placeholder").classList.remove("hidden");
}

function showTestImageError(message) {
  setTestImagePanel("error");
  $("test-image-error").textContent = String(message || "Could not process the image.");
}

function resetTestImageView() {
  clearTestImagePreview();
  $("test-image-path").textContent = "";
  $("test-image-order-id").textContent = "—";
  $("test-image-name").textContent = "—";
  $("test-image-address").textContent = "—";
  $("test-image-confidence").textContent = "—";
  $("test-image-raw").textContent = "—";
  $("test-image-error").textContent = "";
  setTestImageBadge("");
  $("btn-select-image").disabled = false;
  setTestImagePanel("empty");
}

async function onSelectImage() {
  const a = api();
  if (!a) { appendLog("ERROR: Python engine not connected yet."); return; }

  let path = null;
  try {
    path = await a.select_image();
  } catch (err) {
    appendLog("ERROR: " + (err && err.message ? err.message : String(err)));
    return;
  }
  // Cancelled file dialog -> silent no-op (no error shown).
  if (!path) return;

  // 1) Preview (data URL: the page is served over http, so file:// is blocked).
  clearTestImagePreview();
  try {
    const dataUrl = await a.get_image_data_url(path);
    if (dataUrl) {
      const img = $("test-image-preview");
      img.src = dataUrl;
      img.classList.remove("hidden");
      $("test-image-placeholder").classList.add("hidden");
    }
  } catch (err) { /* preview is best-effort — ignore */ }

  $("test-image-path").textContent = String(path);

  // 2) Loading state while Python runs OCR in the background.
  $("btn-select-image").disabled = true;
  setTestImagePanel("loading");
  appendLog("▶ Test Image: reading " + String(path).split(/[\\/]/).pop() + " …");

  let result = null;
  try {
    result = await a.test_image(path);
  } catch (err) {
    $("btn-select-image").disabled = false;
    showTestImageError("Error: " + (err && err.message ? err.message : String(err)));
    return;
  }
  $("btn-select-image").disabled = false;

  if (!result || !result.success) {
    showTestImageError((result && result.error) || "Could not process the image.");
    appendLog("ERROR: Test Image failed — " + ((result && result.error) || "unknown error"));
    return;
  }

  // 3) Populate the results panel.
  $("test-image-order-id").textContent = result.order_id || "—";
  $("test-image-name").textContent = result.name || "—";
  $("test-image-address").textContent = result.address || "—";
  $("test-image-confidence").textContent =
    typeof result.confidence === "number"
      ? Math.round(result.confidence * 100) + "%"
      : "—";
  $("test-image-raw").textContent = result.raw_text || "(no text detected)";
  setTestImageBadge(result.status || "FAILED");
  setTestImagePanel("result");
  appendLog("— Test Image " + (result.status || "") + ": " + (result.order_id || "no order id") + " —");
}

/* ----------------------------------------------------- view switching */
const VIEWS = ["dashboard", "orders", "labels", "merge", "test-image", "logs", "settings"];

/* Each view carries its own heading for the header bar. */
const VIEW_HEADINGS = {
  dashboard: ["Dashboard", "Check & maintain your WhatsApp order extraction status."],
  orders: ["Orders", "Every order extracted from the chats — search, fix, export."],
  labels: ["Labels", "Print 4 × 6 shipping labels from the extracted orders."],
  merge: ["Merge old list", "Combine an old Notepad list with the extracted order IDs."],
  "test-image": ["Test an image", "Run the OCR engine on a single screenshot."],
  logs: ["Logs", "The full session log, oldest at the top."],
  settings: ["Settings", "WhatsApp accounts, processing, app updates and this PC's licence."],
};

function setPageHeading(name) {
  const entry = VIEW_HEADINGS[name] || VIEW_HEADINGS.dashboard;
  const title = $("page-title");
  const sub = $("page-sub");
  if (title) title.textContent = entry[0];
  if (sub) sub.textContent = entry[1];
}

function switchView(name) {
  // The QR modal is a global overlay now (it used to be a child of the hidden
  // Settings view). Dismiss it explicitly on navigation so it cannot float
  // over another view and so its 1-second get_qr_status poll stops.
  if (!$("qr-overlay").classList.contains("hidden")) closeAccountQr();
  if (name === "labels" && LABELS_UNDER_DEVELOPMENT) {
    appendLog("— Labels is under development — finish OCR + order-ID extraction first —");
    return;
  }
  setPageHeading(name);
  document.querySelectorAll(".nav-link").forEach((el) =>
    el.classList.toggle("active", el.dataset.view === name)
  );
  // The nav column's plain destinations mark the same current page.
  document.querySelectorAll(".wp-row[data-goto], .wp-row-main[data-goto]").forEach((el) => {
    const row = el.closest(".wp-row") || el;
    row.classList.toggle("active", el.dataset.goto === name);
  });
  VIEWS.forEach((v) =>
    $("view-" + v).classList.toggle("hidden", v !== name)
  );
  // Load fresh data every time the Orders view is opened, then keep it live.
  if (name === "orders") {
    loadOrders();
    refreshFailedCount();
    startOrdersLiveRefresh();
  } else {
    stopOrdersLiveRefresh();
  }
  // The Dashboard's "Collecting from" strip is a live view: re-read which
  // sessions WhatsApp actually has whenever the seller comes back to it.
  if (name === "dashboard") loadAccountSummary();
  // The label picker reads the same order file, plus the seller details.
  if (name === "labels") loadLabelsView();
  // The merge view needs the same date roster as the Orders toolbar.
  if (name === "merge") {
    Promise.resolve(loadOrders()).then(() => populateMergeDates(allOrderRows));
  }
  // The account list is only worth reading when the Settings view opens.
  if (name === "settings") {
    loadAccounts();
    loadAutoReplySettings();
  }
}

/* ------------------------------------------------------- online updates */
/* Python checks the public GitHub Releases channel in a background thread and
   pushes the answer with setUpdateInfo(...).  The modal + Settings card read
   that payload; every text is inserted with textContent, never innerHTML. */

let updateInfo = null;
let pendingRelease = null;
let dismissedRelease = null;
let updateBusy = false;

function formatBytes(value) {
  const n = Number(value || 0);
  if (!n) return "";
  if (n < 1024 * 1024) return Math.max(1, Math.round(n / 1024)) + " KB";
  return (n / (1024 * 1024)).toFixed(1) + " MB";
}

function versionNumbers(value) {
  return String(value || "").replace(/^v/i, "").split(/[.+-]/)
    .map((part) => parseInt(part, 10) || 0);
}

function isNewerVersion(latest, installed) {
  const a = versionNumbers(latest);
  const b = versionNumbers(installed);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0;
    const y = b[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}

/* One gate for every install action.  A cached "available" flag from an
   older check must never offer Restart & Install once the installed build
   caught up with the latest release. */
function releaseIsNewer(info) {
  if (!info || !info.ok || !info.update_available || !info.latest) return false;
  const installed = String(info.version || "").trim();
  return installed ? isNewerVersion(info.latest, installed) : true;
}

function releaseStatusText(info) {
  if (!info) return "not checked yet";
  if (info.disabled) return "automatic checks are off (config.yaml → update.enabled)";
  if (info.skipped) return "automatic checks are off — press Check for Updates";
  if (info.checking) return "checking…";
  if (!info.ok) return "check failed — " + (info.error || "unknown error");
  if (!releaseIsNewer(info)) {
    return info.latest ? "up to date — v" + info.latest : "up to date";
  }
  if (info.phase === "downloading") {
    const pct = info.total ? Math.round(100 * (info.received || 0) / info.total) : 0;
    return "downloading v" + (info.latest || "") + " — " + pct + "%";
  }
  if (info.phase === "verifying") return "verifying update v" + (info.latest || "") + "…";
  if (info.phase === "cancelled") return "download cancelled — v" + (info.latest || "") + " ready to retry";
  if (info.phase === "failed") return "download failed — " + (info.error || "unknown error");
  if (info.download_ready || info.phase === "ready") {
    return "update ready — v" + (info.latest || "") + " (one click to install)";
  }
  if (info.preparing) return "preparing update v" + (info.latest || "") + " in the background…";
  if (info.prepare_error) {
    return "update v" + (info.latest || "") + " is ready to retry — " + info.prepare_error;
  }
  if (info.update_available) {
    return "update available — v" + (info.latest || "") +
      (info.can_update ? "" : " (open Releases to download)");
  }
  if (info.latest) return "up to date — v" + info.latest;
  return "up to date";
}

function renderUpdate() {
  const info = updateInfo;
  const installed = (info && info.version) || "";
  if (installed) $("app-version").textContent = installed;
  $("update-current").textContent = installed || "—";
  $("update-latest").textContent =
    (info && info.ok && info.latest) ? "v" + info.latest : "—";
  $("update-status").textContent = releaseStatusText(info);

  const newer = releaseIsNewer(info);
  const phase = String((info && info.phase) || "");
  const canUpdate = Boolean(info && info.can_update);
  const busyDownload = phase === "downloading" || phase === "verifying";
  const ready = newer && canUpdate &&
    (Boolean(info && info.download_ready) || phase === "ready");

  // Restart & Install is only an action for a verified, ready payload.
  $("btn-apply-update").hidden = !ready;
  const installNote = $("update-install-note");
  if (installNote) installNote.hidden = !ready;
  const downloadBtn = $("btn-download-update");
  if (downloadBtn) {
    const showDownload = newer && canUpdate && !ready && !busyDownload;
    downloadBtn.hidden = !showDownload;
    downloadBtn.classList.toggle("hidden", !showDownload);
  }
  const cancelBtn = $("btn-cancel-update");
  if (cancelBtn) {
    cancelBtn.hidden = !busyDownload;
    cancelBtn.classList.toggle("hidden", !busyDownload);
  }

  const dot = $("update-dot");
  if (dot) dot.hidden = !newer;
}

function setUpdateInfo(info) {
  updateInfo = info || null;
  renderUpdate();
  if (!updateInfo || !updateInfo.release || !updateInfo.ok) return;
  if (!releaseIsNewer(updateInfo)) {
    pendingRelease = null;
    return;
  }
  pendingRelease = updateInfo;
  showUpdateModal(updateInfo, false);
}

function showUpdateModal(info, force) {
  if (!info) return;
  if (!force && dismissedRelease === (info.latest || "")) return;
  const overlay = $("update-overlay");
  const alreadyOpen = !overlay.classList.contains("hidden");
  $("update-modal-version").textContent = "v" + (info.latest || "");
  $("update-modal-size").textContent = formatBytes(info.size);
  $("update-modal-published").textContent = info.published
    ? "published " + String(info.published).slice(0, 10) : "";
  $("update-modal-notes").textContent =
    (info.notes || "").trim() || "No release notes were provided.";
  const phase = String(info.phase || "");
  const newer = releaseIsNewer(info);
  const pct = info.total ? Math.round(100 * (info.received || 0) / info.total) : 0;
  $("update-modal-msg").textContent = !newer
    ? "This version is up to date — nothing to install."
    : !info.can_update
    ? (info.note || "")
    : phase === "downloading"
      ? "Downloading v" + (info.latest || "") + " — " + pct + "%"
      : phase === "verifying"
        ? "Verifying the download…"
        : phase === "cancelled"
          ? "Download cancelled — press Download to try again."
          : phase === "failed"
            ? "Download failed — " + (info.error || "unknown error")
            : info.download_ready || phase === "ready"
              ? "Ready to install. OrderCart will close and reopen automatically."
              : info.prepare_error
                ? "Background download failed — " + info.prepare_error +
                  ". Press Download to retry."
                : "Download the update when you are ready — nothing is downloaded by a check.";
  // A background download finishing only changes the status line; do not
  // reset a progress bar the seller is already watching.
  if (!(alreadyOpen && !force)) {
    $("update-progress-wrap").classList.add("hidden");
    $("update-progress-fill").style.width = "0%";
    $("update-progress-text").textContent = "0%";
  }
  const busyDownload = phase === "downloading" || phase === "verifying";
  const installReady = newer && info.can_update &&
    (Boolean(info.download_ready) || phase === "ready");
  const downloadBtn = $("update-modal-download");
  if (downloadBtn) {
    const showDL = newer && info.can_update && !installReady && !busyDownload;
    downloadBtn.hidden = !showDL;
    downloadBtn.classList.toggle("hidden", !showDL);
    downloadBtn.disabled = !showDL;
  }
  const nowBtn = $("update-modal-now");
  nowBtn.hidden = !installReady;
  nowBtn.classList.toggle("hidden", !installReady);
  nowBtn.disabled = !installReady;
  $("update-modal-later").textContent = busyDownload
    ? "Cancel"
    : (newer && info.can_update ? "Later" : "Close");
  $("update-overlay").classList.remove("hidden");
}

function hideUpdateModal(remember) {
  $("update-overlay").classList.add("hidden");
  if (remember && pendingRelease) dismissedRelease = pendingRelease.latest || "";
}

function closeUpdateModal() {
  hideUpdateModal(true);
}

async function checkReleaseUpdates(manual) {
  if (updateBusy) return;
  if (manual) dismissedRelease = null;
  $("updates-msg").textContent = "checking…";
  const res = await callBridge((a) => a.check_release_updates(!!manual));
  $("updates-msg").textContent = "";
  if (!res) return;
  if (res.disabled) {
    updateInfo = res;
    renderUpdate();
    appendLog("Update check is off (config.yaml → update.enabled).");
    return;
  }
  if (res.skipped) {
    updateInfo = res;
    renderUpdate();
    appendLog("Automatic update checks are off — press Check for Updates.");
    return;
  }
  if (res.started || res.checking) {
    $("update-status").textContent = "checking…";
    return;                         // setUpdateInfo() arrives from Python
  }
  setUpdateInfo(res);
  if (!res.ok) {
    appendLog("WARN: update check — " + (res.error || "unknown error"));
  } else if (res.update_available) {
    appendLog("Update available: v" + (res.latest || ""));
  } else {
    appendLog("● OrderCart is up to date (" + (res.version || "") + ").");
  }
}

async function startReleaseDownload() {
  if (updateBusy || !pendingRelease) return;
  updateBusy = true;
  const msg = $("update-modal-msg");
  if (msg) msg.textContent = "Starting download…";
  const res = await callBridge((a) => a.start_release_download());
  updateBusy = false;
  if (!res || !res.ok) {
    if (msg) msg.textContent = (res && res.error) || "could not start the download";
    appendLog("ERROR: update download failed — " +
      ((res && res.error) || "unknown error"));
    return;
  }
  $("update-progress-wrap").classList.remove("hidden");
  if (msg) msg.textContent = "Downloading…";
}

async function cancelReleaseDownload() {
  const res = await callBridge((a) => a.cancel_release_download());
  const msg = $("update-modal-msg");
  if (res && res.ok) {
    if (msg) msg.textContent = "Download cancelled — press Download to try again.";
    appendLog("— Update download cancelled —");
    $("update-progress-wrap").classList.add("hidden");
  } else if (msg) {
    msg.textContent = (res && res.error) || "nothing to cancel";
  }
}

async function startReleaseUpdate() {
  if (updateBusy || !pendingRelease) return;
  updateBusy = true;
  $("update-modal-now").disabled = true;
  $("update-modal-later").disabled = true;
  $("update-modal-close").disabled = true;
  $("update-modal-msg").textContent = "Starting download…";
  const res = await callBridge((a) => a.authorize_release_update());
  if (!res || !res.ok) {
    updateBusy = false;
    $("update-modal-now").disabled = false;
    $("update-modal-later").disabled = false;
    $("update-modal-close").disabled = false;
    $("update-modal-msg").textContent =
      (res && res.error) || "could not start the update";
    if (res && res.url) openReleasePage();
    return;
  }
  $("update-progress-wrap").classList.remove("hidden");
  $("update-modal-msg").textContent = res.ready
    ? "Installing… OrderCart will restart automatically."
    : res.preparing
      ? "Finishing the background download…"
      : "Downloading the verified update…";
}

function updateDownloadStarted() {
  updateBusy = true;
  $("update-progress-wrap").classList.remove("hidden");
  $("update-modal-msg").textContent = "Downloading the verified update…";
}

function updateDownloadProgress(received, total) {
  const bytes = Number(received || 0);
  const size = Number(total || 0);
  const pct = size > 0 ? Math.min(100, Math.round((bytes / size) * 100)) : 0;
  $("update-progress-fill").style.width = pct + "%";
  $("update-progress-text").textContent = size > 0
    ? pct + "% · " + formatBytes(bytes) + " of " + formatBytes(size)
    : formatBytes(bytes) + " downloaded";
}

function updateDownloadFailed(message) {
  updateBusy = false;
  if (updateInfo) {
    updateInfo.preparing = false;
    updateInfo.download_ready = false;
    updateInfo.prepare_error = message || "unknown error";
    renderUpdate();
  }
  $("update-modal-now").disabled = false;
  $("update-modal-later").disabled = false;
  $("update-modal-close").disabled = false;
  $("update-modal-msg").textContent =
    "Update failed — " + (message || "unknown error");
  $("updates-msg").textContent = "update failed";
  appendLog("WARN: update failed — " + (message || "unknown error"));
}

function updateApplying() {
  updateBusy = true;
  $("update-progress-fill").style.width = "100%";
  $("update-progress-text").textContent = "100%";
  $("update-modal-msg").textContent =
    "Installing… OrderCart will restart automatically.";
  $("update-modal-now").disabled = true;
  $("update-modal-later").disabled = true;
  $("update-modal-close").disabled = true;
  $("updates-msg").textContent = "installing…";
}

function openReleasePage() {
  callBridge((a) => a.open_releases());
}

/* ------------------------------------------------------- status banner */
/* One non-blocking banner for config.yaml problems.  A WAHA that is simply
   offline is *not* a banner: Docker Desktop being closed is normal, so it is
   reported by the compact runtime badge in the header instead. */

function showBanner(text, kind) {
  const banner = $("app-banner");
  if (!banner) return;
  banner.classList.toggle("error", kind === "error");
  $("app-banner-text").textContent = text;
  banner.classList.remove("hidden");
}

function hideBanner() {
  const banner = $("app-banner");
  if (banner) banner.classList.add("hidden");
}

/* ------------------------------------------------- runtime health badge */
/* Installation (the one-time wizard) and runtime (Docker / WAHA are up *now*)
   are different questions.  The badge answers the second one, so a closed
   Docker Desktop never brings the setup popup back and never spams the
   terminal with WinError 10061. */
const RUNTIME_POLL_MS = 5000;
const RUNTIME_POLL_TRIES = 24;   /* ~2 min after "Start Engine" */
let runtimePollTimer = null;
let runtimePollLeft = 0;

/* WinError 10061 / "connection refused" means one thing to the seller: the
   engine is not running.  The raw socket text belongs in the tooltip only. */
function shortRuntimeError(text) {
  const raw = String(text || "").trim();
  if (!raw) return "the engine is not running";
  if (/10061|actively refused|Connection refused|Max retries|NewConnectionError|timed out|Timeout/i.test(raw)) {
    return "the engine is not running";
  }
  return raw.length > 120 ? raw.slice(0, 117) + "…" : raw;
}

function renderRuntimeBadge(health) {
  const badge = $("runtime-badge");
  if (!badge) return;
  if (!health || health.online) {
    badge.classList.add("hidden");
    stopRuntimePolling();
    return;
  }
  const neon = String((health && health.provider) || "").toLowerCase() === "neonize";
  const label = $("runtime-label");
  if (label) label.textContent = "WhatsApp not linked";
  // neonize has no container to start: the reconnect button re-opens the
  // in-process sessions, and Settings → Accounts shows the QR code.
  const start = $("btn-runtime-start");
  if (start) start.hidden = neon;
  badge.title = shortRuntimeError(health.error) +
    (health.base_url ? " · " + health.base_url : "");
  badge.classList.remove("hidden");
}

async function refreshRuntimeBadge(quiet) {
  const health = await callBridge((a) => a.get_runtime_health());
  if (!health) return null;
  renderRuntimeBadge(health);
  if (!quiet && !health.online) {
    appendLog("WARN: " + shortRuntimeError(health.error) +
      " — press Start Engine, or Settings → Run setup check.");
  }
  return health;
}

function stopRuntimePolling() {
  if (runtimePollTimer) {
    clearInterval(runtimePollTimer);
    runtimePollTimer = null;
  }
  runtimePollLeft = 0;
}

function startRuntimePolling(tries) {
  runtimePollLeft = tries || RUNTIME_POLL_TRIES;
  if (runtimePollTimer) return;
  runtimePollTimer = setInterval(async () => {
    runtimePollLeft -= 1;
    const health = await refreshRuntimeBadge(true);
    if ((health && health.online) || runtimePollLeft <= 0) {
      stopRuntimePolling();
      if (health && health.online) {
        appendLog("● WhatsApp engine reachable — " + (health.base_url || ""));
        loadAccounts();
      }
    }
  }, RUNTIME_POLL_MS);
}

async function onStartEngine() {
  const btn = $("btn-runtime-start");
  if (btn) { btn.disabled = true; btn.textContent = "Starting …"; }
  const res = await callBridge((a) => a.start_engine());
  if (btn) { btn.disabled = false; btn.textContent = "Start Engine"; }
  if (res && res.ok) {
    appendLog("● " + (res.message || "WhatsApp engine starting — press Reconnect in a moment."));
    startRuntimePolling();
  } else {
    appendLog("WARN: " + ((res && res.error) || "could not start the engine."));
  }
}

async function onRuntimeReconnect() {
  appendLog("— Reconnecting to the WhatsApp engine … —");
  const health = await refreshRuntimeBadge(false);
  if (health && health.online) loadAccounts();
}

async function checkConnection(quiet) {
  const res = await callBridge((a) => a.check_connection());
  if (!res) return;
  if (res.ok) {
    hideBanner();
    renderRuntimeBadge({ online: true });
    if (!quiet) appendLog("● WhatsApp API reachable — " + (res.base_url || ""));
    return;
  }
  // Offline is a runtime state, not an error: the badge says so and offers
  // "Start Engine".  No red banner, no 10061 dump in the terminal.
  renderRuntimeBadge({
    online: false,
    error: res.error,
    base_url: res.base_url,
    provider: res.provider,
  });
  if (!quiet) {
    appendLog("WARN: WhatsApp engine offline — " + shortRuntimeError(res.error));
  }
}

/* ------------------------------------------------------ custom dropdown
   WebView2's native <select> popup does not open reliably inside the
   pywebview shell (the popup takes focus and is dismissed at once), so every
   select gets a styled trigger + menu of its own.  The native element stays
   in the DOM, visually hidden, and remains the source of truth: all existing
   ".value" reads and "change" listeners keep working untouched. */

function csClose(wrap) {
  if (!wrap) return;
  wrap.classList.remove("open");
  const menu = wrap.querySelector(".cs-menu");
  const trigger = wrap.querySelector(".cs-trigger");
  if (menu) menu.hidden = true;
  if (trigger) trigger.setAttribute("aria-expanded", "false");
}

function csCloseAll(except) {
  document.querySelectorAll(".cs.open").forEach((wrap) => {
    if (wrap !== except) csClose(wrap);
  });
}

/* The menu is position: fixed and placed from the trigger's viewport rect, so
   it can never be clipped by an overflow:hidden card or a stacking context. */
function csPlace(wrap) {
  const trigger = wrap.querySelector(".cs-trigger");
  const menu = wrap.querySelector(".cs-menu");
  if (!trigger || !menu) return;
  menu.hidden = false;
  menu.style.visibility = "hidden";
  const rect = trigger.getBoundingClientRect();
  const height = menu.offsetHeight;
  const below = window.innerHeight - rect.bottom;
  const openAbove = below < height + 12 && rect.top > height + 12;
  menu.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - rect.width - 8)) + "px";
  menu.style.minWidth = rect.width + "px";
  menu.style.top = (openAbove ? rect.top - height - 4 : rect.bottom + 4) + "px";
  menu.style.visibility = "";
}

function csOpen(wrap, focusLast) {
  csCloseAll(wrap);
  wrap.classList.add("open");
  csPlace(wrap);
  const trigger = wrap.querySelector(".cs-trigger");
  if (trigger) trigger.setAttribute("aria-expanded", "true");
  const menu = wrap.querySelector(".cs-menu");
  if (!menu) return;
  const items = Array.from(menu.querySelectorAll(".cs-item"));
  const active = menu.querySelector(".cs-item.active") || (focusLast ? items[items.length - 1] : items[0]);
  if (active) active.focus();
}

function csToggle(wrap) {
  if (wrap.classList.contains("open")) csClose(wrap);
  else csOpen(wrap, false);
}

function initCustomSelect(select) {
  if (select.dataset.csReady === "1") return;
  select.dataset.csReady = "1";

  const wrap = document.createElement("div");
  wrap.className = "cs";

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "cs-trigger";
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");

  const value = document.createElement("span");
  value.className = "cs-value";
  const chevron = document.createElement("i");
  chevron.className = "fa-solid fa-chevron-down cs-chev";
  chevron.setAttribute("aria-hidden", "true");
  trigger.append(value, chevron);

  const menu = document.createElement("div");
  menu.className = "cs-menu";
  menu.setAttribute("role", "listbox");
  menu.hidden = true;

  select.parentNode.insertBefore(wrap, select);
  wrap.append(select, trigger, menu);
  select.classList.add("cs-native");
  select.setAttribute("tabindex", "-1");
  select.setAttribute("aria-hidden", "true");

  function sync() {
    const multi = Boolean(select.multiple);
    const chosen = Array.from(select.options).filter((option) => option.selected);
    if (multi) {
      value.textContent = chosen.length === 0
        ? "Select a date to export"
        : chosen.length === 1 ? chosen[0].text : chosen.length + " dates";
    } else {
      const only = select.options[select.selectedIndex];
      value.textContent = only ? only.text : "";
    }
    wrap.classList.toggle("cs-multi", multi);
    menu.innerHTML = "";
    Array.from(select.options).forEach((option, index) => {
      const isOn = multi ? option.selected : index === select.selectedIndex;
      const item = document.createElement("button");
      item.type = "button";
      item.className = "cs-item" + (isOn ? " active" : "");
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", String(isOn));
      item.textContent = option.text;
      item.addEventListener("click", () => {
        if (multi) {
          if (!option.value) {
            // "Select a date to export" clears every tick.
            Array.from(select.options).forEach((other) => { other.selected = false; });
          } else {
            option.selected = !option.selected;
          }
          select.dispatchEvent(new Event("change", { bubbles: true }));
          sync();
          const again = menu.querySelectorAll(".cs-item")[index];
          if (again) again.focus();
          return;
        }
        if (select.selectedIndex !== index) {
          select.selectedIndex = index;
          select.dispatchEvent(new Event("change", { bubbles: true }));
        }
        sync();
        csClose(wrap);
        trigger.focus();
      });
      menu.appendChild(item);
    });
    trigger.disabled = select.disabled;
    wrap.classList.toggle("cs-disabled", select.disabled);
  }

  trigger.addEventListener("click", () => csToggle(wrap));
  trigger.addEventListener("keydown", (e) => {
    const key = e.key;
    if (key === "ArrowDown" || key === "ArrowUp" || key === "Enter" || key === " ") {
      e.preventDefault();
      csOpen(wrap, key === "ArrowUp");
    } else if (key === "Escape") {
      csClose(wrap);
    }
  });

  menu.addEventListener("keydown", (e) => {
    const key = e.key;
    const items = Array.from(menu.querySelectorAll(".cs-item"));
    const at = items.indexOf(document.activeElement);
    if (key === "ArrowDown" || key === "ArrowUp") {
      e.preventDefault();
      const next = key === "ArrowDown"
        ? Math.min(items.length - 1, at + 1)
        : Math.max(0, at - 1);
      if (items[next]) items[next].focus();
    } else if (key === "Enter" || key === " ") {
      e.preventDefault();
      if (items[at]) items[at].click();
    } else if (key === "Escape") {
      e.preventDefault();
      csClose(wrap);
      trigger.focus();
    } else if (key === "Tab") {
      csClose(wrap);
    }
  });

  select.addEventListener("change", sync);

  /* The date filter is rebuilt at runtime - keep the menu in step. */
  new MutationObserver(sync).observe(select, { childList: true, subtree: true });

  sync();
}

function initCustomSelects() {
  document.querySelectorAll("select").forEach(initCustomSelect);
  document.addEventListener("click", (e) => {
    document.querySelectorAll(".cs.open").forEach((wrap) => {
      if (!wrap.contains(e.target)) csClose(wrap);
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") csCloseAll(null);
  });
  window.addEventListener("resize", () => csCloseAll(null));
  window.addEventListener("scroll", (e) => {
    /* focusing a row can scroll the menu itself - that must not close it */
    if (e.target instanceof Element && e.target.closest(".cs-menu")) return;
    csCloseAll(null);
  }, true);
}

/* ------------------------------------------------ WhatsApp chats panel ---
   The Dashboard card lists the recent chats (local store, newest first) and
   opens one in the chat panel: read its messages, send a text.  Everything
   reads the local neonize store through the bridge; sending goes out on the
   seller's linked phone through the same neonize client the auto-reply uses. */
let waChatsLoaded = false;
let waChatsLoadSeq = 0;
let waChatOpen = null;          // {account, jid, title} of the open chat
let waChatMessageSeq = 0;
let waChatHasMore = false;      // older pages exist (scroll up loads them)
let waChatLoadingOlder = false;

function waChatTime(ts) {
  const value = Number(ts) || 0;
  if (!value) return "";
  // last_message_ts is seconds since the epoch in the store.
  const date = new Date(value * 1000);
  return date.toLocaleString([], {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

function waChatTextOf(message) {
  const item = message || {};
  const body = item.body;
  if (body && typeof body === "object") return String(body.text || "");
  return String(item.body || item.text || item.caption || "");
}

async function loadWaChats(search) {
  const list = $("wa-chats-list");
  if (!list) return;
  const seq = ++waChatsLoadSeq;
  const res = await callBridge((a) =>
    a.get_whatsapp_chats(search || "", 40)
  );
  if (seq !== waChatsLoadSeq) return;
  if (!res || !res.ok) {
    list.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "wa-chats-empty dim";
    empty.textContent = (res && res.error) || "The chats could not be read.";
    list.appendChild(empty);
    return;
  }
  list.innerHTML = "";
  const chats = res.chats || [];
  if (!chats.length) {
    const empty = document.createElement("div");
    empty.className = "wa-chats-empty dim";
    empty.textContent = search
      ? "No chat matches that search."
      : "No chats yet — they appear after the first sync.";
    list.appendChild(empty);
    return;
  }
  chats.forEach((chat) => {
    const row = document.createElement("div");
    row.className = "wa-chat-row";
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.title = chat.jid;

    // The avatar circle, like the phone list: a group is 👥, a person is 👤.
    const avatar = document.createElement("span");
    avatar.className = "wa-chat-avatar-sm";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = chat.group ? "👥" : "👤";
    row.appendChild(avatar);

    const body = document.createElement("div");
    body.className = "wa-chat-row-body";

    const top = document.createElement("div");
    top.className = "wa-chat-row-top";
    const name = document.createElement("span");
    name.className = "wa-chat-row-name";
    name.textContent = chat.title;
    top.appendChild(name);
    if (chat.group) {
      const tag = document.createElement("span");
      tag.className = "wa-chat-row-tag";
      tag.textContent = "group";
      top.appendChild(tag);
    }
    const time = document.createElement("span");
    time.className = "wa-chat-row-time";
    time.textContent = waChatTime(chat.last_ts);
    top.appendChild(time);
    body.appendChild(top);

    const sub = document.createElement("div");
    sub.className = "wa-chat-row-sub";
    sub.textContent = chat.label || chat.account;
    body.appendChild(sub);

    row.appendChild(body);
    const open = () => openWaChat(chat);
    row.addEventListener("click", open);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open();
      }
    });
    list.appendChild(row);
  });
}

async function openWaChat(chat) {
  waChatOpen = { account: chat.account, jid: chat.jid, title: chat.title };
  // The chat opens INSIDE the same card: the list view hides, the chat view
  // takes its place (like the phone app pushing a screen).
  const card = $("wa-dash-card");
  if (card) card.classList.add("is-chat");
  const view = $("wa-chat-view");
  if (view) view.classList.remove("hidden");
  for (const id of ("wa-list-head wa-list-search wa-chats-list wa-dash-foot")
       .split(" ")) {
    const el = $(id);
    if (el) el.classList.add("hidden");
  }
  const title = $("wa-chat-panel-title");
  if (title) title.textContent = chat.title;
  const avatar = $("wa-chat-avatar");
  if (avatar) avatar.textContent = chat.group ? "👥" : "👤";
  const status = $("wa-chat-head-sub");
  if (status) status.textContent = "Reading the messages…";
  const res = await loadWaChatMessages(0, false);
  // The bridge resolves the contact name (through the LID alias); show it.
  if (res && res.ok && res.title) {
    waChatOpen.title = res.title;
    if (title) title.textContent = res.title;
  }
}

async function loadWaChatMessages(before, append) {
  if (!waChatOpen) return;
  const box = $("wa-chat-messages");
  const seq = ++waChatMessageSeq;
  const res = await callBridge((a) =>
    a.get_whatsapp_chat_messages(waChatOpen.account, waChatOpen.jid, 40,
                                 before || 0, true)
  );
  if (seq !== waChatMessageSeq || !waChatOpen) return;
  if (!box) return;
  waChatHasMore = Boolean(res && res.ok && res.has_more);
  const status = $("wa-chat-head-sub");
  if (!res || !res.ok) {
    if (append) return;   // a failed page-up must not wipe the loaded chat
    box.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "wa-chats-empty dim";
    empty.textContent = (res && res.error) || "The messages could not be read.";
    box.appendChild(empty);
    if (status) status.textContent = "";
    return;
  }
  const messages = res.messages || [];
  if (status) {
    status.textContent =
      messages.length + " message" + (messages.length === 1 ? "" : "s");
  }
  if (append) {
    // Page-up: keep the scroll position stable (the older messages land
    // above, so shift the viewport down by what was added).
    const beforeHeight = box.scrollHeight;
    renderWaChatMessages(box, messages, false);
    box.scrollTop = box.scrollHeight - beforeHeight;
    return;
  }
  renderWaChatMessages(box, messages, true);
  const chip = $("wa-chat-datechip");
  if (chip) {
    const newest = messages.length ? Number(messages[0].timestamp) || 0 : 0;
    if (newest) {
      const date = new Date(newest * 1000);
      const today = new Date();
      const sameDay = date.toDateString() === today.toDateString();
      chip.textContent = sameDay ? "Today" : date.toLocaleDateString([], {
        month: "short", day: "numeric", year: "numeric",
      });
      chip.classList.remove("hidden");
    } else {
      chip.classList.add("hidden");
    }
  }
  // A freshly opened / refreshed chat starts at the bottom, like the phone.
  box.scrollTop = box.scrollHeight;
  updateWaScrollDownButton();
  return res;
}

/* The floating "scroll to bottom" arrow: visible only while the seller is
   scrolled up, like the round arrow in the WhatsApp app. */
function updateWaScrollDownButton() {
  const btn = $("btn-wa-scroll-down");
  const box = $("wa-chat-messages");
  if (!btn || !box) return;
  const away = box.scrollHeight - box.scrollTop - box.clientHeight;
  btn.classList.toggle("hidden", away < 80);
}

/* Paint one page of messages into the box.  The store answers newest first;
   a chat window shows oldest at the top, so the page is reversed. */
function renderWaChatMessages(box, messages, clear) {
  if (clear) box.innerHTML = "";
  if (!messages.length) {
    if (clear) {
      const empty = document.createElement("div");
      empty.className = "wa-chats-empty dim";
      empty.textContent = "No messages stored for this chat yet.";
      box.appendChild(empty);
    }
    return;
  }
  messages.slice().reverse().forEach((message) => {
    const row = document.createElement("div");
    const mine = Boolean(message && message.fromMe);
    row.className = "wa-chat-msg" + (mine ? " is-mine" : "");
    const bubble = document.createElement("div");
    bubble.className = "wa-chat-bubble";
    const text = waChatTextOf(message);
    if (message && message.media_data) {
      // A real photo from the store, like the phone shows it.
      const img = document.createElement("img");
      img.className = "wa-chat-photo";
      img.src = message.media_data;
      img.alt = "photo";
      img.loading = "lazy";
      bubble.appendChild(img);
    } else if (message && message.hasMedia) {
      const label = document.createElement("div");
      label.className = "wa-chat-media-label";
      label.textContent = message.media_error
        ? "📷 photo not available"
        : "📷 " + (message.type || "media");
      bubble.appendChild(label);
    } else {
      bubble.textContent = text || "(empty message)";
    }
    if (text) {
      const cap = document.createElement("div");
      cap.className = "wa-chat-caption";
      cap.textContent = text;
      bubble.appendChild(cap);
    }
    row.appendChild(bubble);
    const meta = document.createElement("span");
    meta.className = "wa-chat-msg-meta";
    const stamp = waChatTime(message && message.timestamp);
    // The real app shows "time ✓✓" on your own messages; the tick is the
    // delivered marker, so mine gets the double check.
    meta.textContent = mine && stamp ? stamp + " ✓✓" : stamp;
    row.appendChild(meta);
    // The timestamp is the page-up boundary: scrolling to the top asks for
    // everything older than the oldest row on screen.
    row.dataset.ts = String(Number(message && message.timestamp) || 0);
    box.appendChild(row);
  });
  if (!clear) box.scrollTop = box.scrollHeight;
}

async function loadWaOlderMessages() {
  if (!waChatOpen || !waChatHasMore || waChatLoadingOlder) return;
  const box = $("wa-chat-messages");
  if (!box) return;
  // The oldest timestamp currently on screen is the page boundary.
  let oldest = 0;
  const rows = box.querySelectorAll(".wa-chat-msg");
  for (let i = rows.length - 1; i >= 0; i--) {
    const ts = Number(rows[i].dataset.ts || 0);
    if (ts) { oldest = ts; break; }
  }
  if (!oldest) return;
  waChatLoadingOlder = true;
  try {
    await loadWaChatMessages(oldest, true);
  } finally {
    waChatLoadingOlder = false;
  }
}

async function sendWaChatMessage() {
  if (!waChatOpen) return;
  const input = $("wa-chat-text");
  const text = input ? input.value.trim() : "";
  if (!text) return;
  const btn = $("btn-wa-chat-send");
  if (btn) btn.disabled = true;
  const res = await callBridge((a) =>
    a.send_whatsapp_message(waChatOpen.account, waChatOpen.jid, text)
  );
  if (btn) btn.disabled = false;
  if (!res || !res.ok) {
    appendLog("ERROR: message not sent — " + ((res && res.error) || "unknown error"));
    return;
  }
  if (input) input.value = "";
  appendLog("✓ Message sent to " + (waChatOpen.title || waChatOpen.jid));
  await loadWaChatMessages(0, false);
}

function closeWaChatPanel() {
  // Back to the list view inside the same card.
  const card = $("wa-dash-card");
  if (card) card.classList.remove("is-chat");
  const view = $("wa-chat-view");
  if (view) view.classList.add("hidden");
  for (const id of ("wa-list-head wa-list-search wa-chats-list wa-dash-foot")
       .split(" ")) {
    const el = $(id);
    if (el) el.classList.remove("hidden");
  }
  const input = $("wa-chat-text");
  if (input) input.value = "";
  waChatOpen = null;
  waChatMessageSeq++;
  waChatHasMore = false;
  waChatLoadingOlder = false;
  // The list may have moved on while the chat was open.
  loadWaChats($("wa-chats-search") ? $("wa-chats-search").value.trim() : "");
}

function wireWaChatsPanel() {
  const search = $("wa-chats-search");
  if (search) {
    let timer = null;
    search.addEventListener("input", () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => loadWaChats(search.value.trim()), 250);
    });
  }
  const refresh = $("btn-wa-chats-refresh");
  if (refresh) refresh.addEventListener("click", () => loadWaChats(""));
  const chatRefresh = $("btn-wa-chat-refresh");
  if (chatRefresh) chatRefresh.addEventListener("click", () =>
    loadWaChatMessages(0, false)
  );
  // Phone behaviour: reaching the top of the open chat loads the next older
  // page, exactly like scrolling up in the WhatsApp app.
  const box = $("wa-chat-messages");
  if (box) {
    box.addEventListener("scroll", () => {
      if (box.scrollTop <= 8) loadWaOlderMessages();
      updateWaScrollDownButton();
    });
  }
  const scrollDown = $("btn-wa-scroll-down");
  if (scrollDown) {
    scrollDown.addEventListener("click", () => {
      const area = $("wa-chat-messages");
      if (area) {
        area.scrollTo({ top: area.scrollHeight, behavior: "smooth" });
      }
      updateWaScrollDownButton();
    });
  }
  const back = $("btn-wa-chat-back");
  if (back) back.addEventListener("click", closeWaChatPanel);
  // Escape closes the open chat back to the list (the in-card back button is
  // the primary control; there is no separate window any more).
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const view = $("wa-chat-view");
    if (view && !view.classList.contains("hidden")) closeWaChatPanel();
  });
  const send = $("btn-wa-chat-send");
  if (send) send.addEventListener("click", sendWaChatMessage);
  const input = $("wa-chat-text");
  if (input) {
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        sendWaChatMessage();
      }
    });
  }
}

/* --------------------------------------------------------------- wiring */
document.addEventListener("DOMContentLoaded", () => {
  wireWaChatsPanel();
  $("btn-run").addEventListener("click", onStart);
  $("btn-pause").addEventListener("click", onPause);
  $("btn-stop").addEventListener("click", onStop);
  $("btn-clear-log").addEventListener("click", onClearLog);
  $("btn-select-image").addEventListener("click", onSelectImage);
  $("btn-clear-image").addEventListener("click", resetTestImageView);
  $("btn-open-csv").addEventListener("click", () =>
    callBridge((a) => a.open_exports_folder())
  );
  $("btn-export").addEventListener("click", onExportSelected);
  const exportFormatSelect = $("export-format");
  if (exportFormatSelect) {
    exportFormatSelect.addEventListener("change", syncExportControl);
    syncExportControl();
  }
  // Merge old list
  wireMergeFile();
  if ($("btn-merge-check")) $("btn-merge-check").addEventListener("click", onMergeCheck);
  if ($("btn-merge-export")) $("btn-merge-export").addEventListener("click", onMergeExport);
  const mergeMode = $("merge-date-mode");
  if (mergeMode) {
    mergeMode.addEventListener("change", () => populateMergeDates(allOrderRows));
  }
  // From Orders, the Labels button jumps to the dedicated view.
  $("btn-labels").addEventListener("click", () => switchView("labels"));
  $("btn-labels-refresh").addEventListener("click", loadLabelsView);
  $("btn-labels-open-folder").addEventListener("click", () =>
    callBridge((a) => a.open_labels_folder())
  );
  $("btn-labels-save").addEventListener("click", onSaveLabelSettings);
  $("btn-labels-collect-all").addEventListener("click", onCollectAll);
  $("btn-labels-generate").addEventListener("click", onGenerateLabels);
  $("labels-select-all").addEventListener("change", onLabelSelectAll);
  $("labels-search").addEventListener("input", renderLabelTable);
  $("btn-open-failed").addEventListener("click", () =>
    callBridge((a) => a.open_failed_folder())
  );
  $("btn-delete-order").addEventListener("click", onDeleteClick);
  $("btn-delete-date").addEventListener("click", onDeleteByDateClick);
  $("btn-delete-cancel").addEventListener("click", closeDeleteConfirm);
  $("btn-delete-confirm").addEventListener("click", onDeleteConfirm);
  $("orders-select-all").addEventListener("change", onOrdersSelectAll);
  $("orders-tbody").addEventListener("click", onOrdersRowClick);
  $("delete-overlay").addEventListener("click", (e) => {
    if (e.target === $("delete-overlay")) closeDeleteConfirm();
  });
  $("orders-search").addEventListener("input", filterOrders);
  $("orders-date").addEventListener("change", filterOrders);
  const dateModeEl = $("orders-date-mode");
  if (dateModeEl) {
    dateModeEl.addEventListener("change", () => {
      populateDateFilter(allOrderRows);
      filterOrders();
    });
  }
  $("btn-review-filter").addEventListener("click", toggleReviewFilter);
  $("btn-add-account").addEventListener("click", onAddAccount);
  ["account-new-name", "account-new-label"].forEach((id) => {
    const input = $(id);
    if (input) {
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          onAddAccount();
        }
      });
    }
  });
  $("btn-save-accounts").addEventListener("click", () => saveAccounts(false));
  if ($("btn-save-processing")) {
    $("btn-save-processing").addEventListener("click", () => onSaveSettings("processing-msg"));
  }
  // Auto reply
  if ($("btn-save-autoreply")) {
    $("btn-save-autoreply").addEventListener("click", () => onSaveAutoReply(false));
  }
  if ($("btn-ar-start")) {
    $("btn-ar-start").addEventListener("click", onAutoReplyStart);
  }
  if ($("btn-ar-stop")) {
    $("btn-ar-stop").addEventListener("click", onAutoReplyStop);
  }
  if ($("btn-ar-refresh")) {
    $("btn-ar-refresh").addEventListener("click", onAutoReplyRefresh);
  }
  const arToggle = $("ar-enabled");
  if (arToggle) {
    arToggle.addEventListener("change", () => {
      if (arToggle.checked) onAutoReplyStart();
      else onAutoReplyStop();
    });
  }
  const arIntentToggle = $("ar-intent-enabled");
  if (arIntentToggle) {
    arIntentToggle.addEventListener("change", () => {
      const text = $("ar-intent-text");
      if (text) text.textContent = arIntentToggle.checked ? "On" : "Off";
    });
  }
  if ($("btn-wa-check")) $("btn-wa-check").addEventListener("click", onWhatsAppCheck);

  // WhatsApp manager: the header pill opens it, Change jumps to the full
  // Settings pane.  A click outside, Escape, or a resize closes it.
  const stripBtn = $("btn-accounts-strip");
  if (stripBtn) stripBtn.addEventListener("click", toggleWaPanel);
  const waPanelClose = $("btn-wa-panel-close");
  if (waPanelClose) waPanelClose.addEventListener("click", closeWaPanel);
  const waPanelRefresh = $("btn-wa-panel-refresh");
  if (waPanelRefresh) waPanelRefresh.addEventListener("click", onWaPanelRefresh);
  const waDashSettings = $("btn-wa-dash-settings");
  if (waDashSettings) {
    waDashSettings.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("accounts");
    });
  }
  // The Dashboard WhatsApp card keeps only the state chip + target line: its
  // refresh / new-session / auto-reply listeners were removed with the card
  // rows; Settings → WhatsApp carries them now.
  const waPanelSettings = $("btn-wa-panel-settings");
  if (waPanelSettings) {
    waPanelSettings.addEventListener("click", () => {
      closeWaPanel();
      switchView("settings");
      switchAccountTab("accounts");
    });
  }
  document.addEventListener("click", (event) => {
    if (!waPanelOpen) return;
    const panel = $("wa-panel");
    const strip = $("accounts-strip");
    if (panel && panel.contains(event.target)) return;
    if (strip && strip.contains(event.target)) return;
    closeWaPanel();
  });
  document.addEventListener("keydown", (event) => {
    if (waPanelOpen && event.key === "Escape") closeWaPanel();
  });
  window.addEventListener("resize", () => {
    if (waPanelOpen) waPanelPosition();
  });
  window.addEventListener("scroll", () => {
    if (waPanelOpen) waPanelPosition();
  }, true);

  // The header Change button was removed with the Collecting-from pill; the
  // WhatsApp Control card is now the way to reach the account manager, so an
  // absent legacy hook must never throw during startup.
  const stripSettings = $("btn-accounts-strip-settings");
  if (stripSettings) {
    stripSettings.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("accounts");
    });
  }
  $("btn-qr-close").addEventListener("click", closeAccountQr);
  $("qr-overlay").addEventListener("click", (e) => {
    if (e.target === $("qr-overlay")) closeAccountQr();
  });
  // The in-app confirm dialog: buttons, backdrop click and Escape.
  $("btn-ask-ok").addEventListener("click", () => closeAskConfirm(true));
  $("btn-ask-cancel").addEventListener("click", () => closeAskConfirm(false));
  const askOverlay = $("ask-overlay");
  askOverlay.addEventListener("click", (event) => {
    if (event.target === askOverlay) closeAskConfirm(false);
  });
  askOverlay.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeAskConfirm(false);
  });
  $("btn-qr-regenerate").addEventListener("click", async () => {
    const name = qrAccountName;
    if (!name) return;
    const btn = $("btn-qr-regenerate");
    btn.disabled = true;
    btn.innerHTML = '<i class="fa-solid fa-rotate"></i>&nbsp; Generating…';
    try {
      const a = api();
      if (a && typeof a.regenerate_qr === "function") {
        await a.regenerate_qr(name);
      }
      $("qr-image").classList.remove("is-expired");
      $("qr-error").textContent =
        "Waiting for a fresh QR code — this can take up to 30 seconds…";
      await refreshAccountQr(name);
    } catch (err) {
      const detail = err && err.message ? err.message : String(err);
      $("qr-error").textContent = "No QR code: " + detail;
    } finally {
      btn.disabled = false;
      btn.innerHTML = '<i class="fa-solid fa-rotate"></i>&nbsp; Generate New QR';
    }
  });
  $("app-banner-close").addEventListener("click", hideBanner);
  $("app-banner-retry").addEventListener("click", () => {
    hideBanner();
    checkConnection();
    loadAccounts();
  });
  // Docker / WAHA offline badge: start the engine, or re-ping after doing it
  // by hand (Docker Desktop takes a minute before WAHA answers).
  $("btn-runtime-start").addEventListener("click", onStartEngine);
  $("btn-runtime-reconnect").addEventListener("click", onRuntimeReconnect);

  // Online updates (public GitHub Releases channel).
  $("btn-check-updates").addEventListener("click", () => checkReleaseUpdates(true));
  $("btn-apply-update").addEventListener("click", () => {
    if (pendingRelease) showUpdateModal(pendingRelease, true);
  });
  const settingsDownload = $("btn-download-update");
  if (settingsDownload) {
    settingsDownload.addEventListener("click", startReleaseDownload);
  }
  const settingsCancel = $("btn-cancel-update");
  if (settingsCancel) settingsCancel.addEventListener("click", cancelReleaseDownload);
  $("btn-open-github").addEventListener("click", openReleasePage);
  $("update-modal-close").addEventListener("click", closeUpdateModal);
  const downloadBtn = $("update-modal-download");
  if (downloadBtn) downloadBtn.addEventListener("click", startReleaseDownload);
  $("update-modal-later").addEventListener("click", () => {
    const phase = String((updateInfo && updateInfo.phase) || "");
    if (phase === "downloading" || phase === "verifying") cancelReleaseDownload();
    else closeUpdateModal();
  });
  $("update-modal-now").addEventListener("click", startReleaseUpdate);

  document.querySelectorAll(".nav-link").forEach((el) =>
    el.addEventListener("click", (e) => {
      e.preventDefault();
      switchView(el.dataset.view);
    })
  );

  // The rail mark: pupils follow the cursor once the shell is up. Decoration
  // only - a missing matchMedia or a busted SVG must never break the wiring
  // that follows it.
  try { initBrandEyes(); } catch (err) { /* eyes stay put */ }

  // Workspace nav column: the tree, the quick filters and the "+" buttons.
  wpInitTrees();
  wpInitCollectingDropdown();
  // Sidebar chrome: the full <-> icon-rail toggle and the section folders.
  wpInitSidebarRail();
  wpInitGroupFolders();
  // Native <select> popups are unreliable in the WebView2 shell - every one
  // is turned into the app's own trigger + menu (the native element stays as
  // the value source, so the listeners below keep working).
  initCustomSelects();

  // Terminal chrome (live clock + prompt state) and the Live Visualizer's
  // Visual/Raw toggle.  Both are UI-only, so a missing node must never stop
  // the rest of the wiring.
  try { initTerminalChrome(); } catch (err) { /* decoration only */ }
  try { initVisualizer(); } catch (err) { /* default visual view still works */ }

  $("wp-quick-review").addEventListener("click", () => {
    switchView("orders");
    if (!reviewOnly) toggleReviewFilter();
  });
  $("wp-new-run").addEventListener("click", () => {
    switchView("dashboard");
    const field = $("start-id");
    if (field) { field.focus(); field.select(); }
  });
  // "All orders" and friends: any element tagged data-goto opens that view.
  document.querySelectorAll("[data-goto]").forEach((el) =>
    el.addEventListener("click", () => switchView(el.dataset.goto))
  );

  $("dry-run").addEventListener("change", (e) => {
    $("dry-run-text").textContent = e.target.checked ? "On" : "Off";
  });

  $("reprocess").addEventListener("change", (e) => {
    $("reprocess-text").textContent = e.target.checked ? "On" : "Off";
  });

  const skipLensToggle = $("set-skip-lens-empty");
  if (skipLensToggle) {
    skipLensToggle.addEventListener("change", (e) => {
      const text = $("set-skip-lens-empty-text");
      if (text) text.textContent = e.target.checked ? "On" : "Off";
    });
  }

  // Press Enter in the ID fields = RUN — only once the bridge is up and the
  // RUN button is live; before the reveal the engine cannot answer, so a
  // start would lock the UI in "running" with no worker to release it.
  ["start-id", "end-id"].forEach((id) =>
    $(id).addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      const run = $("btn-run");
      if (!api() || !run || run.disabled) return;
      onStart();
    })
  );

  /* Review keyboard: J/K move rows, Enter saves, Esc cancels. Nothing else. */
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;

    if (e.key === "Enter") {
      if (editing) { e.preventDefault(); saveRowEdit(); }
      return;
    }
    if (e.key === "Escape") {
      if (editing) { e.preventDefault(); cancelRowEdit(); }
      else if (!$("delete-overlay").classList.contains("hidden")) {
        e.preventDefault(); closeDeleteConfirm();
      } else if (!$("qr-overlay").classList.contains("hidden")) {
        e.preventDefault(); closeAccountQr();
      } else clearRowSelection();
      return;
    }

    // Text fields keep every keystroke (search box, or the editor input —
    // where Enter/Esc were handled above).
    const tag = ((e.target && e.target.tagName) || "").toLowerCase();
    if (tag === "input" || tag === "textarea") return;
    if (editing) return;

    if (e.key === "j" || e.key === "J") { e.preventDefault(); moveRowSelection(1); }
    else if (e.key === "k" || e.key === "K") { e.preventDefault(); moveRowSelection(-1); }
  });
});

/* ------------------------------------------------- first-run setup ---- */
/* Shown once, on the very first start after a portable ZIP is unzipped:
   WebView2, the built-in WhatsApp transport and internet are probed in Python.
   It never blocks the app, and it is a *one-time* window: whatever ends it —
   everything turning green, "Skip for now" or the X — records the flag, so the
   next launch goes straight to the dashboard.  A disconnected WhatsApp account
   on a later start is the header badge's job, not the wizard's.
   Settings → "Run setup check" opens the checklist again on demand. */
const SETUP_POLL_MS = 5000;
/* The frontend half of the once-only flag.  localStorage answers instantly,
   so a normal start never even probes the environment for the wizard. */
const SETUP_FLAG_KEY = "ordercart.firstTimeSetupCompleted";
let setupPollTimer = null;
/* True when the seller opened the wizard from Settings: the checklist then
   stays on screen even when everything is green (they asked to see it). */
let setupOpenedManually = false;

function setupDoneLocally() {
  try { return localStorage.getItem(SETUP_FLAG_KEY) === "true"; } catch (e) { return false; }
}

function rememberSetupDone() {
  try { localStorage.setItem(SETUP_FLAG_KEY, "true"); } catch (e) { /* private mode */ }
}

function renderSetupStatus(status) {
  const list = $("setup-checks");
  if (!list) return;
  list.textContent = "";

  (status.checks || []).forEach((check) => {
    const li = document.createElement("li");
    li.className = check.status;   /* ok | missing | warn */

    const mark = document.createElement("span");
    mark.className = "setup-mark";
    mark.textContent = check.status === "ok" ? "✓" : (check.status === "warn" ? "!" : "×");

    const body = document.createElement("span");
    const name = document.createElement("span");
    name.className = "setup-name";
    name.textContent = check.label;
    const detail = document.createElement("span");
    detail.className = "setup-detail";
    detail.textContent = " — " + (check.detail || "");
    body.appendChild(name);
    body.appendChild(detail);

    li.appendChild(mark);
    li.appendChild(body);
    list.appendChild(li);
  });

  const provider = String((status && status.provider) || "neonize").toLowerCase();
  const install = $("btn-setup-install");
  if (install) install.hidden = provider === "neonize";

  const hint = $("setup-hint");
  if (hint) {
    if (status.complete) {
      hint.textContent = "Everything is ready.";
    } else if (provider === "neonize") {
      hint.textContent =
        "WhatsApp runs inside OrderCart, so there is nothing to install here. " +
        "Check the app folder is complete and this PC is online, then press Check again.";
    } else {
      hint.textContent =
        "Docker and the WhatsApp engine are installed by the button below. " +
        "This check runs only on the first start — skipping it is fine, " +
        "the dashboard shows the connection state in the header.";
    }
  }
}

function hideSetup() {
  const overlay = $("setup-overlay");
  if (overlay) overlay.classList.add("hidden");
  if (setupPollTimer) {
    clearInterval(setupPollTimer);
    setupPollTimer = null;
  }
}

function finishSetup() {
  rememberSetupDone();
  hideSetup();
  callBridge((a) => a.mark_setup_done())
    .then(() => appendLog("● First-time setup complete."));
}

/* Every way out of the wizard records the flag — locally *and* in
   config.yaml — because the check is a first-start thing: a transient offline
   state must not make it come back on every launch.  (It used to be recorded
   only when all checks were green, so one missing piece made the popup appear
   forever.) */
function dismissSetup(reason) {
  rememberSetupDone();
  hideSetup();
  callBridge((a) => a.mark_setup_done())
    .then(() => appendLog(
      "● First-time setup " + reason + " — it will not open again " +
      "(Settings → Run setup check reopens it)."
    ));
}

function startSetupPolling() {
  if (setupPollTimer) return;
  setupPollTimer = setInterval(refreshSetupStatus, SETUP_POLL_MS);
}

async function refreshSetupStatus() {
  const status = await callBridge((a) => a.get_setup_status());
  if (!status) return null;
  renderSetupStatus(status);
  const overlay = $("setup-overlay");
  if (status.complete && overlay && !overlay.classList.contains("hidden") &&
    !setupOpenedManually) {
    finishSetup();
  }
  return status;
}

async function maybeShowFirstRunSetup() {
  // The wizard is a first-start thing.  The local flag answers without a
  // single probe, so a normal launch opens the dashboard straight away.
  if (setupDoneLocally()) return;

  const status = await callBridge((a) => a.get_setup_status());
  if (!status) return;

  // Backend flag / marker already says "handled" (fresh install of the app
  // with an old state folder, or a new WebView2 profile): mirror it and stop.
  if (status.first_time_setup_completed || !status.first_run) {
    rememberSetupDone();
    return;
  }
  // Everything is installed already: nothing to onboard, remember it.
  if (status.complete) {
    rememberSetupDone();
    return;
  }

  setupOpenedManually = false;
  renderSetupStatus(status);
  const overlay = $("setup-overlay");
  if (overlay) overlay.classList.remove("hidden");
  appendLog("● First start: checking the tools OrderCart needs …");
  startSetupPolling();
}

/* Settings → "Run setup check": show the checklist again on demand.  The flag
   is not touched here, so a later start stays quiet. */
async function openSetupManually() {
  const status = await callBridge((a) => a.get_setup_status());
  if (!status) return;
  setupOpenedManually = true;
  renderSetupStatus(status);
  const overlay = $("setup-overlay");
  if (overlay) overlay.classList.remove("hidden");
  startSetupPolling();
}

function wireSetupButtons() {
  const install = $("btn-setup-install");
  if (install) {
    install.addEventListener("click", async () => {
      install.disabled = true;
      install.textContent = "Starting …";
      const res = await callBridge((a) => a.run_setup_install());
      install.disabled = false;
      install.textContent = "Install everything";
      if (res && res.ok) {
        startSetupPolling();
        const hint = $("setup-hint");
        if (hint) {
          hint.textContent =
            "A setup window is open. Finish the steps there (Docker may ask " +
            "for a restart), then press Check again.";
        }
      }
    });
  }

  const recheck = $("btn-setup-recheck");
  if (recheck) {
    recheck.addEventListener("click", async () => {
      const status = await refreshSetupStatus();
      if (status && !status.complete) {
        appendLog("Setup: still missing — see the checklist.");
      }
    });
  }

  const skip = $("btn-setup-skip");
  if (skip) skip.addEventListener("click", () => dismissSetup("skipped"));

  const close = $("btn-setup-close");
  if (close) close.addEventListener("click", () => dismissSetup("closed"));

  const rerun = $("btn-setup-rerun");
  if (rerun) rerun.addEventListener("click", () => openSetupManually());
}

wireSetupButtons();

/* ----------------------------------------------------- licence gate
   There is no username and no password: this copy runs on a key the seller
   generated with KeyMaker, typed in exactly ONCE.  On boot we ask Python for
   the licence state.  `trusted` reveals the app; anything else keeps this
   overlay up with the reason, so the customer always knows what to do next.

   The trust itself is not decided here.  Python checks an Ed25519 signature
   over the stored licence (offline-provable), the expiry date, the device
   binding, and - when the internet is available - the seller's signed ledger
   for a revocation.  This file only paints the answer. */
const LICENCE_KEY_PREFIX = "MSH-";
/* The one place the key shape is written down: the input placeholder and the
   validation message are both built from this, so they can never disagree. */
const LICENCE_KEY_PLACEHOLDER = "MSH-7K2M-9PQR-4TVW-8HJN";
/* The last licence state Python sent us, so the Settings card can re-render
   without another round trip. */
let licenceState = null;
/* True while a bridge call for the licence is in flight (double-click guard). */
let licenceBusy = false;

function showLicenceOverlay() {
  const overlay = $("auth-overlay");
  if (overlay) overlay.classList.remove("hidden");
}

function hideLicenceOverlay() {
  const overlay = $("auth-overlay");
  if (overlay) overlay.classList.add("hidden");
}

function setLicenceError(message) {
  const el = $("lic-error");
  if (el) el.textContent = message || "";
}

/* "Priya Sharma · yearly · expires 2027-03-01" — or a plain lifetime line. */
function licenceExpiryText(state) {
  if (!state) return "—";
  if (state.lifetime) return "never (lifetime)";
  const date = String(state.expires_at || "").trim();
  const left = state.days_left;
  if (!date) return "—";
  if (typeof left === "number" && left >= 0) {
    return date + " · " + left + (left === 1 ? " day left" : " days left");
  }
  return date;
}

/* The PC id this build reports to the seller.  Empty until Python has answered
   once, which is why the copy buttons stay disabled until then. */
function licenceDeviceId() {
  const s = licenceState || {};
  return String(s.device_id || "").trim();
}

/* One click puts the whole PC id on the clipboard.  The chip used to clip a
   long id mid-token ("d_20b4550" / "7300bcc45"), so a customer hand-copying it
   sent the seller a broken value - and a broken id cannot be licensed. */
function copyLicenceDevice() {
  const device = licenceDeviceId();
  if (!device) {
    appendLog("ERROR: the PC id is not known yet - wait for the engine to connect.");
    return;
  }
  copyText(device, "PC id");
}

/* The PC ID pill: copy on click, then show a green "copied" state for 2 s.
   The animation is CSS (`.is-copied`); this only copies and toggles the class,
   so a click is instant and the green state can never get stuck on. */
let pcidCopiedTimer = null;

function onPcidCopy() {
  const pill = $("lic-pcid");
  const device = licenceDeviceId();
  if (!pill || !device) return;

  copyText(device, "PC ID");

  // Swap the label first so the confirmation reads as one gesture.
  const label = $("lic-pcid-btn-label");
  if (label) label.textContent = "✓ Copied to clipboard!";

  pill.classList.remove("is-copied");
  // Reflow so a rapid second click restarts the checkmark draw.
  void pill.offsetWidth;
  pill.classList.add("is-copied");
  pill.setAttribute("data-copied", "1");

  if (pcidCopiedTimer) clearTimeout(pcidCopiedTimer);
  pcidCopiedTimer = setTimeout(() => {
    pill.classList.remove("is-copied");
    pill.setAttribute("data-copied", "0");
    if (label) label.textContent = "Copy";
    pcidCopiedTimer = null;
  }, 2000);
}

/* Keep the input's placeholder and the validation message in step with the
   single LICENCE_KEY_PLACEHOLDER constant, so the "MSH-" prefix is never shown
   in one place and checked as another. */
function applyLicenceKeyPlaceholder() {
  const input = $("lic-key");
  if (!input) return;
  input.placeholder = LICENCE_KEY_PLACEHOLDER;
  const full = LICENCE_KEY_PLACEHOLDER.length;
  if (!input.maxLength || input.maxLength < full) input.maxLength = full + 4;
}

/* Fill both the activation overlay and the Settings card from one payload.
   Everything is written with textContent (never innerHTML), so a customer
   name cannot inject markup. */
function renderLicence(state) {
  licenceState = state || null;
  const s = licenceState || {};
  const activated = Boolean(s.activated);
  const trusted = Boolean(s.trusted);
  const code = String(s.code || "");
  const device = String(s.device_id || "");

  // --- the overlay ------------------------------------------------------
  const line = $("lic-line");
  if (line) {
    if (trusted) line.textContent = "This PC is licensed.";
    else if (!s.configured) line.textContent = "This build has no licence key installed — contact the seller.";
    // Python sends one sentence for a final refusal (revoked / deleted /
    // expired) so the screen says exactly what happened, in the customer's
    // words, instead of leaking a verdict code.
    else if (s.lock_reason) line.textContent = String(s.lock_reason);
    else if (!activated) line.textContent = "Enter the licence key you received to activate this PC.";
    else if (code === "revoked") line.textContent = "This licence was revoked by the seller.";
    else if (code === "expired") line.textContent = "This licence has expired.";
    else if (code === "wrong_device") line.textContent = "This licence belongs to a different PC.";
    else if (code === "offline") line.textContent = "Cannot reach the licence server. Check the internet, then press Check again.";
    else line.textContent = String(s.reason || "This PC is not licensed yet.");
  }

  const pcidPill = $("lic-pcid");
  if (pcidPill) pcidPill.disabled = !device;
  const deviceEls = [$("lic-device"), $("lic-device-foot"), $("lic-set-device")];
  deviceEls.forEach((el) => { if (el) el.textContent = device || "—"; });
  // No id yet means nothing to copy - keep the three copy controls honest.
  ["lic-device-foot", "btn-licence-copy-device"].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = !device;
  });

  const chipOnline = $("lic-chip-online");
  const onlineEl = $("lic-online");
  const online = String(s.online || "unknown");
  if (chipOnline) chipOnline.hidden = !activated;
  if (onlineEl) {
    onlineEl.textContent = online === "ok" ? "online check passed"
      : online === "revoked" ? "revoked online"
        : online === "expired" ? "expired online"
          : online === "unknown" ? "not checked online" : online;
  }

  // --- the stored licence facts ----------------------------------------
  const facts = $("lic-facts");
  if (facts) facts.classList.toggle("hidden", !activated);
  const name = String(s.name || "");
  const plan = String(s.plan || "");
  const hint = String(s.key_hint || "");
  if ($("lic-name")) $("lic-name").textContent = name || "—";
  if ($("lic-plan")) $("lic-plan").textContent = plan || "—";
  if ($("lic-expiry")) $("lic-expiry").textContent = licenceExpiryText(s);
  if ($("lic-hint")) $("lic-hint").textContent = hint || "—";

  // --- the Settings card ------------------------------------------------
  if ($("lic-set-name")) $("lic-set-name").textContent = activated ? (name || "—") : "not activated";
  if ($("lic-set-plan")) $("lic-set-plan").textContent = plan || "—";
  if ($("lic-set-expiry")) $("lic-set-expiry").textContent = licenceExpiryText(s);
  if ($("lic-set-hint")) $("lic-set-hint").textContent = hint || "—";
  if ($("lic-set-status")) {
    const verdict = trusted ? "active" : (code || "not activated");
    const warn = s.warn ? " — " + s.warn : "";
    $("lic-set-status").textContent = verdict + warn;
  }
  // The workspace row that opens the Account section carries the licence
  // state, so "is this PC licensed?" is answered without opening Settings.
  const wpChip = $("wp-licence-chip");
  if (wpChip) {
    wpChip.textContent = trusted ? "Licence" : "Activate";
    wpChip.classList.toggle("is-warn", !trusted);
    wpChip.title = trusted ? "Licence active on this PC" : "This PC needs a licence";
  }
  // A licence that needs attention opens the Account section on its licence
  // pane, so the key box is the first thing the customer sees.
  if (!trusted) switchAccountTab("licence");

  // The overlay *is* the gate, so its visibility is decided here in both
  // directions.  The markup ships it hidden (a fast start must not flash the
  // activation card) and only a trusted answer may leave it hidden.  Hiding it
  // on success alone used to leave the whole dashboard visible on an untrusted
  // boot - revoked, expired or unverifiable - so a customer could simply
  // ignore the licence and use the app.
  if (trusted) {
    hideLicenceOverlay();
    revealApp();
  } else {
    showLicenceOverlay();
  }
}

/* One bridge round trip, guarded against a double click and a dead bridge. */
function loadLicence(checkOnline) {
  if (licenceBusy) return;
  licenceBusy = true;
  const btn = $("lic-check");
  if (btn) btn.disabled = true;
  callBridge(async (a) => {
    try {
      const state = a.get_guard_state ? await a.get_guard_state(checkOnline !== false)
                                      : await a.get_licence_state(checkOnline !== false);
      renderLicence(state);
    } finally {
      licenceBusy = false;
      if (btn) btn.disabled = false;
    }
  });
}

function onLicenceActivate() {
  const input = $("lic-key");
  const key = (input && input.value ? input.value : "").trim().toUpperCase();
  if (!key) {
    setLicenceError("Enter the licence key first.");
    return;
  }
  if (key.indexOf(LICENCE_KEY_PREFIX) !== 0) {
    setLicenceError("A licence key starts with MSH- (for example " + LICENCE_KEY_PLACEHOLDER + ").");
    return;
  }
  setLicenceError("");
  const btn = $("lic-activate");
  if (btn) btn.disabled = true;
  callBridge(async (a) => {
    try {
      // The strict HWID system is the live gate when the build carries a key.
      const res = a.activate_guard ? await a.activate_guard(key)
                                   : await a.activate_licence(key, null);
      if (res && res.ok) {
        if (input) input.value = "";
        appendLog("● Licence activated on this PC.");
        renderLicence(res);
      } else {
        setLicenceError((res && res.reason) || "That key could not be activated.");
        if (res && res.code) appendLog("WARN: licence — " + res.code);
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}

function onLicenceRestore() {
  setLicenceError("");
  const btn = $("lic-restore");
  if (btn) btn.disabled = true;
  callBridge(async (a) => {
    try {
      // Explicit "Restore my licence": clears the local deactivation marker
      // and re-runs the signed-ledger restore (no key typed).
      const res = a.restore_guard ? await a.restore_guard() : null;
      if (res && res.ok && res.licensed) {
        appendLog("● Licence restored on this PC.");
        renderLicence(res);
      } else {
        setLicenceError((res && res.reason) || "No licence could be restored for this PC.");
        if (res && res.code) appendLog("WARN: licence — " + res.code);
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}

function onLicenceRecordApply() {
  const box = $("lic-record");
  const raw = (box && box.value ? box.value : "").trim();
  const input = $("lic-key");
  const key = (input && input.value ? input.value : "").trim().toUpperCase();
  if (!raw) { setLicenceError("Paste the licence file contents first."); return; }
  if (!key) { setLicenceError("Also enter the licence key the file belongs to."); return; }
  let record = null;
  try {
    record = JSON.parse(raw);
  } catch (e) {
    setLicenceError("That is not a licence file (it must be JSON).");
    return;
  }
  if (!record || !record.payload || !record.signature) {
    setLicenceError("That licence file is missing its payload or signature.");
    return;
  }
  setLicenceError("");
  callBridge(async (a) => {
    const res = await a.activate_licence(key, record);
    if (res && res.ok) {
      if (box) box.value = "";
      appendLog("● Licence file activated on this PC.");
      renderLicence(res);
    } else {
      setLicenceError((res && res.reason) || "That licence file was refused.");
    }
  });
}

/* The strict re-check: one live fetch of the seller's list.  `check_guard`
   is the msguard path (the one the run gate trusts); `check_licence` is only
   the fallback for a build without that key.  A revoked / deleted key is
   deleted from this PC by Python, so the overlay goes up here and stays up. */
function onLicenceCheck() {
  setLicenceError("");
  const msg = $("licence-msg");
  if (msg) msg.textContent = "checking…";
  if (licenceBusy) return;
  licenceBusy = true;
  callBridge(async (a) => {
    try {
      const state = a.check_guard ? await a.check_guard() : await a.check_licence();
      renderLicence(state);
      // Show the same verdict reason the runner logs, so a damaged record is
      // actionable instead of a bare "needs attention".  textContent only.
      if (msg) {
        if (state && state.trusted) msg.textContent = "licence is valid";
        else msg.textContent = (state && state.reason)
          ? String(state.reason) : "licence needs attention";
      }
    } finally {
      licenceBusy = false;
    }
  });
}

async function onLicenceDeactivate() {
  const confirmed = await askConfirm(
    "The app will ask for a key again, and this key can then be activated on " +
    "another computer.",
    { title: "Forget the licence on this PC?", confirmLabel: "Remove licence" }
  );
  if (!confirmed) return;
  const msg = $("licence-msg");
  callBridge(async (a) => {
    const res = a.deactivate_guard ? await a.deactivate_guard() : await a.deactivate_licence();
    if (res && res.ok) {
      appendLog("● Licence removed from this PC.");
      if (msg) msg.textContent = "";
      const state = a.get_guard_state ? await a.get_guard_state(false)
                                      : await a.get_licence_state(false);
      renderLicence(state);
      showLicenceOverlay();
      setLicenceError("");
    } else if (msg) {
      msg.textContent = (res && res.error) || "could not deactivate";
    }
  });
}

/* Settings is a left sub-nav: WhatsApp, Processing, App updates, Setup and
   Licence.  The ids of the original Accounts/Licence tabs are kept, and every
   pane stays a sibling (a hidden parent would blank its own tab content). */
/* --- auto reply settings (auto_reply/ package) ------------------------- */
/* Which WhatsApp accounts may auto-reply (the small mark button on each
   account row in Settings → WhatsApp). */
let autoReplyAccounts = new Set();
let autoReplyLive = new Set();
let autoReplyStatusKnown = false;
let autoReplyRunning = false;

function accountAutoReplyOn(name, linked) {
  if (!linked) return false;
  if (autoReplyStatusKnown) return autoReplyLive.has(name);
  return autoReplyAccounts.has(name);
}

function paintAutoReplyMarks() {
  document.querySelectorAll(".ar-mark").forEach((el) => {
    const linked = el.dataset.linked === "1";
    const on = accountAutoReplyOn(el.dataset.account || "", linked);
    el.classList.toggle("is-on", on);
    el.classList.toggle("is-offline", !linked);
    el.classList.toggle("is-idle", linked && !on);
    el.title = !linked
      ? "Link this WhatsApp first — auto reply cannot run without a login"
      : on
        ? "Auto reply is listening for this account — click to stop it"
        : "Linked, but auto reply is off for this account — click to start it";
    el.setAttribute("aria-label", el.title);
  });
}

async function loadAutoReplyAccountMarks() {
  const res = await callBridge((a) => a.get_auto_reply_settings());
  if (!res || !res.ok) return;
  autoReplyAccounts = new Set((res.settings && res.settings.accounts) || []);
  paintAutoReplyMarks();
}

async function toggleAccountAutoReply(account, el, linked) {
  const name = String(account.name || "").trim();
  if (!name) return;
  if (linked === false) {
    appendLog("WARN: link " + (account.label || account.name) +
      " in WhatsApp before enabling auto reply.");
    return;
  }
  const want = !accountAutoReplyOn(name, true);
  const res = await callBridge((a) => a.set_auto_reply_account(name, want));
  if (!res || !res.ok) {
    appendLog("ERROR: could not set auto reply for " + name + " — " +
      ((res && res.error) || "unknown error"));
    return;
  }
  autoReplyAccounts = new Set(res.accounts || []);
  el.classList.toggle("is-on", want);
  el.classList.toggle("is-idle", !want);
  el.title = want
    ? "Auto reply is listening for this account — click to stop it"
    : "Linked, but auto reply is off for this account — click to start it";
  el.setAttribute("aria-label", el.title);
  appendLog("— Auto reply " + (want ? "enabled" : "disabled") + " for " + name + " —");
  if (res.warning) {
    appendLog("WARN: " + name + " auto reply not listening — " + res.warning);
  }
  loadAutoReplyStatus();
}

function arValue(id) {
  const el = $(id);
  return el ? el.value : "";
}

function collectAutoReplySettings(enabledOverride) {
  const toggle = $("ar-enabled");
  const intentToggle = $("ar-intent-enabled");
  return {
    enabled: enabledOverride === undefined
      ? Boolean(toggle && toggle.checked) : Boolean(enabledOverride),
    ask_order_id: arValue("ar-ask"),
    order_confirmed: arValue("ar-confirm"),
    ack_sent: arValue("ar-ack-sent"),
    price_reply: arValue("ar-price"),
    delivery_reply: arValue("ar-delivery"),
    thanks_reply: arValue("ar-thanks"),
    intent_enabled: Boolean(intentToggle && intentToggle.checked),
    intent_model: arValue("ar-intent-model"),
    intent_threshold: arValue("ar-intent-threshold"),
    example_reject_image: arValue("ar-reject-image"),
    reject_caption: arValue("ar-reject-caption"),
    example_image: arValue("ar-example-image"),
    min_delay_seconds: arValue("ar-min-delay"),
    max_delay_seconds: arValue("ar-max-delay"),
    long_delay_chance: arValue("ar-long-chance"),
    long_delay_max_seconds: arValue("ar-long-max"),
    max_replies_per_chat: arValue("ar-max-replies"),
    cooldown_seconds: arValue("ar-cooldown"),
    ask_wait_seconds: arValue("ar-wait"),
    remind_order_id: arValue("ar-remind"),
    remind_after_seconds: arValue("ar-remind-after"),
  };
}

function paintAutoReplyEnabled(enabled, running) {
  const toggle = $("ar-enabled");
  if (toggle) toggle.checked = Boolean(enabled);
  const text = $("ar-enabled-text");
  if (text) text.textContent = enabled ? "On" : "Off";
  const badge = $("settings-ar-badge");
  if (badge) {
    badge.hidden = false;
    badge.textContent = enabled ? "ON" : "OFF";
  }
  const start = $("btn-ar-start");
  const stop = $("btn-ar-stop");
  if (start) start.disabled = Boolean(running);
  if (stop) stop.disabled = !running;
}

async function loadAutoReplyStatus() {
  const el = $("ar-status");
  if (!el) return null;
  const res = await callBridge((a) => a.get_auto_reply_status());
  if (!res || !res.ok) {
    el.textContent = "Status unavailable";
    paintAutoReplyEnabled(false, false);
    autoReplyRunning = false;
    const dashText = $("wa-dash-ar-text");
    if (dashText) dashText.textContent = "Auto reply: status unavailable";
    const dashBtn = $("btn-wa-dash-ar");
    if (dashBtn) { dashBtn.textContent = "Start"; dashBtn.classList.remove("is-on"); }
    const dashBar = $("wa-dash-ar");
    if (dashBar) dashBar.classList.remove("is-running");
    paintWaDashAutoReplyButton();
    return null;
  }
  paintAutoReplyEnabled(Boolean(res.running), Boolean(res.running));
  autoReplyStatusKnown = true;
  autoReplyLive = new Set(res.running ? (res.accounts || []) : []);
  paintAutoReplyMarks();
  const parts = [];
  parts.push(res.running
    ? "Listening on " + (res.accounts || []).join(", ")
    : "Not started");
  if (res.replies_sent) parts.push(res.replies_sent + " replies sent");
  if (res.pending) parts.push(res.pending + " queued");
  const errors = res.errors || {};
  const names = Object.keys(errors);
  if (names.length) {
    parts.push("Errors: " + names.map((n) => n + ": " + errors[n]).join("; "));
  }
  el.textContent = parts.join(" · ");
  // The Dashboard card shows the same live status on its auto-reply bar.
  autoReplyRunning = Boolean(res.running);
  const dashText = $("wa-dash-ar-text");
  if (dashText) dashText.textContent = "Auto reply: " + parts.join(" · ");
  const dashBtn = $("btn-wa-dash-ar");
  if (dashBtn) {
    dashBtn.textContent = res.running ? "Stop" : "Start";
    dashBtn.classList.toggle("is-on", Boolean(res.running));
  }
  const dashBar = $("wa-dash-ar");
  if (dashBar) dashBar.classList.toggle("is-running", Boolean(res.running));
  paintWaDashAutoReplyButton();
  return res;
}

async function loadAutoReplySettings() {
  const res = await callBridge((a) => a.get_auto_reply_settings());
  if (!res || !res.ok) {
    appendLog("ERROR: could not read auto reply settings");
    return;
  }
  const s = res.settings || {};
  const set = (id, value) => {
    const el = $(id);
    if (el) el.value = value == null ? "" : String(value);
  };
  set("ar-ask", s.ask_order_id);
  set("ar-confirm", s.order_confirmed);
  set("ar-ack-sent", s.ack_sent);
  set("ar-price", s.price_reply);
  set("ar-delivery", s.delivery_reply);
  set("ar-thanks", s.thanks_reply);
  set("ar-intent-model", s.intent_model);
  set("ar-intent-threshold", s.intent_threshold);
  set("ar-reject-image", s.example_reject_image);
  set("ar-reject-caption", s.reject_caption);
  set("ar-example-image", s.example_image);
  set("ar-min-delay", s.min_delay_seconds);
  set("ar-max-delay", s.max_delay_seconds);
  set("ar-long-chance", s.long_delay_chance);
  set("ar-long-max", s.long_delay_max_seconds);
  set("ar-max-replies", s.max_replies_per_chat);
  set("ar-cooldown", s.cooldown_seconds);
  set("ar-wait", s.ask_wait_seconds);
  set("ar-remind", s.remind_order_id);
  set("ar-remind-after", s.remind_after_seconds);
  const toggle = $("ar-enabled");
  if (toggle) toggle.checked = Boolean(s.enabled);
  const intentToggle = $("ar-intent-enabled");
  if (intentToggle) intentToggle.checked = Boolean(s.intent_enabled);
  const intentText = $("ar-intent-text");
  if (intentText) intentText.textContent = s.intent_enabled ? "On" : "Off";
  paintAutoReplyEnabled(Boolean(s.enabled));
  loadAutoReplyStatus();
}

async function onSaveAutoReply(quiet, enabledOverride, skipStatus) {
  const msg = $("autoreply-msg");
  const res = await callBridge((a) =>
    a.save_auto_reply_settings(collectAutoReplySettings(enabledOverride))
  );
  if (!res || !res.ok) {
    const error = (res && res.error) || "unknown error";
    if (msg) msg.textContent = error;
    appendLog("ERROR: auto reply settings not saved — " + error);
    return false;
  }
  paintAutoReplyEnabled(Boolean(res.settings && res.settings.enabled));
  if (msg) msg.textContent = "Saved";
  if (!quiet) appendLog("— Auto reply settings saved —");
  if (!skipStatus) loadAutoReplyStatus();
  return true;
}

async function onAutoReplyStart() {
  const msg = $("autoreply-msg");
  const startBtn = $("btn-ar-start");
  if (startBtn) startBtn.disabled = true;
  if (msg) msg.textContent = "Starting…";
  if (!(await onSaveAutoReply(true, true, true))) {
    if (startBtn) startBtn.disabled = false;
    return;
  }
  const res = await callBridge((a) => a.start_auto_reply());
  if (!res || !res.ok || !(res.accounts || []).length) {
    const error = (res && res.error) || "no WhatsApp account could start";
    if (msg) msg.textContent = error;
    appendLog("ERROR: auto reply could not start — " + error);
    paintAutoReplyEnabled(false, false);
    await loadAutoReplyStatus();
    const status = $("ar-status");
    if (status) status.textContent = "Not started — " + error;
    if (startBtn) startBtn.disabled = false;
    return;
  }
  if (msg) msg.textContent = "Listening";
  appendLog("● Auto reply listening on " + res.accounts.join(", "));
  paintAutoReplyEnabled(true, true);
  await loadAutoReplyStatus();
  const skipped = res.skipped || [];
  if (skipped.length) {
    appendLog("WARN: auto reply is not listening on " + skipped.join(", ") +
      " — link it in WhatsApp first");
    const status = $("ar-status");
    if (status) status.textContent += " · not listening: " + skipped.join(", ");
  }
}

async function onAutoReplyStop() {
  const msg = $("autoreply-msg");
  const stopBtn = $("btn-ar-stop");
  if (stopBtn) stopBtn.disabled = true;
  if (msg) msg.textContent = "Stopping…";
  const res = await callBridge((a) => a.stop_auto_reply());
  const stopped = Boolean(res && res.ok);
  if (!stopped) {
    const error = (res && res.error) || "unknown error";
    if (msg) msg.textContent = error;
    appendLog("ERROR: auto reply could not stop — " + error);
  } else {
    appendLog("— Auto reply stopped —");
  }
  await onSaveAutoReply(true, false, true);
  paintAutoReplyEnabled(false, false);
  await loadAutoReplyStatus();
  if (stopped && msg) msg.textContent = "Stopped";
}

async function onAutoReplyRefresh() {
  const btn = $("btn-ar-refresh");
  const label = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Refreshing…";
  }
  try {
    const res = await loadAutoReplyStatus();
    const msg = $("autoreply-msg");
    if (msg) {
      msg.textContent = res && res.running
        ? "Listening"
        : "Not started";
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = label;
    }
  }
}

const SETTINGS_SECTIONS = ["accounts", "processing", "autoreply", "updates", "setup", "licence"];

function switchAccountTab(name) {
  const wanted = SETTINGS_SECTIONS.includes(name) ? name : "accounts";
  document.querySelectorAll("#acct-tabs .acct-tab").forEach((tab) => {
    const on = tab.getAttribute("data-acct-tab") === wanted;
    tab.classList.toggle("is-active", on);
    tab.setAttribute("aria-selected", on ? "true" : "false");
    tab.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll("#view-settings .acct-pane").forEach((pane) => {
    const on = pane.getAttribute("data-acct-pane") === wanted;
    pane.classList.toggle("hidden", !on);
    pane.setAttribute("aria-hidden", on ? "false" : "true");
  });
  const view = $("view-settings");
  if (view) view.scrollTop = 0;
}

function wireAccountTabs() {
  const tabs = Array.from(document.querySelectorAll("#acct-tabs .acct-tab"));
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => {
      const name = tab.getAttribute("data-acct-tab");
      switchAccountTab(name);
      if (name === "accounts" && !accountsDirty) loadAccounts();
      if (name === "autoreply") loadAutoReplyStatus();
    });
    tab.addEventListener("keydown", (event) => {
      const key = event.key;
      let next = null;
      if (key === "ArrowDown" || key === "ArrowRight") {
        next = tabs[(index + 1) % tabs.length];
      } else if (key === "ArrowUp" || key === "ArrowLeft") {
        next = tabs[(index - 1 + tabs.length) % tabs.length];
      } else if (key === "Home") {
        next = tabs[0];
      } else if (key === "End") {
        next = tabs[tabs.length - 1];
      }
      if (!next) return;
      event.preventDefault();
      next.focus();
      next.click();
    });
  });
  // "Manage accounts" in the workspace nav always lands on the WhatsApp pane.
  const manage = $("wp-manage");
  if (manage) {
    manage.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("licence");
    });
  }
  const footerSettings = $("wp-footer-settings");
  if (footerSettings) {
    footerSettings.addEventListener("click", () => {
      switchView("settings");
      switchAccountTab("accounts");
    });
  }
  const active = document.querySelector("#acct-tabs .acct-tab.is-active");
  switchAccountTab(active ? active.getAttribute("data-acct-tab") : "accounts");
}

function wireLicence() {
  applyLicenceKeyPlaceholder();
  const form = $("lic-form");
  if (form) form.addEventListener("submit", (e) => { e.preventDefault(); onLicenceActivate(); });
  const input = $("lic-key");
  if (input) {
    // A key is dictated / pasted in groups; keep the caret behaviour simple by
    // upper-casing as it is typed so the check can stay case-insensitive.
    input.addEventListener("input", () => {
      const upper = input.value.toUpperCase();
      if (upper !== input.value) input.value = upper;
    });
  }
  const activate = $("lic-activate");
  if (activate) activate.addEventListener("click", onLicenceActivate);
  const check = $("lic-check");
  if (check) check.addEventListener("click", onLicenceCheck);
  const restore = $("lic-restore");
  if (restore) restore.addEventListener("click", onLicenceRestore);
  const toggle = $("lic-file-toggle");
  if (toggle) {
    toggle.addEventListener("click", () => {
      const box = $("lic-file");
      if (box) box.classList.toggle("hidden");
    });
  }
  const apply = $("lic-record-apply");
  if (apply) apply.addEventListener("click", onLicenceRecordApply);
  // The PC id is copyable from all three places it is shown: the overlay chip,
  // the overlay footer and the Settings card.
  ["lic-device-foot", "btn-licence-copy-device"].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("click", copyLicenceDevice);
  });
  // The pill itself is the copy button (whole row clickable, animated).
  const pcidPill = $("lic-pcid");
  if (pcidPill) pcidPill.addEventListener("click", onPcidCopy);
  // Settings card + workspace footer shortcut.
  const setCheck = $("btn-licence-check");
  if (setCheck) setCheck.addEventListener("click", onLicenceCheck);
  const setOff = $("btn-licence-deactivate");
  if (setOff) setOff.addEventListener("click", onLicenceDeactivate);
  // The licence chip on the "Manage accounts" row: same view, licence pane.
  const wpChip = $("wp-licence-chip");
  if (wpChip) {
    wpChip.addEventListener("click", (e) => {
      e.stopPropagation();
      switchView("settings");
      switchAccountTab("licence");
    });
  }
  wireAccountTabs();
}

wireLicence();

/* pywebview fires this on the injected bridge being ready */
let appBooted = false;
function pywebviewReady() {
  // The bridge can be ready when this script ends *and* fire the event a
  // moment later (or the 600 ms safety net below) — boot once, so the terminal
  // does not print every line twice and the WAHA probe does not run twice.
  if (appBooted) return;
  appBooted = true;
  appendLog("● Python engine connected.");
  // The frameless window's own controls live in the page, so wire them here
  // (the Python bridge is up) rather than on DOMContentLoaded.
  wireWindowChrome();
  // The dashboard can talk to Python now — let the boot clip go.
  hideBootSplash();
  // Gate the app behind the licence: a key stored on this PC (and still
  // trusted) opens straight to the dashboard, otherwise the activation
  // overlay stays up.  renderLicence() calls revealApp() by itself.
  loadLicence(true);
}

/* Reveal the dashboard once a valid licence is confirmed.  This is the body
   of the old pywebviewReady — everything the app needs to paint its first
   screen.  Guarded so a later "Check again" cannot re-run the whole boot. */
let appRevealed = false;
function revealApp() {
  if (appRevealed) return;
  appRevealed = true;
  const btn = $("btn-run");
  if (btn) {
    btn.disabled = false;
    btn.innerHTML = '<i class="fa-solid fa-play"></i>&nbsp;RUN';
  }
  hideLicenceOverlay();
  refreshFailedCount();
  // Pull the saved API settings into the Settings view.
  callBridge(async (a) => {
    const cfg = await a.get_settings();
    if (cfg) {
      savedWhatsAppSettings = {
        base_url: (cfg.base_url || "").trim(),
        api_key: (cfg.api_key || "").trim(),
        session_name: (cfg.session_name || "default").trim(),
      };
      $("set-collect").value = (cfg.collect || "single").trim();
      $("set-chat-workers").value = String(cfg.chat_workers || 4);
      $("set-ocr-workers").value = String(cfg.ocr_workers || 4);
      const skipLensEl = $("set-skip-lens-empty");
      if (skipLensEl) {
        const on = cfg.skip_lens_on_empty_local !== false;
        skipLensEl.checked = on;
        const skipLensText = $("set-skip-lens-empty-text");
        if (skipLensText) skipLensText.textContent = on ? "On" : "Off";
      }
      const provider = String(cfg.provider || "neonize").toLowerCase();
      const providerEl = $("wa-provider-name");
      if (providerEl) {
        providerEl.textContent = provider === "neonize"
          ? "neonize · built-in"
          : "WAHA · legacy fallback";
      }
      const providerNote = $("wa-provider-note");
      if (providerNote) {
        providerNote.textContent = provider === "neonize"
          ? "Runs inside OrderCart — nothing else to install."
          : "An old config.yaml still selects the legacy WAHA transport.";
      }
      if (Array.isArray(cfg.config_problems) && cfg.config_problems.length) {
        showBanner("config.yaml: " + cfg.config_problems.join(" · "), "warn");
        cfg.config_problems.forEach((p) => appendLog("WARN: config — " + p));
      }
      if (cfg.version) $("app-version").textContent = cfg.version;
      // Ask GitHub Releases once per launch when automatic checks are on.
      if (!updateInfo) updateInfo = { version: cfg.version || "", release: true };
      renderUpdate();
      if (cfg.update && cfg.update.check_on_start) checkReleaseUpdates(false);
    }
  });
  // Resume auto reply on launch if it was enabled last time.
  callBridge(async (a) => {
    const ar = await a.get_auto_reply_settings();
    if (ar && ar.ok && ar.settings && ar.settings.enabled) {
      const started = await a.start_auto_reply();
      if (started && started.ok) {
        appendLog("● Auto reply resumed on " + (started.accounts || []).join(", "));
      }
    }
  });
  checkConnection(true);
  // The Dashboard's "Latest orders" panel reads the same output file.
  loadOrders();
  // Which account(s) the next run will visit — filled from the same bridge
  // call the Settings account manager uses.
  loadAccountSummary();
  // The Dashboard chats card lists the recent chats once the bridge is up.
  loadWaChats("");
  // Auto-reply bar on the Dashboard card: paint its live status at startup
  // even if Settings was never opened.
  loadAutoReplyStatus();
  startAccountsPolling();
  // Settings → WhatsApp reads the account card when the pane opens and when
  // the seller presses Refresh status; there is no background re-read.
  // First start after unzipping: check WebView2 / built-in WhatsApp / internet.
  maybeShowFirstRunSetup();
}

if (window.pywebview && window.pywebview.api) {
  pywebviewReady();
} else {
  window.addEventListener("pywebviewready", pywebviewReady);
  // Safety net: some hosts fire the event before our listener attaches.
  setTimeout(() => { if (window.pywebview && window.pywebview.api) pywebviewReady(); }, 600);
}
