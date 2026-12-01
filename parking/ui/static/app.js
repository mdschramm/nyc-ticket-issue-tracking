"use strict";

// Controls cascade: day -> precinct -> (time range) -> issuer -> tickets. Each step reloads the next one
// and keeps the earlier choice when it is still available.

const $ = (id) => document.getElementById(id);

// Every ticket is a pulsing dot (see style.css), coloured by violation code from a pool of saturated colours that
// stay visible on the map's pale streets, green parks and blue water. Pale yellows and light cyans are left out on
// purpose. The codes from the config get the first colours, so they look the same every time; other codes take the
// next free colour as they appear, and when there are more codes than colours the colours repeat (the hover text
// always shows the code).
const PALETTE = ["#ff1a1a", "#0057ff", "#e600e6", "#ff8c00", "#7a1fff", "#00b3a4", "#d4006a", "#2d2d2d"];
const codeColours = new Map();
function colourFor(code) {
  if (!codeColours.has(code)) codeColours.set(code, PALETTE[codeColours.size % PALETTE.length]);
  return codeColours.get(code);
}

// How sure we are of a point, from the transform's precision levels, changes how the dot is filled.
const EXACT = new Set(["address"]);
const ESTIMATED = new Set(["cross_street_offset", "interpolated"]);

const state = {
  defaultCodes: [],
  tickets: [], // in time order
  markers: [], // one Leaflet marker per ticket, added to the map as the replay reaches it
  knots: [], // {t: seconds into the replay, minute: clock minute} per ticket
  total: 0, // replay length in seconds
  shown: 0,
  position: 0, // seconds
  playing: false,
  lastFrame: 0,
};

// Map ---------------------------------------------------------------------------------------------

const map = L.map("map").setView([40.7128, -74.006], 11); // the background tiles come from the server's config

const trail = L.polyline([], { color: "#33415c", weight: 2, opacity: 0.55, dashArray: "4 6", interactive: false }).addTo(map);

// Requests ----------------------------------------------------------------------------------------

const latest = {}; // newest request per kind, so a slow answer never overwrites a newer one

async function api(kind, path, params) {
  const token = (latest[kind] = (latest[kind] || 0) + 1);
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== null && value !== undefined && value !== "") query.set(key, value);
  }
  let response;
  try {
    response = await fetch(`/api/${path}?${query}`);
  } catch (error) {
    showError("Cannot reach the local server. Is `python -m parking serve` still running?");
    return null;
  }
  const body = await response.json().catch(() => ({}));
  if (token !== latest[kind]) return null; // superseded
  if (!response.ok) {
    showError(body.error || `Request failed (${response.status})`);
    return null;
  }
  showError("");
  return body;
}

function showError(message) {
  $("error").textContent = message;
  $("error").hidden = !message;
}

function selection() {
  return {
    day: $("day").value,
    precinct: $("precinct").value,
    from: $("from").value,
    to: $("to").value,
    codes: $("allcodes").checked ? "all" : "default",
  };
}

function rangeIsValid() {
  const { from, to } = selection();
  const ok = !from || !to || from <= to;
  if (!ok) showError("The start time must be before the end time.");
  return ok;
}

// Controls ----------------------------------------------------------------------------------------

function fill(select, entries, placeholder) {
  const previous = select.value;
  select.replaceChildren();
  if (placeholder !== null) select.add(new Option(placeholder, ""));
  for (const [value, label] of entries) select.add(new Option(label, value));
  if ([...select.options].some((option) => option.value === previous)) select.value = previous;
}

const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

async function loadDays() {
  const days = await api("days", "days");
  if (!days) return;
  if (!days.length) {
    $("hint").textContent = "No days with located tickets yet. Run `python -m parking transform` first.";
    return;
  }
  const label = ({ day, tickets }) =>
    `${new Date(`${day}T12:00:00`).toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short", year: "numeric" })} (${plural(tickets, "ticket")})`;
  fill($("day"), days.map((d) => [d.day, label(d)]), null);
  // Start on the busiest day so there is something to see.
  $("day").value = days.reduce((best, d) => (d.tickets > best.tickets ? d : best)).day;
  await loadPrecincts();
}

async function loadPrecincts() {
  const { day, codes } = selection();
  const precincts = await api("precincts", "precincts", { day, codes });
  if (!precincts) return;
  fill($("precinct"), precincts.map((p) => [p.precinct, `Precinct ${p.precinct} (${plural(p.tickets, "ticket")})`]), "All precincts");
  await loadIssuers();
}

