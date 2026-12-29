"use strict";

const $ = (id) => document.getElementById(id);
const ROW_HEIGHT = 62; // same as .job in style.css
const REFRESH_MS = 15000;

const STATUS = {
  scheduled: { label: "Scheduled", icon: "M8 1.5a6.5 6.5 0 1 0 0 13a6.5 6.5 0 1 0 0-13M8 4.5V8l2.5 1.5" },
  publishing: { label: "Posting now", icon: "M8 13V3M4 7l4-4 4 4" },
  published: { label: "Posted", icon: "M2.5 8.5l3.5 3.5 7.5-8" },
  failed: { label: "Failed", icon: "M3.5 3.5l9 9M12.5 3.5l-9 9" },
  unknown: { label: "Check page", icon: "M5 5.5a3 3 0 1 1 4.2 2.7Q8 8.8 8 10M8 13.5v.01" },
  missed: { label: "Missed", icon: "M8 2v7M8 13.5v.01" },
  cancelled: { label: "Cancelled", icon: "M3 8h10" },
};
const FILTERS = [
  { name: "Upcoming", statuses: ["scheduled", "publishing"] },
  { name: "Needs attention", statuses: ["failed", "unknown", "missed"], alarm: true },
  { name: "Posted", statuses: ["published"] },
  { name: "Cancelled", statuses: ["cancelled"] },
  { name: "All", statuses: Object.keys(STATUS) },
];

let state = null;      // answer of /api/status
let pages = [];
let filter = FILTERS[0];
let pageNumber = 1;
let chosen = [];       // files of the new post, in posting order
let picked = new Set(); // page ids of the new post
let drawn = {};        // last drawn data, so a refresh without news leaves the page alone

/* ---- small helpers ---- */

// Text always goes in through textContent, so a caption can never become markup.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "text") node.textContent = value;
    else if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

function icon(path) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  svg.append(document.createElementNS(ns, "path"));
  svg.firstChild.setAttribute("d", path);
  return svg;
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("The app is not answering. Check that it is still running, then try again.");
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || "Something went wrong. Reload the page and try again.");
  return body;
}

const send = (path, data, method = "POST") =>
  api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });

const many = (count, one) => `${count} ${one}${count === 1 ? "" : "s"}`;

let toastTimer;
function toast(text, wrong = false) {
  const box = $("toast");
  box.textContent = text;
  box.classList.toggle("wrong", wrong);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, wrong ? 12000 : 5000);
}

// A random ID for one submission. It stays the same while the same content is sent again, even after a
// reload, so a lost answer can't lead to a second copy. Forgotten once the app has said yes.
function submissionId(kind, parts) {
  const print = JSON.stringify(parts);
  const last = JSON.parse(sessionStorage.getItem(kind) || "{}");
  if (last.print === print) return last.id;
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
  sessionStorage.setItem(kind, JSON.stringify({ print, id }));
  return id;
}
const submitted = (kind) => sessionStorage.removeItem(kind);
const fileParts = (file) => [file.name, file.size, file.lastModified];

function problem(id, text) {
  $(id).textContent = text || "";
  $(id).hidden = !text;
}

/* ---- dates, always in the time zone of the app, not of this browser ---- */

// "2035-01-15 18:00"
function stamp(seconds) {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: state.timezone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  }).format(new Date(seconds * 1000));
}
const now = () => Date.now() / 1000;
const clockTime = (seconds) => stamp(seconds).slice(11);

function dayName(seconds) {
  const day = stamp(seconds).slice(0, 10);
  const noon = Date.parse(`${stamp(now()).slice(0, 10)}T12:00Z`);
  const away = Math.round((Date.parse(`${day}T12:00Z`) - noon) / 86400000);
  if (away === 0) return "Today";
  if (away === 1) return "Tomorrow";
  if (away === -1) return "Yesterday";
  const options = { timeZone: "UTC", weekday: "short", day: "numeric", month: "short" };
  if (day.slice(0, 4) !== stamp(now()).slice(0, 4)) { delete options.weekday; options.year = "numeric"; }
  return new Intl.DateTimeFormat("en-GB", options).format(new Date(`${day}T12:00Z`));
}

