"use strict";

(() => {
  // ------------------------------------------------------------------- basics
  const $ = (selector) => document.querySelector(selector);
  // Nine clearly distinguishable ink colours, all with ≥ 5:1 contrast to white text
  const BAND_COLORS = ["#C2362E", "#AD5410", "#7A6A12", "#2E7D4F", "#12707A", "#2456A6", "#5A47A8", "#8E3A8A", "#B02A63"];
  const URL_LIKE = /https?:\/\/\S+|^(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be|soundcloud\.com|on\.soundcloud\.com)\/\S*$/i;

  const store = {
    get(key) { try { return localStorage.getItem(key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch { /* private mode */ } },
  };

  // ------------------------------------------------------------ languages
  // The server puts the texts of the page's language into the page; other languages are loaded on demand.
  const VERSION = document.documentElement.dataset.version || "";
  let lang = document.documentElement.lang || "en";
  let texts = (() => {
    try { return JSON.parse(document.getElementById("texts").textContent); } catch { return {}; }
  })();

  // t(key, params) fills in {placeholders}; a parameter n of 1 picks the singular <key>_one if there is one
  function t(key, params = {}) {
    const text = (params.n === 1 && texts[`${key}_one`]) || texts[key];
    if (text === undefined) return key;
    return text.replace(/\{(\w+)\}/g, (all, name) => {
      if (!(name in params)) return all;
      const value = params[name];
      return value && typeof value === "object" ? msgText(value) : String(value);
    });
  }

  // messages from the server arrive as {key, params}, older saved ones as plain text
  function msgText(message) {
    if (message === null || message === undefined) return "";
    if (typeof message === "string") return message;
    return message.key ? t(message.key, message.params || {}) : "";
  }

  function locale() {
    if (lang === "de") return "de-DE";
    return (navigator.languages || []).find((l) => /^en\b/i.test(l)) || "en-GB";
  }

  function applyStaticTexts() {
    document.querySelectorAll("[data-t]").forEach((node) => { node.textContent = t(node.dataset.t); });
    for (const attribute of ["aria-label", "placeholder", "title", "alt"]) {
      document.querySelectorAll(`[data-t-${attribute}]`).forEach((node) => {
        node.setAttribute(attribute, t(node.getAttribute(`data-t-${attribute}`)));
      });
    }
    document.querySelectorAll(".lang").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.lang === lang));
    });
  }

  function randomId() {
    const bytes = new Uint8Array(9);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  const clientId = (() => {
    try {
      let id = sessionStorage.getItem("ms-client");
      if (!id) { id = randomId(); sessionStorage.setItem("ms-client", id); }
      return id;
    } catch { return randomId(); }
  })();

  const me = { name: store.get("ms-name") || "", listening: store.get("ms-listening") === "1" };

  let state = null;
  let receivedAt = 0;
  let firstRender = true;
  let events = null;
  let offlineTimer = null;
  let offline = false;
  let seeking = false;
  let volumeDragging = false;
  let volumeTimer = null;
  let volumeWanted = null;   // chosen here, not yet confirmed by the server
  let audioItem = null;
  let pendingSeek = null;
  let blockedToastShown = false;
  let openItem = null;
  let sessionItem = null;

  const el = {
    brand: $("#brand"), people: $("#people"), meButton: $("#me-button"), meDot: $("#me-dot"), meName: $("#me-name"),
    banner: $("#banner"),
    nowCover: $("#now-cover"), nowCoverEmpty: $("#now-cover-empty"), nowTitle: $("#now-title"), nowBand: $("#now-band"),
    nowArtist: $("#now-artist"),
    timeNow: $("#time-now"), timeTotal: $("#time-total"), seek: $("#seek"), statusLine: $("#status-line"),
    prev: $("#btn-prev"), play: $("#btn-play"), playIcon: $("#play-icon"), next: $("#btn-next"),
    output: $("#btn-output"), outputName: $("#output-name"), outputIcon: $("#output-icon"), listen: $("#btn-listen"),
    volumeRow: $("#volume-row"), volume: $("#volume"), volumeValue: $("#volume-value"),
    addForm: $("#add-form"), addInput: $("#add-input"), addSubmit: $("#add-submit"), addNext: $("#add-next"),
    results: $("#results"),
    queue: $("#queue"), queueEmpty: $("#queue-empty"), queueCount: $("#queue-count"), queueHint: $("#queue-hint"),
    shuffle: $("#btn-shuffle"), repeat: $("#btn-repeat"), clear: $("#btn-clear"),
    historyBox: $("#history-box"), history: $("#history"), historyCount: $("#history-count"),
    clearHistory: $("#btn-clear-history"),
    nameDialog: $("#name-dialog"), nameForm: $("#name-form"), nameInput: $("#name-input"), namePreview: $("#name-preview"),
    outputDialog: $("#output-dialog"), speakerList: $("#speaker-list"), speakerHint: $("#speaker-hint"),
    outputClose: $("#output-close"),
    itemDialog: $("#item-dialog"), itemTitle: $("#item-title"), itemMeta: $("#item-meta"), itemActions: $("#item-actions"),
    itemClose: $("#item-close"),
    inviteButton: $("#btn-invite"), inviteDialog: $("#invite-dialog"), inviteQr: $("#invite-qr"), inviteUrl: $("#invite-url"),
    inviteCopy: $("#invite-copy"), inviteClose: $("#invite-close"),
    toasts: $("#toasts"), audio: $("#audio"),
  };

  function colorFor(name) {
    let hash = 2166136261;
    for (const ch of String(name || "").toLowerCase()) {
      hash ^= ch.codePointAt(0);
      hash = Math.imul(hash, 16777619);
    }
    return BAND_COLORS[(hash >>> 0) % BAND_COLORS.length];
  }

  function initials(name) {
    const parts = Array.from(String(name || "?").trim().split(/\s+/), (part) => Array.from(part)[0] || "");
    return (parts.length > 1 ? parts[0] + parts[parts.length - 1] : parts[0]).toUpperCase();
  }

  function fmt(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) seconds = 0;
    seconds = Math.floor(seconds);
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = String(seconds % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
  }

  function clockTime(ts) {
    try {
      return new Date(ts * 1000).toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
    } catch { return ""; }
  }

  function addedTime(ts) {
    // today only the time, otherwise date and time
    try {
      const date = new Date(ts * 1000);
      const now = new Date();
      const sameDay = date.toDateString() === now.toDateString();
      const time = date.toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
      if (sameDay) return time;
      return `${date.toLocaleDateString(locale(), { day: "numeric", month: "numeric" })} ${time}`;
    } catch { return ""; }
  }

  function shortUrl(url) {
    try {
      const u = new URL(url);
      return u.hostname.replace(/^www\./, "") + u.pathname.replace(/\/$/, "");
    } catch { return url; }
  }

  function sourceName(item) {
    return { youtube: "YouTube", soundcloud: "SoundCloud" }[item.source] || t("ui.source.web");
  }

  function speakerName(name) {
    return name || t("ui.speakers.unnamed");
  }

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(id) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#${id}`);
    svg.append(use);
    return svg;
  }

  function makeBand(extra = "") {
    const band = make("div", `band ${extra}`.trim());
    const under = make("span", "band-under");
    const fill = make("span", "band-fill");
    const label = make("span", "band-label");
    fill.append(label);
    band.append(under, fill);
    return band;
  }

  function setBand(band, color, progress, text) {
    if (color) band.style.setProperty("--c", color); else band.style.removeProperty("--c");
    band.style.setProperty("--p", String(Math.max(0, Math.min(1, progress))));
    band.querySelector(".band-under").textContent = text;
    band.querySelector(".band-label").textContent = text;
  }

  function setFill(range, fraction) {
    range.style.setProperty("--fill", `${Math.max(0, Math.min(1, fraction)) * 100}%`);
  }

  // ------------------------------------------------------------------- server
  async function api(path, body, method = "POST") {
    const response = await fetch(path, {
      method,
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "music-streamer",
        "X-User-Name": encodeURIComponent(me.name),
      },
      body: method === "GET" || body === undefined ? undefined : JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* empty */ }
    if (!response.ok) throw new Error(data.error || t("ui.error.server", { status: response.status }));
    return data;
  }

  function act(path, body) {
    return api(path, body).catch((error) => {
      toast(error.message, "error");
      throw error;
    });
  }

  const quiet = () => {};

  function connect() {
    if (events) events.close();
    const url = `/api/events?client=${encodeURIComponent(clientId)}&name=${encodeURIComponent(me.name)}`;
    events = new EventSource(url);
    events.addEventListener("state", (event) => applyState(JSON.parse(event.data)));
    events.addEventListener("open", () => {
      setOffline(false);
      sendPresence();
    });
    events.addEventListener("error", () => setOffline(true));
  }

  function setOffline(value) {
    clearTimeout(offlineTimer);
    if (value) {
      offlineTimer = setTimeout(() => { offline = true; renderBanner(); }, 1500);
    } else if (offline) {
      offline = false;
      renderBanner();
    }
  }

  function sendPresence() {
    if (!me.name) return;
    api("/api/presence", { client: clientId, listening: me.listening }).catch(quiet);
  }

  // -------------------------------------------------------------------- state
  function applyState(next) {
    const previous = state;
    state = next;
    receivedAt = performance.now();
    render(previous);
    syncAudio();
    const notice = next.player.notice;
    if (previous && notice && (!previous.player.notice || previous.player.notice.ts !== notice.ts)) {
      toast(msgText(notice));
    }
    firstRender = false;
  }

  function position() {
    if (!state || !state.current) return 0;
    let value = state.player.position;
    if (state.player.state === "playing" && !state.player.buffering) value += (performance.now() - receivedAt) / 1000;
    const duration = state.current.duration;
    if (duration) value = Math.min(value, duration);
    return Math.max(0, value);
  }

  // ------------------------------------------------------------------ display
  function render(previous) {
    el.brand.textContent = state.title;
    const current = state.current;
    document.title = current && current.title ? `${current.title} – ${state.title}` : state.title;
    renderMe();
    renderPeople();
    renderBanner();
    renderNow();
    renderControls();
    renderQueue();
    renderHistory();
    if (el.outputDialog.open) renderSpeakers();
    if (el.itemDialog.open && openItem) refreshItemDialog();
    if (previous && previous.current && current && previous.current.id !== current.id) updateMediaSession(true);
  }

  function renderMe() {
    el.meName.textContent = me.name || t("ui.me.fallback");
    el.meDot.style.setProperty("--c", colorFor(me.name));
  }

  function renderPeople() {
    const people = state.people || [];
    const shown = people.slice(0, 4);
    el.people.replaceChildren(...shown.map((person) => {
      const dot = make("span", `person${person.listening ? " person--listening" : ""}`, initials(person.name));
      dot.style.setProperty("--c", colorFor(person.name));
      dot.title = t(person.listening ? "ui.people.listening" : "ui.people.online", { name: person.name });
      return dot;
    }));
    if (people.length > shown.length) {
      const more = make("span", "person person--more", `+${people.length - shown.length}`);
      more.title = people.slice(4).map((p) => p.name).join(", ");
      el.people.append(more);
    }
    el.people.setAttribute("aria-label", t("ui.people.label", { names: people.map((p) => p.name).join(", ") || t("ui.people.nobody") }));
  }

  function renderBanner() {
    const lines = [];
    if (offline) lines.push(t("ui.offline"));
    if (state) lines.push(...state.warnings.map(msgText));
    el.banner.replaceChildren(...lines.map((text) => make("p", "", text)));
    el.banner.hidden = lines.length === 0;
  }

  function setCover(img, empty, primary, fallback) {
    const wanted = primary || fallback;
    if (!wanted) {
      img.hidden = true;
      img.removeAttribute("src");
      delete img.dataset.want;
      empty.hidden = false;
      return;
    }
    if (img.dataset.want === wanted) return;
    img.dataset.want = wanted;
    img.dataset.fallback = fallback || "";
    img.onload = () => {
      // for missing large pictures YouTube delivers a 120 px wide placeholder
      if (img.naturalWidth <= 120 && img.dataset.fallback && img.src !== img.dataset.fallback) {
        img.src = img.dataset.fallback;
        return;
      }
      img.hidden = false;
      empty.hidden = true;
    };
    img.onerror = () => {
      if (img.dataset.fallback && img.src !== img.dataset.fallback) img.src = img.dataset.fallback;
      else { img.hidden = true; empty.hidden = false; }
    };
    img.src = wanted;
  }

  function renderNow() {
    const current = state.current;
    if (current) {
      el.nowTitle.textContent = current.title || shortUrl(current.url);
      el.nowArtist.textContent = current.artist || sourceName(current);
      el.nowBand.classList.remove("band--empty");
      setBand(el.nowBand, colorFor(current.added_by), 1, t("ui.now.requested_by", { name: current.added_by }));
      setCover(el.nowCover, el.nowCoverEmpty, current.artwork, current.thumbnail);
      return;
    }
    el.nowBand.classList.add("band--empty");
    setBand(el.nowBand, null, 0, "");
    setCover(el.nowCover, el.nowCoverEmpty, null, null);
    if (state.queue.length) {
      el.nowTitle.textContent = t("ui.now.ready");
      el.nowArtist.textContent = state.output.kind === "browser"
        ? t("ui.now.ready_browser")
        : t("ui.now.ready_cast", { speaker: speakerName(state.output.name) });
    } else {
      el.nowTitle.textContent = t("ui.now.nothing");
      el.nowArtist.textContent = t("ui.now.nothing_hint");
    }
  }

  function statusText() {
    const output = state.output;
    const current = state.current;
    const speaker = speakerName(output.name);
    if (output.state === "connecting") return [t("ui.status.connecting", { speaker }), false];
    if (output.state === "error" || output.state === "reconnecting") {
      return [msgText(output.message) || t("ui.status.unreachable", { speaker }), true];
    }
    if (current && state.player.buffering) {
      if (current.status === "downloading") return [t("ui.status.buffering", { percent: Math.round(current.progress * 100) }), false];
      if (current.status === "resolving") return [t("ui.status.checking"), false];
      if (current.status === "waiting") return [t("ui.status.waiting"), false];
      if (output.kind === "cast") return [t("ui.status.starting", { speaker }), false];
    }
    if (output.kind === "browser" && state.player.state === "playing" && !me.listening) {
      return [t("ui.status.browser_playing", { n: state.listeners }), false];
    }
    return ["", false];
  }

  function renderControls() {
    const playing = state.player.state === "playing";
    el.playIcon.setAttribute("href", playing ? "#i-pause" : "#i-play");
    el.play.setAttribute("aria-label", t(playing ? "ui.pause" : "ui.play"));
    el.play.disabled = !state.current && state.queue.length === 0;
    el.prev.disabled = !state.current && state.history.length === 0;
    el.next.disabled = !state.current && state.queue.length === 0;
    el.seek.disabled = !state.current || !state.current.duration;

    const [text, isError] = statusText();
    el.statusLine.textContent = text;
    el.statusLine.classList.toggle("status-line--error", isError);

    const output = state.output;
    el.outputName.textContent = output.kind === "browser" ? t("ui.output.browser") : speakerName(output.name);
    el.outputIcon.setAttribute("href", output.kind === "browser" ? "#i-browser" : "#i-speaker");
    el.output.classList.toggle("chip--busy", output.state === "connecting");
    el.output.classList.toggle("chip--problem", output.state === "error");
    el.output.setAttribute("aria-label", t("ui.output.choose", { name: el.outputName.textContent }));

    el.listen.setAttribute("aria-pressed", String(me.listening));

    const hasVolume = output.kind === "cast" && typeof output.volume === "number";
    el.volumeRow.hidden = !hasVolume;
    if (hasVolume && !volumeDragging && volumeWanted === null) {
      const percent = Math.round(output.volume * 100);
      el.volume.value = String(percent);
      el.volumeValue.textContent = `${percent} %`;
      setFill(el.volume, percent / 100);
    }

    el.repeat.setAttribute("aria-pressed", String(state.player.repeat));
    el.shuffle.disabled = state.queue.length < 2;
    el.clear.disabled = state.queue.length === 0;
  }

  function stripStatus(item) {
    switch (item.status) {
      case "resolving": return { progress: 0, sub: t("ui.status.checking") };
      case "waiting": return { progress: 0, sub: t("ui.strip.waiting") };
      case "downloading": return { progress: Math.max(0.04, item.progress), sub: t("ui.status.buffering", { percent: Math.round(item.progress * 100) }) };
      case "error": return { progress: 1, sub: msgText(item.error) || t("ui.strip.error") };
      default: return { progress: 1, sub: item.artist || sourceName(item) };
    }
  }

  function createStrip() {
    const li = make("li", "strip");
    const handle = make("div", "strip-handle");
    const up = make("button", "strip-step strip-step--up");
    up.type = "button";
    up.title = t("ui.strip.up");
    up.setAttribute("aria-label", t("ui.strip.up"));
    up.append(icon("i-up"));
    const grip = make("button", "strip-grip");
    grip.type = "button";
    grip.title = t("ui.strip.drag");
    const number = make("span", "strip-no");
    grip.append(number, icon("i-grip"));
    const down = make("button", "strip-step strip-step--down");
    down.type = "button";
    down.title = t("ui.strip.down");
    down.setAttribute("aria-label", t("ui.strip.down"));
    down.append(icon("i-down"));
    handle.append(up, grip, down);
    const card = make("button", "strip-card");
    card.type = "button";
    const thumb = make("img", "strip-thumb");
    thumb.alt = "";
    thumb.loading = "lazy";
    const main = make("div", "strip-main");
    const title = make("p", "strip-title");
    const band = makeBand();
    const sub = make("p", "strip-sub");
    const subText = make("span", "strip-sub-text");
    const added = make("span", "strip-added");
    sub.append(subText, " ", added);
    main.append(title, band, sub);
    const side = make("div", "strip-side");
    const time = make("span", "strip-time");
    const more = make("span", "strip-more");
    more.append(icon("i-more"));
    side.append(time, more);
    card.append(thumb, main, side);
    li.append(handle, card);
    card.addEventListener("click", () => openItemDialog(li.dataset.id));
    up.addEventListener("click", () => moveItem(li.dataset.id, "up"));
    down.addEventListener("click", () => moveItem(li.dataset.id, "down"));
    grip.addEventListener("pointerdown", (event) => startDrag(event, li, grip));
    grip.addEventListener("keydown", (event) => {
      const keys = { ArrowUp: "up", ArrowDown: "down", Home: "top", End: "end" };
      const where = keys[event.key];
      if (!where) return;
      event.preventDefault();
      moveItem(li.dataset.id, where);
    });
    return li;
  }

  function updateStrip(li, item, index, total) {
    const signature = [lang, index, total, item.title, item.artist, item.status, item.progress, JSON.stringify(item.error),
      item.duration, item.thumbnail, item.added_by, item.added_at, addedTime(item.added_at)].join("|");
    if (li.dataset.sig === signature) return;
    li.dataset.sig = signature;
    const { progress, sub } = stripStatus(item);
    li.classList.toggle("strip--error", item.status === "error");
    li.querySelector(".strip-no").textContent = String(index + 1);
    li.querySelector(".strip-step--up").disabled = index === 0;
    li.querySelector(".strip-step--down").disabled = index >= total - 1;
    const title = item.title || shortUrl(item.url);
    li.querySelector(".strip-title").textContent = title;
    const band = li.querySelector(".band");
    band.classList.toggle("band--error", item.status === "error");
    setBand(band, item.status === "error" ? null : colorFor(item.added_by), progress, item.added_by);
    li.querySelector(".strip-sub-text").textContent = sub;
    const added = addedTime(item.added_at);
    li.querySelector(".strip-added").textContent = added ? t("ui.strip.added", { time: added }) : "";
    li.querySelector(".strip-time").textContent = item.duration ? fmt(item.duration) : "";
    const thumb = li.querySelector(".strip-thumb");
    if (item.thumbnail && thumb.getAttribute("src") !== item.thumbnail) thumb.src = item.thumbnail;
    if (!item.thumbnail) thumb.removeAttribute("src");
    li.querySelector(".strip-grip").setAttribute("aria-label", t("ui.strip.grip", { pos: index + 1, total, title }));
    li.querySelector(".strip-card").setAttribute("aria-label", t(added ? "ui.strip.card" : "ui.strip.card_notime",
      { pos: index + 1, title, name: item.added_by, time: added, status: sub }));
  }

  function renderQueue() {
    if (drag.active || drag.hold) { drag.pending = true; return; }
    drag.pending = false;
    const items = state.queue;
    // focus (e.g. on the handle while moving with the keyboard) does not survive moving the node in the DOM
    const focused = document.activeElement && document.activeElement.closest ? document.activeElement.closest(".strip") : null;
    const focusedId = focused ? focused.dataset.id : null;
    const focusedClass = focused && document.activeElement.classList.contains("strip-grip") ? ".strip-grip" : ".strip-card";
    const existing = new Map(Array.from(el.queue.children, (li) => [li.dataset.id, li]));
    items.forEach((item, index) => {
      let li = existing.get(item.id);
      if (li) existing.delete(item.id);
      else {
        li = createStrip();
        li.dataset.id = item.id;
        if (!firstRender) li.classList.add("strip--new");
      }
      updateStrip(li, item, index, items.length);
      if (el.queue.children[index] !== li) el.queue.insertBefore(li, el.queue.children[index] || null);
    });
    existing.forEach((li) => li.remove());
    if (focusedId && document.activeElement === document.body) {
      const again = el.queue.querySelector(`.strip[data-id="${focusedId}"] ${focusedClass}`);
      if (again) again.focus({ preventScroll: true });
    }
    el.queueEmpty.hidden = items.length > 0;
    el.queueHint.hidden = items.length < 2;
    el.queueCount.textContent = items.length ? String(items.length) : "";
  }

  // ------------------------------------------------- reordering the playlist
  // Arrows (tap or keyboard) and dragging the handle. While dragging, the list stays local;
  // changes from the server are applied afterwards.
  const drag = { active: false, hold: false, pending: false, li: null, grip: null, pointerId: null,
    startY: 0, grabOffset: 0, moved: false };

  function moveItem(id, where) {
    drag.hold = true;
    return act(`/api/items/${id}/move`, { to: where })
      .catch(quiet)
      .finally(() => { drag.hold = false; if (drag.pending) renderQueue(); });
  }

  function renumber() {
    Array.from(el.queue.children).forEach((li, index) => {
      li.querySelector(".strip-no").textContent = String(index + 1);
    });
  }

  function startDrag(event, li, grip) {
    if (event.button !== 0 || drag.active || drag.hold) return;
    if (el.queue.children.length < 2) return;
    drag.li = li;
    drag.grip = grip;
    drag.pointerId = event.pointerId;
    drag.startY = event.clientY;
    drag.moved = false;
    drag.grabOffset = event.clientY - li.getBoundingClientRect().top;
    // Do not listen on the handle: as soon as the strip is moved in the DOM, the handle loses
    // the pointer capture and the release would never arrive.
    document.addEventListener("pointermove", onDragMove);
    document.addEventListener("pointerup", endDrag);
    document.addEventListener("pointercancel", endDrag);
  }

  function dragTop(li) {
    return el.queue.getBoundingClientRect().top + li.offsetTop;
  }

  function onDragMove(event) {
    if (event.pointerId !== drag.pointerId) return;
    const li = drag.li;
    if (!drag.moved) {
      if (Math.abs(event.clientY - drag.startY) < 6) return;
      drag.moved = true;
      drag.active = true;
      li.classList.add("strip--dragging");
      el.queue.classList.add("queue--dragging");
      document.body.classList.add("is-dragging");
    }
    event.preventDefault();
    const y = event.clientY;
    // target slot: in front of the first neighbour whose middle is below the pointer
    const siblings = Array.from(el.queue.children).filter((node) => node !== li);
    let reference = null;
    for (const node of siblings) {
      const rect = node.getBoundingClientRect();
      if (y < rect.top + rect.height / 2) { reference = node; break; }
    }
    if (li.nextSibling !== reference) {
      el.queue.insertBefore(li, reference);
      renumber();
    }
    li.style.transform = `translateY(${y - drag.grabOffset - dragTop(li)}px)`;
    const margin = 70;
    if (y < margin) window.scrollBy(0, -12);
    else if (y > window.innerHeight - margin) window.scrollBy(0, 12);
  }

  function endDrag(event) {
    if (event.pointerId !== drag.pointerId) return;
    const { li } = drag;
    document.removeEventListener("pointermove", onDragMove);
    document.removeEventListener("pointerup", endDrag);
    document.removeEventListener("pointercancel", endDrag);
    drag.pointerId = null;
    drag.grip = null;
    if (!drag.moved) { drag.li = null; return; }
    li.style.transform = "";
    li.classList.remove("strip--dragging");
    el.queue.classList.remove("queue--dragging");
    document.body.classList.remove("is-dragging");
    drag.active = false;
    const id = li.dataset.id;
    const index = Array.from(el.queue.children).indexOf(li);
    const next = li.nextElementSibling;
    const was = state ? state.queue.findIndex((item) => item.id === id) : -1;
    drag.li = null;
    if (event.type === "pointercancel" || index === was) { renderQueue(); return; }
    drag.hold = true;
    act(`/api/items/${id}/move`, { to: index, before: next ? next.dataset.id : null })
      .catch(quiet)
      .finally(() => { drag.hold = false; renderQueue(); });
  }

  function renderHistory() {
    const items = state.history;
    el.historyBox.hidden = items.length === 0;
    el.historyCount.textContent = items.length ? String(items.length) : "";
    const signature = lang + items.map((i) => `${i.id}:${i.title}`).join(",");
    if (el.history.dataset.sig === signature) return;
    el.history.dataset.sig = signature;
    el.history.replaceChildren(...items.map((item) => {
      const li = make("li", "hist");
      const dot = make("span", "hist-dot");
      dot.style.setProperty("--c", colorFor(item.added_by));
      const text = make("div", "hist-text");
      const title = item.title || shortUrl(item.url);
      const meta = { name: item.added_by, added: addedTime(item.added_at), played: item.played_at ? clockTime(item.played_at) : "" };
      text.append(make("p", "hist-title", title),
        make("p", "hist-meta", t(item.played_at ? "ui.history.meta_played" : "ui.history.meta", meta)));
      const actions = make("div", "hist-actions");
      const again = make("button", "tool", t("ui.history.again"));
      again.type = "button";
      again.setAttribute("aria-label", t("ui.history.again_label", { title }));
      again.addEventListener("click", () => {
        act(`/api/items/${item.id}/requeue`, { where: "end" })
          .then(() => toast(t("ui.history.requeued", { title }))).catch(quiet);
      });
      const more = make("button", "tool");
      more.type = "button";
      more.append(icon("i-more"));
      more.setAttribute("aria-label", t("ui.history.more", { title }));
      more.addEventListener("click", () => openItemDialog(item.id));
      actions.append(again, more);
      li.append(dot, text, actions);
      return li;
    }));
  }

  // ----------------------------------------------------------------- progress
  let lastSecond = -1;
  function tick() {
    if (state) {
      const current = state.current;
      const duration = current && current.duration ? current.duration : 0;
      const value = position();
      if (!seeking) {
        el.seek.max = String(duration || 100);
        el.seek.value = String(value);
        setFill(el.seek, duration ? value / duration : 0);
        const second = Math.floor(value);
        if (second !== lastSecond || !current) {
          lastSecond = second;
          el.timeNow.textContent = current ? fmt(value) : "0:00";
        }
      }
      el.timeTotal.textContent = duration ? fmt(duration) : (current ? "–:––" : "0:00");
    }
    requestAnimationFrame(tick);
  }

  // ---------------------------------------------------- listening along
  function syncAudio() {
    const audio = el.audio;
    if (!me.listening || !state) {
      if (!audio.paused) audio.pause();
      return;
    }
    const current = state.current;
    if (!current || !current.media) {
      if (!audio.paused) audio.pause();
      updateMediaSession(false);
      return;
    }
    const shouldPlay = state.player.state === "playing" && !state.player.buffering;
    if (audioItem !== current.id) {
      audioItem = current.id;
      audio.src = current.media;
      pendingSeek = position();
    }
    const target = position();
    if (audio.readyState >= 1) {
      if (Math.abs(audio.currentTime - target) > (shouldPlay ? 1.5 : 0.25)) audio.currentTime = target;
    } else {
      pendingSeek = target;
    }
    if (shouldPlay && audio.paused) {
      audio.play().then(() => { blockedToastShown = false; }).catch(onPlayBlocked);
    } else if (!shouldPlay && !audio.paused) {
      audio.pause();
    }
    updateMediaSession(false);
  }

  function onPlayBlocked(error) {
    if (!error || error.name !== "NotAllowedError" || blockedToastShown) return;
    blockedToastShown = true;
    toast(t("ui.audio.blocked"), "info", {
      label: t("ui.audio.unblock"),
      run: () => { blockedToastShown = false; el.audio.play().catch(quiet); },
    });
  }

  function unlockAudio() {
    // must happen right inside the click, otherwise phones block the sound
    const audio = el.audio;
    if (state && state.current && state.current.media) {
      audioItem = state.current.id;
      audio.src = state.current.media;
      pendingSeek = position();
    } else {
      audioItem = null;
      audio.src = "/static/silence.mp3";
    }
    audio.play().catch(quiet);
  }

  function setListening(on) {
    me.listening = on;
    store.set("ms-listening", on ? "1" : "0");
    el.listen.setAttribute("aria-pressed", String(on));
    if (on) unlockAudio(); else el.audio.pause();
    sendPresence();
    syncAudio();
  }

  function updateMediaSession(force) {
    if (!("mediaSession" in navigator) || !state || !me.listening) return;
    const current = state.current;
    if (!current) {
      navigator.mediaSession.metadata = null;
      sessionItem = null;
      return;
    }
    const key = `${current.id}|${current.title}`;
    if (force || sessionItem !== key) {
      sessionItem = key;
      const artwork = [current.artwork, current.thumbnail].filter(Boolean).map((src) => ({ src }));
      try {
        navigator.mediaSession.metadata = new MediaMetadata({
          title: current.title || t("ui.media.unknown_title"),
          artist: current.artist || "",
          album: t("ui.now.requested_by", { name: current.added_by }),
          artwork,
        });
      } catch { /* older browsers */ }
    }
    navigator.mediaSession.playbackState = state.player.state === "playing" ? "playing" : "paused";
  }

  function setupMediaSession() {
    if (!("mediaSession" in navigator)) return;
    const handlers = {
      play: () => act("/api/player/play").catch(quiet),
      pause: () => act("/api/player/pause").catch(quiet),
      nexttrack: () => act("/api/player/next").catch(quiet),
      previoustrack: () => act("/api/player/previous").catch(quiet),
      seekto: (details) => act("/api/player/seek", { position: details.seekTime }).catch(quiet),
    };
    for (const [action, handler] of Object.entries(handlers)) {
      try { navigator.mediaSession.setActionHandler(action, handler); } catch { /* not supported */ }
    }
  }

  el.audio.addEventListener("loadedmetadata", () => {
    if (pendingSeek !== null) {
      try { el.audio.currentTime = pendingSeek; } catch { /* does not matter */ }
      pendingSeek = null;
    }
  });

  // -------------------------------------------------------------- notices
  function toast(text, kind = "info", action) {
    const node = make("div", `toast toast--${kind}`);
    node.setAttribute("role", kind === "error" ? "alert" : "status");
    node.append(make("span", "", text));
    if (action) {
      const button = make("button", "btn btn--small", action.label);
      button.type = "button";
      button.addEventListener("click", () => { action.run(); node.remove(); });
      node.append(button);
    }
    el.toasts.append(node);
    while (el.toasts.children.length > 3) el.toasts.firstElementChild.remove();
    setTimeout(() => node.remove(), action ? 12000 : kind === "error" ? 7000 : 4500);
  }

  // -------------------------------------------------------------- dialogs
  function openNameDialog() {
    el.nameInput.value = me.name;
    updateNamePreview();
    if (!el.nameDialog.open) el.nameDialog.showModal();
    setTimeout(() => el.nameInput.focus(), 50);
  }

  function cleanName(value) {
    return String(value || "").replace(/[\u0000-\u001f\u007f]/g, "").replace(/\s+/g, " ").trim().slice(0, 32);
  }

  function updateNamePreview() {
    const name = cleanName(el.nameInput.value);
    setBand(el.namePreview, colorFor(name), 1, name || t("ui.name.placeholder"));
  }

  el.nameInput.addEventListener("input", updateNamePreview);
  el.nameForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const name = cleanName(el.nameInput.value);
    if (!name) { el.nameInput.focus(); return; }
    const changed = name !== me.name;
    me.name = name;
    store.set("ms-name", name);
    el.nameDialog.close();
    renderMe();
    if (changed || !events) connect();
  });
  el.nameDialog.addEventListener("cancel", (event) => {
    if (!me.name) event.preventDefault();  // no name, no entry
  });
  el.meButton.addEventListener("click", openNameDialog);

  function renderSpeakers() {
    const currentId = state.output.id;
    const entries = [{ id: "browser", name: t("ui.speakers.browser"), model: t("ui.speakers.browser_hint"), type: "browser" }]
      .concat(state.speakers.map((s) => ({
        ...s,
        name: speakerName(s.name),
        model: s.type === "group" ? t("ui.speakers.group") : s.model,
      })));
    el.speakerList.replaceChildren(...entries.map((entry) => {
      const li = make("li");
      const button = make("button", "speaker");
      button.type = "button";
      button.setAttribute("aria-pressed", String(entry.id === currentId));
      const text = make("span");
      text.append(make("span", "speaker-name", entry.name), make("span", "speaker-model", entry.model));
      const status = make("span", "speaker-state",
        entry.id === currentId ? t({ connecting: "ui.speakers.connecting", error: "ui.speakers.error",
          reconnecting: "ui.speakers.reconnecting" }[state.output.state] || "ui.speakers.active") : "");
      button.append(icon(entry.type === "browser" ? "i-browser" : "i-speaker"), text, status);
      button.addEventListener("click", () => chooseOutput(entry.id, button));
      li.append(button);
      return li;
    }));
    el.speakerHint.textContent = t(state.speakers.length ? "ui.speakers.hint" : "ui.speakers.none");
  }

  async function chooseOutput(id, button) {
    if (id === "browser" && !me.listening) setListening(true);
    if (id === state.output.id && state.output.state === "ok") { el.outputDialog.close(); return; }
    button.setAttribute("aria-busy", "true");
    button.querySelector(".speaker-state").textContent = t("ui.speakers.connecting");
    try {
      await api("/api/output", { id });
      el.outputDialog.close();
    } catch (error) {
      toast(error.message, "error");
    } finally {
      button.removeAttribute("aria-busy");
    }
  }

  el.output.addEventListener("click", () => {
    if (!state) return;
    renderSpeakers();
    el.outputDialog.showModal();
  });
  el.outputClose.addEventListener("click", () => el.outputDialog.close());

  function findItem(id) {
    if (!state) return null;
    if (state.current && state.current.id === id) return { item: state.current, where: "current", index: -1 };
    let index = state.queue.findIndex((i) => i.id === id);
    if (index >= 0) return { item: state.queue[index], where: "queue", index };
    index = state.history.findIndex((i) => i.id === id);
    if (index >= 0) return { item: state.history[index], where: "history", index };
    return null;
  }

  function openItemDialog(id) {
    openItem = id;
    refreshItemDialog();
    if (!el.itemDialog.open) el.itemDialog.showModal();
  }

  function refreshItemDialog() {
    const found = findItem(openItem);
    if (!found) { el.itemDialog.close(); return; }
    const { item, where, index } = found;
    el.itemTitle.textContent = item.title || shortUrl(item.url);
    const parts = [t("ui.item.requested", { name: item.added_by, time: addedTime(item.added_at) })];
    if (item.duration) parts.push(t("ui.item.length", { length: fmt(item.duration) }));
    if (item.status === "error" && item.error) parts.push(msgText(item.error).replace(/[.!]$/, ""));
    el.itemMeta.textContent = parts.join(". ") + ".";
    const actions = [];
    const run = (path, body, done) => () => {
      el.itemDialog.close();
      act(path, body).then(() => done && toast(done)).catch(quiet);
    };
    if (where === "queue") {
      actions.push([t("ui.item.play_now"), run(`/api/items/${item.id}/play`)]);
      if (index > 0) actions.push([t("ui.item.play_next"), run(`/api/items/${item.id}/move`, { to: "next" })]);
      if (index > 0) actions.push([t("ui.strip.up"), run(`/api/items/${item.id}/move`, { to: "up" })]);
      if (index < state.queue.length - 1) actions.push([t("ui.strip.down"), run(`/api/items/${item.id}/move`, { to: "down" })]);
      if (index < state.queue.length - 1) actions.push([t("ui.item.to_end"), run(`/api/items/${item.id}/move`, { to: "end" })]);
      if (item.status === "error") actions.push([t("ui.item.retry"), run(`/api/items/${item.id}/retry`)]);
      actions.push([t("ui.item.remove"), run(`/api/items/${item.id}/remove`, {}, t("ui.item.removed")), "danger"]);
    } else if (where === "history") {
      actions.push([t("ui.item.again_next"), run(`/api/items/${item.id}/requeue`, { where: "next" }, t("ui.item.again_next_done"))]);
      actions.push([t("ui.item.again_end"), run(`/api/items/${item.id}/requeue`, { where: "end" }, t("ui.item.again_end_done"))]);
      actions.push([t("ui.item.play_now"), run(`/api/items/${item.id}/play`)]);
      actions.push([t("ui.item.remove_history"), run(`/api/items/${item.id}/remove`), "danger"]);
    } else {
      actions.push([t("ui.item.skip"), run("/api/player/next")]);
      actions.push([t("ui.item.remove_current"), run(`/api/items/${item.id}/remove`), "danger"]);
    }
    const nodes = actions.map(([label, handler, kind]) => {
      const button = make("button", `action${kind ? ` action--${kind}` : ""}`, label);
      button.type = "button";
      button.addEventListener("click", handler);
      return button;
    });
    if (/^https?:\/\//i.test(item.url || "")) {   // never link javascript: or other addresses
      const link = make("a", "action", t("ui.item.open", { source: sourceName(item) }));
      link.href = item.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      nodes.push(link);
    }
    el.itemActions.replaceChildren(...nodes);
  }

  el.itemClose.addEventListener("click", () => el.itemDialog.close());
  el.itemDialog.addEventListener("close", () => { openItem = null; });
  const nowCard = $("#now");
  nowCard.addEventListener("click", () => { if (state && state.current) openItemDialog(state.current.id); });
  nowCard.addEventListener("keydown", (event) => {
    if ((event.key === "Enter" || event.key === " ") && state && state.current) {
      event.preventDefault();
      openItemDialog(state.current.id);
    }
  });

  for (const dialog of [el.outputDialog, el.itemDialog, el.inviteDialog]) {
    dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
  }

  // ----------------------------------------------------------------- controls
  el.play.addEventListener("click", () => {
    if (!state) return;
    // Send an explicit "play" or "pause" (no toggle): switching on listening along already starts
    // playback in browser mode, an extra toggle would pause it again right away.
    const startsPlaying = state.player.state !== "playing";
    if (startsPlaying && state.output.kind === "browser" && !me.listening) setListening(true);
    act(startsPlaying ? "/api/player/play" : "/api/player/pause").catch(quiet);
  });
  el.next.addEventListener("click", () => act("/api/player/next").catch(quiet));
  el.prev.addEventListener("click", () => act("/api/player/previous").catch(quiet));

  el.listen.addEventListener("click", () => {
    const on = !me.listening;
    setListening(on);
    if (on && state && state.output.kind === "browser" && state.player.state !== "playing" && (state.current || state.queue.length)) {
      act("/api/player/play").catch(quiet);
    }
  });

  el.seek.addEventListener("input", () => {
    seeking = true;
    const value = Number(el.seek.value);
    el.timeNow.textContent = fmt(value);
    setFill(el.seek, value / (Number(el.seek.max) || 1));
  });
  el.seek.addEventListener("change", () => {
    const value = Number(el.seek.value);
    seeking = false;
    act("/api/player/seek", { position: value }).catch(quiet);
  });
  el.seek.addEventListener("blur", () => { seeking = false; });

  function sendVolume() {
    // remember the value now: a state update during the delay must not replace it with the old one
    const percent = Number(el.volume.value);
    volumeWanted = percent;
    clearTimeout(volumeTimer);
    volumeTimer = setTimeout(() => {
      act("/api/player/volume", { level: percent / 100 }).catch(quiet).finally(() => {
        if (volumeWanted !== percent) return;
        volumeWanted = null;
        if (state) renderControls();
      });
    }, 120);
  }
  el.volume.addEventListener("input", () => {
    volumeDragging = true;
    el.volumeValue.textContent = `${el.volume.value} %`;
    setFill(el.volume, Number(el.volume.value) / 100);
    sendVolume();
  });
  el.volume.addEventListener("change", () => { volumeDragging = false; sendVolume(); });

  el.shuffle.addEventListener("click", () => act("/api/playlist/shuffle").then(() => toast(t("ui.toast.shuffled"))).catch(quiet));
  el.repeat.addEventListener("click", () => {
    const on = !(state && state.player.repeat);
    act("/api/player/repeat", { on })
      .then(() => toast(t(on ? "ui.toast.repeat_on" : "ui.toast.repeat_off"))).catch(quiet);
  });

  // first tap asks "Sure?", the second one within 3.5 s does it
  function armedButton(button, run) {
    const text = button.querySelector("span");
    const reset = () => { delete button.dataset.armed; text.textContent = t(text.dataset.t); };
    button.addEventListener("click", () => {
      if (button.dataset.armed) {
        reset();
        run();
        return;
      }
      button.dataset.armed = "1";
      text.textContent = t("ui.confirm");
      setTimeout(() => { if (button.dataset.armed) reset(); }, 3500);
    });
  }
  armedButton(el.clear, () => act("/api/playlist/clear").then(() => toast(t("ui.toast.cleared"))).catch(quiet));
  armedButton(el.clearHistory, () => act("/api/playlist/clear-history").catch(quiet));

  // ---------------------------------------------------------------- requests
  function updateAddButton() {
    const text = el.addInput.value.trim();
    el.addSubmit.textContent = t(text && !URL_LIKE.test(text) ? "ui.add.search" : "ui.add.submit");
    if (!text) el.results.hidden = true;
  }
  el.addInput.addEventListener("input", updateAddButton);

  el.addForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = el.addInput.value.trim();
    if (!text) { el.addInput.focus(); return; }
    if (!me.name) { openNameDialog(); return; }
    if (!URL_LIKE.test(text)) { search(text); return; }
    el.addSubmit.disabled = true;
    el.addSubmit.setAttribute("aria-busy", "true");
    try {
      const result = await api("/api/items", { url: text, where: el.addNext.checked ? "next" : "end" });
      el.addInput.value = "";
      updateAddButton();
      const first = result.items && result.items[0];
      toast(first && first.title ? t("ui.toast.added", { title: first.title }) : t("ui.toast.added_buffering"));
    } catch (error) {
      toast(error.message, "error");
    } finally {
      el.addSubmit.disabled = false;
      el.addSubmit.removeAttribute("aria-busy");
    }
  });

  let searchToken = 0;
  async function search(query) {
    const token = ++searchToken;
    el.results.hidden = false;
    el.results.replaceChildren(make("p", "results-note", t("ui.search.searching", { query })));
    el.addSubmit.disabled = true;
    try {
      const data = await api(`/api/search?q=${encodeURIComponent(query)}`, undefined, "GET");
      if (token !== searchToken) return;
      renderResults(query, data.results || []);
    } catch (error) {
      if (token !== searchToken) return;
      el.results.replaceChildren(make("p", "results-note", error.message));
    } finally {
      el.addSubmit.disabled = false;
    }
  }

  function renderResults(query, results) {
    const head = make("div", "results-head");
    head.append(make("span", "", t(results.length ? "ui.search.results" : "ui.search.none", { query })));
    const close = make("button", "", t("ui.close"));
    close.type = "button";
    close.addEventListener("click", () => { el.results.hidden = true; });
    head.append(close);
    const rows = results.map((result) => {
      const row = make("div", "result");
      const img = make("img");
      img.alt = "";
      img.loading = "lazy";
      if (result.thumbnail) img.src = result.thumbnail;
      const text = make("div");
      text.append(make("p", "result-title", result.title),
        make("p", "result-meta", [result.artist, result.duration ? fmt(result.duration) : (result.is_live ? t("ui.search.live") : "")].filter(Boolean).join(", ")));
      const add = make("button", "result-add");
      add.type = "button";
      add.append(icon("i-plus"));
      add.setAttribute("aria-label", t("ui.search.add", { title: result.title }));
      add.addEventListener("click", async () => {
        if (add.dataset.done) return;
        add.disabled = true;
        try {
          await api("/api/items", { url: result.url, where: el.addNext.checked ? "next" : "end" });
          add.dataset.done = "1";
          add.replaceChildren(icon("i-check"));
          add.setAttribute("aria-label", t("ui.search.added", { title: result.title }));
          toast(t("ui.toast.added", { title: result.title }));
        } catch (error) {
          toast(error.message, "error");
        } finally {
          add.disabled = false;
        }
      });
      row.append(img, text, add);
      return row;
    });
    el.results.replaceChildren(head, ...rows);
  }

  // ----------------------------------------------------------------- keyboard
  document.addEventListener("keydown", (event) => {
    if (event.target !== document.body || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === " ") { event.preventDefault(); el.play.click(); }
    else if (event.key === "/") { event.preventDefault(); el.addInput.focus(); }
  });

  // ------------------------------------------------------------------ invite (QR code)
  el.inviteButton.addEventListener("click", async () => {
    el.inviteUrl.textContent = "";
    el.inviteQr.removeAttribute("src");
    el.inviteDialog.showModal();
    try {
      const data = await api("/api/invite", undefined, "GET");
      el.inviteUrl.textContent = data.url;
      el.inviteQr.src = `/api/invite.svg?u=${encodeURIComponent(data.url)}`;
    } catch (error) {
      el.inviteDialog.close();
      toast(error.message, "error");
    }
  });
  el.inviteClose.addEventListener("click", () => el.inviteDialog.close());

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);   // only on https:// or localhost
      return true;
    } catch { /* fall back */ }
    // http:// in the LAN: copy through a hidden text field (inside the dialog, the rest of the page is inert)
    const area = make("textarea", "copy-helper");
    area.value = text;
    area.setAttribute("readonly", "");
    el.inviteDialog.append(area);
    area.select();
    let done = false;
    try { done = document.execCommand("copy"); } catch { /* not supported */ }
    area.remove();
    return done;
  }

  el.inviteCopy.addEventListener("click", async () => {
    const url = el.inviteUrl.textContent;
    if (!url) return;
    if (await copyText(url)) {
      toast(t("ui.invite.copied"));
    } else {
      window.getSelection().selectAllChildren(el.inviteUrl);
      toast(t("ui.invite.copy_failed"), "error");
    }
  });

  // ---------------------------------------------------------------- language switch
  async function setLanguage(next) {
    if (next === lang) return;
    try {
      const response = await fetch(`/api/texts?lang=${encodeURIComponent(next)}&v=${encodeURIComponent(VERSION)}`);
      if (!response.ok) throw new Error(String(response.status));
      texts = await response.json();
    } catch {
      toast(t("ui.error.network"), "error");
      return;
    }
    lang = next;
    document.documentElement.lang = next;
    document.cookie = `ms-lang=${next}; path=/; max-age=31536000; samesite=lax`;
    applyStaticTexts();
    updateAddButton();
    updateNamePreview();
    renderMe();
    if (state) {
      render(null);
      if (el.outputDialog.open) renderSpeakers();
    }
  }
  document.querySelectorAll(".lang").forEach((button) => {
    button.addEventListener("click", () => setLanguage(button.dataset.lang));
  });

  // -------------------------------------------------------------------- start
  applyStaticTexts();
  setupMediaSession();
  updateAddButton();
  renderMe();
  el.listen.setAttribute("aria-pressed", String(me.listening));
  requestAnimationFrame(tick);
  setInterval(() => { if (me.listening) syncAudio(); }, 4000);
  if (me.name) connect();
  else openNameDialog();
})();