async function loadIssuers() {
  if (!rangeIsValid()) return;
  const issuers = await api("issuers", "issuers", selection());
  if (!issuers) return;
  const label = (i) => `${i.agency} ${i.code}${i.command ? ` · ${i.command}` : ""} (${plural(i.tickets, "ticket")})`;
  fill($("issuer"), issuers.map((i) => [i.issuer, label(i)]), issuers.length ? "Choose an issuer…" : "No issuers for this selection");
  await loadTickets();
}

async function loadTickets() {
  pause();
  const issuer = $("issuer").value;
  if (!issuer) {
    clearReplay();
    $("status").textContent = "";
    return;
  }
  const data = await api("tickets", "tickets", { ...selection(), issuer, other: $("other").checked ? "1" : "0" });
  if (!data) return;
  clearReplay();
  state.tickets = data.tickets;
  const notes = [];
  if (data.unplaced) notes.push(`${plural(data.unplaced, "ticket")} could not be placed (no usable address)`);
  if (data.bad_time) notes.push(`${plural(data.bad_time, "ticket")} had no usable time`);
  $("status").textContent = [`${plural(data.tickets.length, "ticket")} shown`, ...notes].join("; ") + ".";
  if (!data.tickets.length) return;

  state.markers = data.tickets.map(makeMarker);
  buildLegend();
  map.fitBounds(L.latLngBounds(data.tickets.map((t) => [t.lat, t.lon])), { padding: [50, 50], maxZoom: 16 });
  buildTimeline(0);
  $("play").disabled = $("restart").disabled = false;
  play();
}

// Markers -----------------------------------------------------------------------------------------

function dotClass(ticket) {
  if (EXACT.has(ticket.precision)) return "dot exact";
  if (ESTIMATED.has(ticket.precision)) return "dot estimated";
  return "dot area"; // an intersection or the middle of a block
}

function makeMarker(ticket) {
  const icon = L.divIcon({
    className: "ticket-icon",
    html: `<span class="${dotClass(ticket)}" style="--c:${colourFor(ticket.code)}"></span>`, // colour is from our own palette
    iconSize: [32, 32],
    iconAnchor: [16, 16],
  });
  const marker = L.marker([ticket.lat, ticket.lon], { icon, keyboard: false });
  const tip = document.createElement("div");
  const time = document.createElement("div");
  time.className = "tip-time";
  time.textContent = `${formatMinute(ticket.minute)} · violation ${ticket.code}`;
  tip.append(time);
  for (const text of [ticket.description, ticket.location || "location unknown", `precision: ${ticket.precision}`, `summons ${ticket.summons}`]) {
    if (!text) continue;
    const line = document.createElement("div");
    line.textContent = text;
    tip.append(line);
  }
  marker.bindTooltip(tip, { offset: [10, 0] });
  return marker;
}

// The newest ticket is drawn larger with a faster ring. A marker's element only exists while it is on the map.
function markLatest(marker, on) {
  marker.getElement()?.querySelector(".dot")?.classList.toggle("latest", on);
  marker.setZIndexOffset(on ? 1000 : 0);
}

function buildLegend() {
  const legend = $("legend");
  legend.replaceChildren();
  const codes = new Map();
  for (const t of state.tickets) if (!codes.has(t.code)) codes.set(t.code, t.description);
  for (const [code, description] of codes) {
    const item = document.createElement("div");
    item.className = "item";
    const swatch = document.createElement("span");
    swatch.className = "swatch";
    const dot = document.createElement("span");
    dot.className = "dot exact static";
    dot.style.setProperty("--c", colourFor(code));
    swatch.append(dot);
    const text = document.createElement("span");
    text.textContent = `${code}${description ? ` · ${description}` : ""}`;
    item.append(swatch, text);
    legend.append(item);
  }
}

function clearReplay() {
  for (const marker of state.markers) marker.remove();
  trail.setLatLngs([]);
  Object.assign(state, { tickets: [], markers: [], knots: [], total: 0, shown: 0, position: 0 });
  $("legend").replaceChildren();
  $("clock").textContent = "--:--";
  $("count").textContent = "";
  $("scrub").value = 0;
  $("play").disabled = $("restart").disabled = true;
  $("play").textContent = "Play";
}

// Timeline ----------------------------------------------------------------------------------------
// Each ticket gets a moment in the replay. With "skip idle gaps" tickets are spaced evenly and the clock
// races through quiet stretches; without it the replay runs in proportion to the real clock.