function away(seconds) {
  const minutes = Math.round((seconds - now()) / 60);
  if (minutes < 1) return "any moment now";
  if (minutes < 60) return `in ${minutes} min`;
  if (minutes < 48 * 60) return `in ${Math.floor(minutes / 60)} h ${minutes % 60} min`;
  return `in ${Math.floor(minutes / 1440)} days`;
}

/* ---- what is on screen ---- */

function kindName(kind, count) {
  if (kind === "reel") return "Reel";
  if (kind === "text") return "Text post";
  return count > 1 ? `Carousel, ${count} images` : "Photo";
}

function drawBoard() {
  if (!state) return;
  $("clock").textContent = clockTime(now());
  $("zone").textContent = state.timezone.replaceAll("_", " ");
  const box = $("next");
  const job = state.next;
  let time = "";
  let lines;
  if (!state.sending) {
    lines = ["This copy no longer posts", "Another copy of the app took over. Close one of them, then restart the other."];
  } else if (job) {
    time = clockTime(job.due_at);
    lines = [`${dayName(job.due_at)}, ${away(job.due_at)}`,
      `${kindName(job.kind, job.file_count)} on ${job.page_name}, ${job.platform === "facebook" ? "Facebook" : "Instagram"}`];
  } else if (pages.length) {
    lines = ["Nothing is scheduled", "Write a post and it takes the next free time."];
  } else {
    lines = ["No pages yet", "Connect your Facebook account to start."];
  }
  if (box.dataset.shown === time + lines.join()) return;
  box.dataset.shown = time + lines.join();
  box.replaceChildren(
    time && el("span", { class: "time", text: time }),
    el("div", { class: "what" }, el("p", {}, el("b", { text: lines[0] })), el("p", { text: lines[1] })));
}

const MARKS = { scheduled: "full", publishing: "full", published: "done", failed: "bad", unknown: "bad", missed: "bad" };
const minuteOfDay = (time) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));

function dayLine(page) {
  // One mark per time of day. Trouble wins over posted, posted wins over waiting.
  const marks = new Map(page.times.map((time) => [time, ""]));
  const rank = ["", "full", "done", "bad"];
  for (const job of page.today) {
    const mark = MARKS[job.status];
    if (rank.indexOf(mark) >= rank.indexOf(marks.get(job.time) || "")) marks.set(job.time, mark);
  }
  const words = { "": "free", full: "scheduled", done: "posted", bad: "needs attention" };
  const all = [...marks].sort();
  const line = el("div", { class: "day", role: "img",
    "aria-label": `Today: ${all.map(([time, mark]) => `${time} ${words[mark]}`).join(", ") || "no times"}` });
  const hand = el("u", { title: "Now" });
  hand.style.left = `${minuteOfDay(clockTime(now())) / 14.4}%`;
  line.append(hand);
  for (const [time, mark] of all) {
    const dot = el("i", { class: mark, title: `${time} today: ${words[mark]}` });
    dot.style.left = `${minuteOfDay(time) / 14.4}%`;
    line.append(dot);
  }
  return line;
}

function drawPages() {
  $("connect").textContent = pages.length ? "Reconnect" : "Connect";
  $("pages").replaceChildren(...(pages.length ? pages.map((page) => el("div", { class: "page" },
    el("div", { class: "row" },
      el("span", { class: "name", text: page.name, title: page.name }),
      el("button", { type: "button", class: "link", text: page.times.length ? "Edit times" : "Set times",
        "aria-label": `Set daily times for ${page.name}`, onclick: () => timesDialog(page) })),
    el("div", { class: "row" },
      el("span", { class: "handle", text: page.has_instagram ? `@${page.instagram || "instagram"}` : "No Instagram linked" }),
      el("button", { type: "button", class: "link soft", text: "Remove", "aria-label": `Remove ${page.name}`,
        onclick: () => removeDialog(page) })),
    el("p", { class: page.times.length ? "times time" : "handle", text: page.times.join("  ") || "No daily times yet" }),
    dayLine(page),
  )) : [el("div", { class: "empty" },
    el("b", { text: "Connect your pages" }),
    el("span", { text: "Log in with Facebook and tick the pages you want to post to. Linked Instagram accounts come along." }),
    el("br"),
    el("button", { type: "button", class: "main", text: "Connect pages", onclick: connectDialog }))]));

  const known = new Set(pages.map((page) => page.page_id));
  picked = new Set([...picked].filter((id) => known.has(id)));
  if (pages.length === 1) picked.add(pages[0].page_id);
  const every = el("input", { type: "checkbox", onchange: () => {
    picked = new Set(every.checked ? known : []);
    boxes.forEach((box) => { box.checked = every.checked; });
  } });
  const sync = () => {
    every.checked = picked.size === pages.length;
    every.indeterminate = picked.size > 0 && picked.size < pages.length;
  };
  const boxes = pages.map((page) => el("input", { type: "checkbox", checked: picked.has(page.page_id), onchange: (event) => {
    picked[event.target.checked ? "add" : "delete"](page.page_id);
    sync();
  } }));
  sync();
  $("picker").replaceChildren(...(pages.length ? [
    pages.length > 1 && el("label", { class: "every" }, every, el("span", { text: `All ${pages.length} pages` })),
    ...pages.map((page, i) => el("label", {}, boxes[i], el("span", { text: page.name }),
      !page.has_instagram && el("span", { class: "hint", text: "Facebook only" }))),
  ].filter(Boolean) : [el("p", { text: "Connect a page first." })]));
}

function drawFilters() {
  $("filters").replaceChildren(...FILTERS.map((item) => {
    const count = item.statuses.reduce((sum, name) => sum + state.counts[name], 0);
    return el("button", { type: "button", "aria-pressed": String(item === filter),
      class: item.alarm && count ? "alarm" : "", onclick: () => {
        filter = item;
        pageNumber = 1;
        refresh();
      } }, item.name, el("span", { class: "count", text: count || "" }));
  }));
}

function jobRow(job) {
  const status = STATUS[job.status];
  const wrong = ["failed", "unknown", "missed"].includes(job.status);
  const title = job.caption.split("\n")[0] || kindName(job.kind, job.file_count);
  const about = `${job.page_name}, ${kindName(job.kind, job.file_count).toLowerCase()}`;
  const link = (text, action) => el("button", { type: "button", class: "link", text,
    "aria-label": `${text}: ${title}, ${job.platform}`, onclick: () => action(job) });
  return el("div", { class: `job ${job.status === "cancelled" ? "off" : ""}` },
    el("div", { class: "at" }, el("span", { class: "time", text: clockTime(job.due_at) }), el("span", { text: dayName(job.due_at) })),
    el("span", { class: `platform ${job.platform}`, text: job.platform === "facebook" ? "Facebook" : "Instagram" }),
    el("div", { class: "body" },
      el("p", { class: "title", text: title, title: job.caption }),
      el("p", { class: `detail ${wrong ? "wrong" : ""}`, text: wrong && job.error ? `${job.page_name}: ${job.error}` : about,
        title: job.error || about })),
    el("span", { class: `state ${job.status}` }, icon(status.icon), status.label),
    el("div", { class: "buttons" },
      job.status === "scheduled" && link("Move", moveDialog),
      job.status === "scheduled" && link("Cancel", cancelDialog),
      wrong && !job.page_removed && link("Send again", retryDialog)));
}

function drawJobs(answer) {
  const first = (answer.page - 1) * perPage() + 1;
  $("range").textContent = answer.total ? `${first} to ${first + answer.jobs.length - 1} of ${answer.total}` : "";
  $("previous").disabled = answer.page <= 1;
  $("following").disabled = answer.page >= answer.pages;
  $("jobs").replaceChildren(...(answer.jobs.length ? answer.jobs.map(jobRow) : [emptyList()]));
}

function emptyList() {
  const texts = {
    Upcoming: pages.length
      ? ["Nothing is scheduled", "Write a post in the New post form, or import many at once from a CSV file."]
      : ["Your schedule starts here", "Connect your pages first. Then set daily times and add your first post."],
    "Needs attention": ["All clear", "Posts that failed, were missed or need a check will show up here."],
    Posted: ["Nothing posted yet", "Posts move here once Facebook or Instagram has accepted them."],
    Cancelled: ["Nothing cancelled", "Posts you cancel are kept here."],
    All: ["No posts yet", "Posts you schedule will show up here."],
  };
  const [title, text] = texts[filter.name];
  return el("div", { class: "empty" }, el("b", { text: title }), el("span", { text }));
}

const phone = matchMedia("(max-width: 640px)");
const perPage = () => (phone.matches ? 10 : Math.max(3, Math.floor($("jobs").clientHeight / ROW_HEIGHT) || 8));