function buildTimeline(keepFraction) {
  const { tickets } = state;
  const n = tickets.length;
  const length = Number($("length").value);
  const lead = 0.6;
  const first = tickets[0].minute;
  const last = tickets[n - 1].minute;
  const even = $("skip").checked || last === first;
  let previous = -Infinity;
  state.knots = tickets.map((ticket, i) => {
    const share = even ? (n === 1 ? 0 : i / (n - 1)) : (ticket.minute - first) / (last - first);
    previous = Math.max(lead + share * length, previous + 0.15);
    return { t: previous, minute: ticket.minute };
  });
  state.total = previous + 2;
  state.position = keepFraction * state.total;
  render();
}

function clockMinute(p) {
  const { knots } = state;
  if (p <= knots[0].t) return knots[0].minute;
  for (let i = 1; i < knots.length; i++) {
    if (p <= knots[i].t) {
      const a = knots[i - 1];
      const b = knots[i];
      return a.minute + ((p - a.t) / (b.t - a.t)) * (b.minute - a.minute);
    }
  }
  return knots[knots.length - 1].minute;
}

function formatMinute(minute) {
  const whole = Math.floor(minute);
  const hours = Math.floor(whole / 60) % 24;
  const text = String(whole % 60).padStart(2, "0");
  return `${hours % 12 || 12}:${text} ${hours < 12 ? "AM" : "PM"}`;
}

// Playback ----------------------------------------------------------------------------------------

function setShown(count) {
  const { markers, tickets } = state;
  const previous = state.shown;
  for (let i = previous; i < count; i++) markers[i].addTo(map);
  for (let i = previous - 1; i >= count; i--) markers[i].remove();
  if (previous > 0 && previous <= count) markLatest(markers[previous - 1], false);
  state.shown = count;
  if (count > 0) markLatest(markers[count - 1], true);
  trail.setLatLngs(tickets.slice(0, count).map((t) => [t.lat, t.lon]));
}

function render() {
  const { knots, position, tickets } = state;
  if (!knots.length) return;
  let count = 0;
  while (count < knots.length && knots[count].t <= position) count++;
  if (count !== state.shown) setShown(count);

  $("clock").textContent = formatMinute(clockMinute(position));
  $("count").textContent = `${count} / ${tickets.length} tickets`;
  $("scrub").value = Math.round((position / state.total) * 1000);
}

function frame(now) {
  if (!state.playing) return;
  const elapsed = Math.min((now - state.lastFrame) / 1000, 0.25); // a hidden tab must not jump ahead
  state.lastFrame = now;
  state.position = Math.min(state.total, state.position + elapsed);
  render();
  if (state.position >= state.total) pause("Replay");
  else requestAnimationFrame(frame);
}

function play() {
  if (!state.knots.length) return;
  if (state.position >= state.total) state.position = 0;
  state.playing = true;
  $("play").textContent = "Pause";
  state.lastFrame = performance.now();
  requestAnimationFrame(frame);
}

function pause(label = "Play") {
  state.playing = false;
  $("play").textContent = label;
}

$("play").addEventListener("click", () => (state.playing ? pause() : play()));
$("restart").addEventListener("click", () => {
  pause();
  state.position = 0;
  render();
  play();
});
$("scrub").addEventListener("input", () => {
  pause();
  state.position = ($("scrub").value / 1000) * state.total;
  render();
});

// Control changes ---------------------------------------------------------------------------------

$("day").addEventListener("change", loadPrecincts);
$("allcodes").addEventListener("change", loadPrecincts);
$("precinct").addEventListener("change", loadIssuers);
$("from").addEventListener("change", loadIssuers);
$("to").addEventListener("change", loadIssuers);
$("issuer").addEventListener("change", loadTickets);
$("other").addEventListener("change", loadTickets);
function retime() {
  if (!state.knots.length) return;
  buildTimeline(state.position / state.total);
}
$("length").addEventListener("change", retime);
$("skip").addEventListener("change", retime);

(async function start() {
  const config = await api("config", "config");
  if (!config) return;
  L.tileLayer(config.tile_url, { attribution: config.attribution, maxZoom: 19 }).addTo(map);
  state.defaultCodes = config.default_violation_codes;
  state.defaultCodes.forEach(colourFor); // fixed colours for the tracked codes
  $("codesnote").textContent = `Default: ${state.defaultCodes.join(", ")}`;
  await loadDays();
})();