function changed(name, data) {
  const text = JSON.stringify(data);
  if (drawn[name] === text) return false;
  drawn[name] = text;
  return true;
}

let latest = 0;
async function refresh() {
  const mine = ++latest;
  try {
    const query = `status=${filter.statuses.join(",")}&page=${pageNumber}&per_page=${perPage()}`;
    const answers = await Promise.all([api("/api/status"), api("/api/pages"), api(`/api/jobs?${query}`)]);
    if (mine !== latest) return; // a newer refresh is on its way
    let jobs;
    [state, pages, jobs] = answers;
    pageNumber = jobs.page;
    const minute = clockTime(now());
    drawBoard();
    if (changed("pages", [pages, minute])) drawPages();
    if (changed("filters", [state.counts, filter.name])) drawFilters();
    if (changed("jobs", [jobs, filter.name, perPage(), minute.slice(0, 2), pages.length])) drawJobs(jobs);
  } catch (error) {
    if (mine !== latest) return;
    $("next").dataset.shown = "";
    $("next").replaceChildren(el("div", { class: "what" }, el("p", {}, el("b", { text: "No connection to the app" })),
      el("p", { text: "Start it again on your computer. This page then catches up by itself." })));
    if (!state) $("jobs").replaceChildren(el("div", { class: "empty" }, el("b", { text: "The posts could not be loaded" }),
      el("span", { text: error.message })));
  }
}

/* ---- dialogs ---- */

// onOk returns the text for the toast. If it throws, the dialog stays open and shows why.
// While it works, the dialog can't be closed or changed, so nobody starts the same thing twice.
let working = false;
function setWorking(on) {
  working = on;
  $("dialog-ok").disabled = on;
  $("dialog-close").disabled = on;
  $("dialog-body").inert = on;
  $("dialog").setAttribute("closedby", on ? "none" : "closerequest");
}
$("dialog").addEventListener("cancel", (event) => { if (working) event.preventDefault(); });
$("dialog").addEventListener("close", () => { if (working) $("dialog").showModal(); }); // if a browser closes it anyway
addEventListener("keydown", (event) => { if (working && event.key === "Escape") event.preventDefault(); }, true);

function openDialog({ title, body, ok, onOk, close = "Close", busy = ok }) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...body.filter(Boolean));
  $("dialog-ok").textContent = ok || "";
  $("dialog-ok").hidden = !ok;
  setWorking(false);
  $("dialog-close").textContent = close;
  problem("dialog-problem");
  $("dialog-form").onsubmit = async (event) => {
    event.preventDefault();
    if (!ok || working || $("dialog-ok").hidden) return;
    setWorking(true);
    $("dialog-ok").textContent = busy;
    problem("dialog-problem");
    try {
      const text = await onOk();
      setWorking(false);
      $("dialog").close();
      toast(text);
    } catch (error) {
      setWorking(false);
      problem("dialog-problem", error.message);
    }
    $("dialog-ok").textContent = ok;
    refresh();
  };
  $("dialog").showModal();
}

const quote = (job) => el("p", { class: "quote", text: job.caption || kindName(job.kind, job.file_count) });
const where = (job) => `${job.page_name} on ${job.platform === "facebook" ? "Facebook" : "Instagram"}`;
const said = (due) => `${dayName(due).replace(/^(Today|Tomorrow|Yesterday)$/, (word) => word.toLowerCase())} at ${clockTime(due)}`;

function pageLink(job) {
  const url = job.platform === "facebook"
    ? `https://www.facebook.com/${encodeURIComponent(job.page_id)}`
    : `https://www.instagram.com/${encodeURIComponent(job.ig_name || "")}/`;
  return el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: `Open ${where(job)}` });
}

function timesDialog(page) {
  const input = el("input", { type: "text", value: page.times.join(", "), placeholder: "09:00, 13:00, 18:30", autocomplete: "off" });
  openDialog({
    title: `Daily times for ${page.name}`,
    body: [
      el("label", {}, el("span", { class: "dialog-label", text: "Times in 24-hour format" }), input),
      el("p", { class: "hint", text: `Time zone: ${state.timezone.replaceAll("_", " ")}. New posts without a date take the next free one. Posts that are already scheduled stay where they are.` }),
    ],
    ok: "Save times",
    onOk: async () => {
      const { times } = await send(`/api/pages/${encodeURIComponent(page.page_id)}/times`, { times: input.value }, "PUT");
      return times.length ? `${page.name} now posts at ${times.join(", ")}` : `${page.name} has no daily times now`;
    },
  });
}

function removeDialog(page) {
  openDialog({
    title: `Remove ${page.name}?`, ok: "Remove page", close: "Keep it",
    body: [
      el("p", { text: "Its scheduled posts are cancelled and its access token is deleted from this computer." }),
      el("p", { text: "Nothing is deleted on Facebook or Instagram, and past posts stay in this list. To bring the page back, connect it again." }),
    ],
    onOk: async () => {
      const { cancelled } = await api(`/api/pages/${encodeURIComponent(page.page_id)}`, { method: "DELETE" });
      return `${page.name} removed${cancelled ? `, ${many(cancelled, "scheduled post")} cancelled` : ""}`;
    },
  });
}

function timeChoice(first, firstValue, start) {
  const input = el("input", { type: "datetime-local", value: stamp(start).replace(" ", "T"), "aria-label": "Date and time" });
  const radio = (value, text, checked) => el("label", { class: "choice" },
    el("input", { type: "radio", name: "dialog-timing", value, checked, onchange: () => { input.hidden = value !== "fixed"; } }),
    el("span", { text }));
  const box = el("div", {}, el("div", { class: "choices" }, radio(firstValue, first, firstValue === "now"),
    radio("fixed", "Pick a time", firstValue !== "now")), input);
  input.hidden = firstValue === "now";
  const value = () => {
    if (input.hidden) return "";
    if (!input.value) throw new Error("Pick a date and a time.");
    return input.value;
  };
  return { box, value };
}

function moveDialog(job) {
  const time = timeChoice("Next free time", "slot", job.due_at);
  openDialog({
    title: "Move this post", ok: "Move post",
    body: [quote(job), el("p", { text: `${where(job)}, now set for ${said(job.due_at)}.` }), time.box],
    onOk: async () => `Moved to ${said((await send(`/api/jobs/${job.id}/reschedule`, { when: time.value() })).due_at)}`,
  });
}

function cancelDialog(job) {
  openDialog({
    title: "Cancel this post?", ok: "Cancel post", close: "Keep it",
    body: [quote(job), el("p", { text: `It will not go out on ${where(job)}. A cancelled post can't be brought back, you would add it again.` })],
    onOk: async () => { await send(`/api/jobs/${job.id}/cancel`, {}); return "Post cancelled"; },
  });
}

function retryDialog(job) {
  const unsure = job.status === "unknown";
  const time = timeChoice("Right away", "now", now() + 3600);
  const checked = el("input", { type: "checkbox" });
  openDialog({
    title: unsure ? "This post may already be live" : "Send this post again?",
    ok: "Send again",
    body: [
      quote(job),
      el("p", { text: job.error || "" }),
      unsure && el("p", {}, pageLink(job)),
      unsure && el("label", { class: "check" }, checked, el("span", { text: "I looked at the page and this post is not there" })),
      time.box,
    ],
    onOk: async () => {
      const when = time.value();
      const answer = await send(`/api/jobs/${job.id}/retry`, { when, checked_page: checked.checked, version: job.version });
      if (answer.status === "published") return "Facebook says this reel is already live, so it was not sent again";
      return when ? "Scheduled again" : "It goes out within a minute";
    },
  });
}

function connectDialog() {
  if (!state) return;
  if (!state.configured) {
    openDialog({
      title: "Set up your Meta app first",
      body: [
        el("p", { text: "This app posts through a Meta app that belongs to you. Create it once by following docs/META-SETUP.md." }),
        el("p", { text: "Then put META_APP_ID and META_APP_SECRET in the .env file and restart Page Scheduler." }),
      ],
    });
    return;
  }
  const token = el("input", { type: "password", autocomplete: "off", spellcheck: false });
  openDialog({
    title: pages.length ? "Reconnect your pages" : "Connect your pages",
    ok: "Use this token",
    body: [
      el("p", { text: "Facebook opens and asks which pages and Instagram accounts to share. Tick all the ones you want to post to." }),
      pages.length > 0 && el("p", { class: "hint", text: "Daily times and scheduled posts stay as they are." }),
      el("a", { class: "main", href: "/auth/start", text: "Continue with Facebook" }),
      el("details", { ontoggle: (event) => { $("dialog-ok").hidden = !event.target.open; } },
        el("summary", { text: "The login doesn't work? Paste a token instead" }),
        el("p", { class: "hint", text: "docs/META-SETUP.md shows how to get a user token. It is swapped for a long-lived one and never shown again." }),
        el("label", {}, el("span", { class: "dialog-label", text: "User token" }), token)),
    ],
    onOk: async () => (await send("/auth/token", { token: token.value })).message,
  });
  $("dialog-ok").hidden = true;
}

function importDialog() {
  const input = el("input", { type: "file", accept: ".csv,text/csv" });
  openDialog({
    title: "Import posts from a CSV file", ok: "Import posts", busy: "Importing",
    body: [
      el("p", { text: "First copy the images and videos into the folder data/inbox." }),
      el("p", { text: "The file needs these columns: when, pages, platforms, caption, files. Leave when empty to use the next free time. examples/posts.csv shows how." }),
      el("label", {}, el("span", { class: "dialog-label", text: "CSV file" }), input),
      el("p", { class: "hint", text: "If one row has a mistake, nothing is imported, so you can fix it and try again." }),
    ],
    onOk: async () => {
      if (!input.files.length) throw new Error("Choose a CSV file first.");
      const data = new FormData();
      data.append("submission", submissionId("import", fileParts(input.files[0])));
      data.append("file", input.files[0]);
      const { posts } = await api("/api/import", { method: "POST", body: data });
      submitted("import");
      return `Imported ${many(posts, "post")}`;
    },
  });
}

/* ---- new post ---- */

const isVideo = (file) => /\.(mp4|mov)$/i.test(file.name);
const measured = new WeakMap(); // file: { ratio } or { seconds }

// Reads the size of an image or the length of a video in the browser. Unreadable files are left to the server.
function measure(file) {
  const node = document.createElement(isVideo(file) ? "video" : "img");
  const url = URL.createObjectURL(file);
  const finish = (result) => {
    URL.revokeObjectURL(url);
    if (result) measured.set(file, result);
    drawKind();
  };
  node.onerror = () => finish();
  node.onload = () => finish({ ratio: node.naturalWidth / node.naturalHeight });
  node.onloadedmetadata = () => finish({ seconds: node.duration });
  if (isVideo(file)) node.preload = "metadata";
  node.src = url;
}

function warnings() {
  const on = (name) => document.querySelector(`[name=platform][value=${name}]`).checked;
  const found = [];
  for (const file of chosen) {
    const { ratio, seconds } = measured.get(file) || {};
    if (on("instagram") && (ratio < 0.795 || ratio > 1.915)) {
      found.push(`${file.name} is too ${ratio < 1 ? "tall" : "wide"} for Instagram. It takes images from 4:5 to 1.91:1.`);
    }
    if (on("facebook") && (seconds < 3 || seconds > 90.5)) {
      found.push(`${file.name} is ${Math.round(seconds)} seconds long. Facebook takes reels from 3 to 90 seconds.`);
    }
  }
  return found.join(" ");
}

function drawFiles() {
  const list = $("chosen");
  list.querySelectorAll("img").forEach((image) => URL.revokeObjectURL(image.src));
  list.hidden = !chosen.length;
  list.replaceChildren(...chosen.map((file, i) => el("li", {},
    isVideo(file) ? el("span", { class: "film", text: "▶", "aria-hidden": "true" }) : el("img", { src: URL.createObjectURL(file), alt: "" }),
    el("span", { class: "file", text: file.name, title: file.name }),
    i > 0 && el("button", { type: "button", class: "link", text: "Earlier", "aria-label": `Move ${file.name} earlier`,
      onclick: () => { chosen.splice(i - 1, 0, chosen.splice(i, 1)[0]); drawFiles(); } }),
    el("button", { type: "button", class: "link", text: "Remove", "aria-label": `Remove ${file.name}`,
      onclick: () => { chosen.splice(i, 1); drawFiles(); } }))));
  drawKind();
}

function drawKind() {
  const videos = chosen.filter(isVideo).length;
  const text = $("caption").value.trim();
  let kind = "";
  if (videos && chosen.length > 1) kind = "One video on its own, please";
  else if (videos) kind = "Reel";
  else if (chosen.length) kind = kindName("image", chosen.length);
  else if (text) kind = "Text post, Facebook only";
  $("kind").textContent = kind;
  const instagram = document.querySelector("[name=platform][value=instagram]").checked;
  const length = [...text].length;
  $("count").textContent = instagram ? `${length} of 2200` : "";
  $("count").classList.toggle("count-over", instagram && length > 2200);
  problem("form-warning", warnings());
}

function addFiles(files) {
  if (sending) return;
  chosen.push(...files);
  [...files].forEach(measure);
  drawFiles();
}

let sending = false;
function setSending(on) {
  sending = on;
  $("form").inert = on; // what you type now would be lost when the form is cleared
  $("form").classList.toggle("sending", on);
  $("submit").disabled = on;
}

async function submitPost(event) {
  event.preventDefault();
  const button = $("submit");
  if (sending) return;
  problem("form-problem");
  const fixed = document.querySelector("[name=timing]:checked").value === "fixed";
  if (fixed && !$("when").value) {
    problem("form-problem", "Pick a date and a time, or use the next free time.");
    return;
  }
  const data = new FormData();
  data.append("caption", $("caption").value);
  data.append("when", fixed ? $("when").value : "");
  [...picked].sort().forEach((id) => data.append("pages", id));
  document.querySelectorAll("[name=platform]:checked").forEach((box) => data.append("platforms", box.value));
  const parts = [...data.entries()].concat(chosen.map(fileParts));
  data.append("submission", submissionId("post", parts));
  chosen.forEach((file) => data.append("files", file));
  setSending(true);
  button.textContent = chosen.length ? "Copying files" : "Scheduling";
  try {
    const { jobs } = await api("/api/posts", { method: "POST", body: data });
    submitted("post");
    const onPages = new Set(jobs.map((job) => job.page_id)).size;
    toast(`Scheduled for ${said(jobs[0].due_at)}${onPages > 1 ? `, first of ${onPages} pages` : ""}`);
    chosen = [];
    $("caption").value = "";
    drawFiles();
    refresh();
  } catch (error) {
    problem("form-problem", error.message);
    $("form-problem").scrollIntoView({ block: "nearest" });
  }
  setSending(false);
  button.textContent = "Schedule post";
}

/* ---- start ---- */

function show(view) {
  document.body.dataset.view = view;
  document.querySelectorAll(".views button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
}
document.querySelectorAll(".views button").forEach((b) => b.addEventListener("click", () => { show(b.dataset.view); refresh(); }));

$("connect").addEventListener("click", connectDialog);
$("import").addEventListener("click", importDialog);
$("dialog-close").addEventListener("click", () => $("dialog").close());
$("previous").addEventListener("click", () => { pageNumber -= 1; refresh(); });
$("following").addEventListener("click", () => { pageNumber += 1; refresh(); });
$("form").addEventListener("submit", submitPost);
$("caption").addEventListener("input", drawKind);
$("files").addEventListener("change", (event) => { addFiles(event.target.files); event.target.value = ""; });
document.querySelectorAll("[name=platform]").forEach((box) => box.addEventListener("change", drawKind));
document.querySelectorAll("[name=timing]").forEach((box) => box.addEventListener("change", () => {
  $("when").hidden = box.value !== "fixed";
  if (!$("when").value && state) $("when").value = stamp(now() + 3600).replace(" ", "T");
}));
for (const name of ["dragover", "dragleave", "drop"]) {
  $("drop").addEventListener(name, (event) => {
    event.preventDefault();
    $("drop").classList.toggle("over", name === "dragover");
    if (name === "drop") addFiles(event.dataTransfer.files);
  });
}

for (const name of ["dragover", "drop"]) addEventListener(name, (event) => event.preventDefault()); // a missed drop would open the file
addEventListener("beforeunload", (event) => { if (working || sending) event.preventDefault(); });

let resizeTimer;
addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(refresh, 200); });
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(drawBoard, 10000);

(async () => {
  drawKind();
  await refresh();
  if (new URLSearchParams(location.search).has("notice")) {
    history.replaceState(null, "", "/");
    const { kind, text } = await api("/api/notice").catch(() => ({}));
    if (text) toast(text, kind === "error");
  }
})();
