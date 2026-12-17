// state.js - application state (panes, layout, toggles, viewports per space)
// and the pure helpers over it: URL-hash (de)serialisation, band matching,
// space grouping. No DOM here so the functions can be unit-tested.

export const MAX_PANES = 4;

export function createPane(id) {
  return {
    id,                 // 1..4
    fileId: null,       // catalog FileEntry.id
    entry: null,        // FileEntry (for the header label), may be null for hash-restored ids
    fileInfo: null,     // /api/files/{id}/bands payload
    band: null,
    cmap: "viridis",
    stretch: { mode: "auto", vmin: null, vmax: null, ranges: null, scale: "linear" },
    bit: null,          // flags kind: null = count view, else 0-based index into flag_masks
    diff: { enabled: false, paneId: null, fileId: null, band: null, vmax: null },
    // false-colour composite: three float bands of this file on R, G, B.
    // `shared` = one stretch range for all channels; `gamma` > 1 brightens.
    // `standard` = name of a fixed display standard (/api/standards) or null
    // for the per-scene stretch; `overlay` outlines the display mask.
    // `exposure` (stops) scales a standard's range for all channels: -1 = twice the range.
    // `flagged` paints pixels flagged inside the processing area as grey hatching.
    rgb: { enabled: false, r: null, g: null, b: null, shared: false, gamma: 1, standard: null, overlay: false, exposure: 0, flagged: false },
    // display adjustment applied to the rendered image in every mode (single
    // band, diff, composite, per-scene or a standard); 1 / 1 = none. It changes
    // only how the picture looks, never the numbers (legend, values, stretch).
    adjust: { brightness: 1, contrast: 1 },
  };
}

// -- brightness / contrast ------------------------------------------------------
// Applied on the client to the rendered image (and the colour bar, so the legend
// still matches what is on screen), the same for R, G and B so hues are kept:
// brightness multiplies, contrast scales about mid-grey. Lock stretch carries it.

export const ADJUST_MIN = 0.25;
export const ADJUST_MAX = 4;

/** A clean {brightness, contrast}: finite, clamped to ADJUST_MIN..ADJUST_MAX, rounded to 0.01; junk -> 1. */
export function normAdjust(a) {
  const one = (v) => {
    const n = typeof v === "string" ? Number(v) : v;
    if (typeof n !== "number" || !Number.isFinite(n) || n <= 0) return 1;
    return Math.round(Math.min(ADJUST_MAX, Math.max(ADJUST_MIN, n)) * 100) / 100;
  };
  return { brightness: one(a && a.brightness), contrast: one(a && a.contrast) };
}

export function adjustIsIdentity(a) {
  const n = normAdjust(a);
  return n.brightness === 1 && n.contrast === 1;
}

/** The canvas / CSS filter for an adjustment ("none" when there is none). */
export function adjustFilter(a) {
  if (adjustIsIdentity(a)) return "none";
  const n = normAdjust(a);
  return `brightness(${n.brightness}) contrast(${n.contrast})`;
}

/** Short label of an adjustment ("" when there is none), e.g. "brightness 1.20 · contrast 1.50". */
export function adjustText(a) {
  if (adjustIsIdentity(a)) return "";
  const n = normAdjust(a);
  const parts = [];
  if (n.brightness !== 1) parts.push(`brightness ${n.brightness.toFixed(2)}`);
  if (n.contrast !== 1) parts.push(`contrast ${n.contrast.toFixed(2)}`);
  return parts.join(" · ");
}

// -- fixed display standards -----------------------------------------------------
// A standard (viewer/standards/*.standard.json, served by /api/standards) is a
// frozen set of numbers for one composite (its channels are match_keys). It
// replaces the per-scene stretch, so the same water looks the same in every
// scene. Kinds: two_domain (lagoon / ocean ranges from a fixed mask, blended
// across the inlets), curve (one log curve per channel, no mask) and linear
// (one narrow linear range per channel, no mask).

const STD_NAME_RE = /^[A-Za-z0-9_.-]{1,64}$/;

/** The standards of `list` that fit the composite `names` of `fileInfo` (channel match_keys equal). */
export function standardsFor(fileInfo, names, list) {
  if (!fileInfo || !names || names.length !== 3 || !Array.isArray(list)) return [];
  const keys = names.map((n) => (bandByName(fileInfo, n) || {}).match_key);
  if (!keys.every(Boolean)) return [];
  return list.filter((s) => Array.isArray(s.channels) && s.channels.length === 3 && s.channels.every((k, i) => k === keys[i]));
}

/** The standard a pane state renders with: its chosen one when it fits the composite, else null (per-scene). */
export function activeStandard(p, list) {
  const r = p && p.rgb;
  if (!r || !r.enabled || !r.standard || !r.r || !r.g || !r.b) return null;
  return standardsFor(p.fileInfo, [r.r, r.g, r.b], list).find((s) => s.name === r.standard) || null;
}

const fmtStd = (v) => (Math.abs(v) >= 0.1 || v === 0 ? String(+v.toPrecision(3)) : v.toPrecision(2));

// exposure of a standard, in stops: the choices and a clean value
export const EXPOSURE_STEPS = [-3, -2.5, -2, -1.5, -1, -0.5, 0, 0.5, 1];
export function normExposure(v) {
  const n = typeof v === "string" ? Number(v) : v;
  if (typeof n !== "number" || !Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(-3, Math.round(n * 2) / 2));
}
/** Label of an exposure ("" at 0), e.g. "exposure -1 (range x2)". */
export function exposureText(e) {
  const n = normExposure(e);
  if (!n) return "";
  const f = 2 ** -n;
  return `exposure ${n > 0 ? "+" : ""}${n} (range ×${f >= 1 ? +f.toFixed(2) : +f.toFixed(3)})`;
}

/** One legend line per channel [r, g, b]: the standard's numbers (scaled by the exposure: the range shown). */
export function standardChannelText(std, exposure = 0) {
  const k = 2 ** -normExposure(exposure);
  const p0 = (std && std.params) || {};
  const sc = (x) => (Array.isArray(x) ? x.map(sc) : typeof x === "number" ? x * k : x);
  const p = k === 1 ? p0 : Object.fromEntries(Object.entries(p0).map(([key, v]) => [key, sc(v)]));
  if (std && std.kind === "two_domain" && p.lagoon && p.ocean) {
    return [0, 1, 2].map((i) => `lagoon ${fmtStd(p.lagoon[i][0])}…${fmtStd(p.lagoon[i][1])} · ocean ${fmtStd(p.ocean[i][0])}…${fmtStd(p.ocean[i][1])}`);
  }
  if (std && std.kind === "curve" && p.floor && p.vmax) {
    return [0, 1, 2].map((i) => `log k=${fmtStd(p.floor[i])} 0…${fmtStd(p.vmax[i])}`);
  }
  if (std && std.kind === "linear" && p.range) {
    return [0, 1, 2].map((i) => `${fmtStd(p.range[i][0])}…${fmtStd(p.range[i][1])}`);
  }
  return ["", "", ""];
}

/** Short description of a standard for titles and the info line: label, source sample date, notes. */
export function standardSummary(std) {
  if (!std) return "per-scene stretch (p2..p98 of this file)";
  const src = std.source || {};
  const parts = [std.label || std.name];
  if (src.date) parts.push(`sample ${src.date}`);
  if (std.kind === "two_domain") parts.push("scale differs across the barrier island");
  return parts.join(" · ");
}

// -- RGB composites ------------------------------------------------------------
// Presets are nominal Sentinel-2 wavelengths per channel, first choice first
// (865 = B8A at 20 m, 833 = B08 when only the 10 m band is present).

export const RGB_PRESETS = [
  { id: "true", label: "True colour (665/560/492)", channels: [[665], [560], [492]] },
  { id: "nir", label: "False colour NIR (865/665/560)", channels: [[865, 833], [665], [560]] },
  { id: "swir", label: "SWIR (2202/865/665)", channels: [[2202, 1614], [865, 833], [665]] },
  { id: "rededge", label: "Red edge (704/665/560)", channels: [[704, 740], [665], [560]] },
];

const FAMILY_ORDER = ["Rrs", "rhow", "rhos", "rhot", "rhorc"];
const familyOf = (b) => (b && typeof b.match_key === "string" && b.match_key.includes("@") ? b.match_key.split("@")[0] : null);

/** Spectral families present in `fileInfo`, the family of `preferBand` first, then Rrs, rhow, ... */
export function spectralFamilies(fileInfo, preferBand = null) {
  const fams = new Set();
  const pb = preferBand ? bandByName(fileInfo, preferBand) : null;
  if (familyOf(pb)) fams.add(familyOf(pb));
  for (const f of FAMILY_ORDER) fams.add(f);
  for (const b of (fileInfo && fileInfo.bands) || []) if (b.kind === "float" && familyOf(b)) fams.add(familyOf(b));
  return [...fams];
}

/** Band names [r, g, b] for a preset (id or object) in `fileInfo`, all from one family; null when a channel is missing. */
export function resolveRgbPreset(fileInfo, preset, preferBand = null) {
  const pr = typeof preset === "string" ? RGB_PRESETS.find((p) => p.id === preset) : preset;
  if (!fileInfo || !pr) return null;
  for (const fam of spectralFamilies(fileInfo, preferBand)) {
    const names = pr.channels.map((cands) => {
      for (const wl of cands) {
        const b = bandByMatchKey(fileInfo, `${fam}@${wl}`);
        if (b && b.kind === "float") return b.name;
      }
      return null;
    });
    if (names.every(Boolean)) return names;
  }
  return null;
}

/** Preset id that resolves to exactly `names` for this file, else "custom". */
export function rgbPresetOf(fileInfo, names, preferBand = null) {
  if (!names || names.length !== 3) return "custom";
  for (const pr of RGB_PRESETS) {
    const r = resolveRgbPreset(fileInfo, pr, preferBand);
    if (r && r.every((n, i) => n === names[i])) return pr.id;
  }
  return "custom";
}

/** Composite to start with: the first preset that resolves, else three float bands (longest wavelength on R), else null. */
export function defaultRgb(fileInfo, preferBand = null) {
  for (const pr of RGB_PRESETS) {
    const r = resolveRgbPreset(fileInfo, pr, preferBand);
    if (r) return r;
  }
  const floats = ((fileInfo && fileInfo.bands) || []).filter((b) => b.kind === "float");
  if (floats.length < 3) return null;
  return [floats[2].name, floats[1].name, floats[0].name];
}

/** Map a composite of `srcInfo` onto `dstInfo` by match_key; null unless all three channels resolve. */
export function mapRgbByMatchKey(srcInfo, names, dstInfo) {
  if (!names || names.length !== 3) return null;
  const out = names.map((n) => {
    const b = bandByName(srcInfo, n);
    const m = b && bandByMatchKey(dstInfo, b.match_key);
    return m && m.kind === "float" ? m.name : null;
  });
  return out.every(Boolean) ? out : null;
}

/** Lock-stretch group of a pane state: panes with the same key share one
 *  stretch. Single band -> its match_key; composite -> "rgb:" + the three
 *  channels' match_keys; null when empty, in diff mode or unresolvable. */
export function stretchLockKey(p) {
  if (!p || !p.fileInfo || (p.diff && p.diff.enabled)) return null;
  const r = p.rgb;
  if (r && r.enabled && r.r && r.g && r.b) {
    const keys = [r.r, r.g, r.b].map((n) => (bandByName(p.fileInfo, n) || {}).match_key);
    return keys.every(Boolean) ? "rgb:" + keys.join(",") : null;
  }
  const b = bandByName(p.fileInfo, p.band);
  return b && b.match_key ? b.match_key : null;
}

export function createState() {
  return {
    panes: Array.from({ length: MAX_PANES }, (_, i) => createPane(i + 1)),
    layout: 1,
    sync: true,
    linkBands: true,
    lockStretch: false,
    focusedPane: 1,
    viewports: {},       // space -> {cx, cy, mpp} (shared when sync is on)
    paneViews: {},       // paneId -> {cx, cy, mpp} (own view when not synced)
  };
}

export function visiblePanes(state) {
  return state.panes.slice(0, state.layout);
}

export function paneById(state, id) {
  return state.panes.find((p) => p.id === id) || null;
}

export function paneSpace(pane) {
  return pane && pane.fileInfo && pane.fileInfo.grid ? pane.fileInfo.grid.space : null;
}

/** Visible panes with a file in `space` (optionally excluding one pane id). */
export function panesInSpace(state, space, exceptId = null) {
  if (!space) return [];
  return visiblePanes(state).filter((p) => p.id !== exceptId && paneSpace(p) === space);
}

/** Find the band of `fileInfo` by exact name. */
export function bandByName(fileInfo, name) {
  if (!fileInfo || !name) return null;
  return fileInfo.bands.find((b) => b.name === name) || null;
}

/** Find the band of `fileInfo` with a given match_key (first match). */
export function bandByMatchKey(fileInfo, matchKey) {
  if (!fileInfo || !matchKey) return null;
  return fileInfo.bands.find((b) => b.match_key === matchKey) || null;
}

/** Band to show when a file is opened: requested name, else default_band, else first. */
export function initialBand(fileInfo, requested) {
  return (requested && bandByName(fileInfo, requested)) ||
    bandByName(fileInfo, fileInfo.default_band) ||
    (fileInfo.bands[0] || null);
}

/** Group bands by `group` preserving first-seen order -> [[group, [bands]], ...]. */
export function groupBands(bands) {
  const groups = new Map();
  for (const b of bands || []) {
    const g = b.group || "other";
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(b);
  }
  return [...groups.entries()];
}

/** Label for a band option: name, wavelength nm, units. */
export function bandLabel(b) {
  let s = b.name;
  if (b.wavelength != null && Number.isFinite(b.wavelength)) s += ` (${Math.round(b.wavelength)} nm)`;
  if (b.units && b.units !== "1" && b.units !== "") s += ` [${b.units}]`;
  return s;
}

// -- URL hash ----------------------------------------------------------------
// #layout=2&p1=<fileId>:<band>&p2=<fileId>:rgb(<r>,<g>,<b>)&sync=1&link=1&lock=0

export function serializeHash(state) {
  const q = new URLSearchParams();
  q.set("layout", String(state.layout));
  for (const p of state.panes) {
    if (!p.fileId) continue;
    const rgb = p.rgb && p.rgb.enabled && p.rgb.r && p.rgb.g && p.rgb.b ? `rgb(${p.rgb.r},${p.rgb.g},${p.rgb.b})` : null;
    q.set(`p${p.id}`, rgb ? `${p.fileId}:${rgb}` : p.band ? `${p.fileId}:${p.band}` : p.fileId);
    if (rgb && p.rgb.standard) q.set(`m${p.id}`, p.rgb.standard);
    if (rgb && p.rgb.overlay) q.set(`o${p.id}`, "1");
    if (rgb && p.rgb.flagged) q.set(`f${p.id}`, "1");
    if (rgb && p.rgb.standard && normExposure(p.rgb.exposure)) q.set(`e${p.id}`, String(normExposure(p.rgb.exposure)));
    if (!adjustIsIdentity(p.adjust)) { const a = normAdjust(p.adjust); q.set(`a${p.id}`, `${a.brightness},${a.contrast}`); }
  }
  q.set("sync", state.sync ? "1" : "0");
  q.set("link", state.linkBands ? "1" : "0");
  q.set("lock", state.lockStretch ? "1" : "0");
  return "#" + q.toString();
}

/** Parse a hash into {layout, sync, linkBands, lockStretch, panes:{1:{fileId, band, rgb}}}; tolerant of junk.
 *  `rgb` is [r, g, b] band names for a `rgb(r,g,b)` band field (then `band` is null), else undefined. */
export function parseHash(hash) {
  const out = { layout: null, sync: null, linkBands: null, lockStretch: null, panes: {} };
  const text = (hash || "").replace(/^#/, "");
  if (!text) return out;
  let q;
  try { q = new URLSearchParams(text); } catch { return out; }
  const layout = parseInt(q.get("layout") || "", 10);
  if (layout >= 1 && layout <= MAX_PANES) out.layout = layout;
  const flag = (k) => (q.has(k) ? q.get(k) !== "0" : null);
  out.sync = flag("sync");
  out.linkBands = flag("link");
  out.lockStretch = flag("lock");
  for (let i = 1; i <= MAX_PANES; i++) {
    const v = q.get(`p${i}`);
    if (!v) continue;
    const idx = v.indexOf(":");
    const fileId = idx < 0 ? v : v.slice(0, idx);
    let band = idx < 0 ? null : v.slice(idx + 1) || null;
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(fileId)) continue;
    // brightness / contrast `a<i>=<b>,<c>`: present only when adjusted
    const av = q.has(`a${i}`) ? q.get(`a${i}`).split(",") : null;
    const adj = av ? { adjust: normAdjust({ brightness: av[0], contrast: av[1] }) } : {};
    const m = band && /^rgb\((.*)\)$/.exec(band);
    if (m) {
      const parts = m[1].split(",").map((s) => s.trim());
      band = null;
      if (parts.length === 3 && parts.every(Boolean)) {
        const std = q.get(`m${i}`);
        out.panes[i] = { fileId, band, rgb: parts, standard: std && STD_NAME_RE.test(std) ? std : null, overlay: q.get(`o${i}`) === "1",
          exposure: normExposure(q.get(`e${i}`)), ...(q.get(`f${i}`) === "1" ? { flagged: true } : {}), ...adj };
        continue;
      }
    }
    out.panes[i] = { fileId, band, ...adj };
  }
  return out;
}

/** Apply the global flags parsed from a hash to a state (panes are opened by the app). */
export function applyHashFlags(state, parsed) {
  if (parsed.layout) state.layout = parsed.layout;
  if (parsed.sync != null) state.sync = parsed.sync;
  if (parsed.linkBands != null) state.linkBands = parsed.linkBands;
  if (parsed.lockStretch != null) state.lockStretch = parsed.lockStretch;
  return state;
}

// -- workspaces ------------------------------------------------------------------
// A saved workspace is everything needed to reopen the viewer as it was left:
// layout, toggles, focused pane, the views, and per visible pane its file (id
// and path, so it reopens even if the file is outside the catalog roots), band
// or composite, colormap, flag bit, stretch (incl. per-channel ranges) and
// diff pairing. Stored by the server as JSON; parseWorkspace is the only reader
// and drops or defaults anything malformed.

export const WORKSPACE_VERSION = 1;

const finite = (v) => typeof v === "number" && Number.isFinite(v);
const cloneView = (v) => (v && finite(v.cx) && finite(v.cy) && finite(v.mpp) && v.mpp > 0 ? { cx: v.cx, cy: v.cy, mpp: v.mpp } : null);
const cloneRangesOrNull = (rs) => {
  if (!rs || typeof rs !== "object") return null;
  const out = {};
  for (const ch of ["r", "g", "b"]) {
    const r = rs[ch];
    if (!Array.isArray(r) || r.length !== 2 || !finite(r[0]) || !finite(r[1]) || !(r[1] > r[0])) return null;
    out[ch] = [r[0], r[1]];
  }
  return out;
};

/** The workspace of `state` (visible panes with a file only). */
export function serializeWorkspace(state) {
  const panes = visiblePanes(state).filter((p) => p.fileId).map((p) => ({
    id: p.id,
    fileId: p.fileId,
    path: (p.fileInfo && p.fileInfo.path) || (p.entry && p.entry.path) || null,
    name: (p.fileInfo && p.fileInfo.name) || (p.entry && p.entry.name) || null,
    band: p.band,
    cmap: p.cmap,
    bit: p.bit,
    rgb: {
      enabled: !!p.rgb.enabled, r: p.rgb.r, g: p.rgb.g, b: p.rgb.b, shared: !!p.rgb.shared, gamma: p.rgb.gamma,
      standard: p.rgb.standard || null, overlay: !!p.rgb.overlay, exposure: normExposure(p.rgb.exposure),
      flagged: !!p.rgb.flagged,
    },
    stretch: { vmin: p.stretch.vmin, vmax: p.stretch.vmax, ranges: cloneRangesOrNull(p.stretch.ranges), scale: p.stretch.scale },
    diff: p.diff.enabled ? { paneId: p.diff.paneId, vmax: p.diff.vmax } : null,
    adjust: normAdjust(p.adjust),
  }));
  const ids = new Set(panes.map((p) => p.id));
  const spaces = new Set(visiblePanes(state).filter((p) => p.fileId).map(paneSpace).filter(Boolean));
  const viewports = {}, paneViews = {};
  for (const [s, v] of Object.entries(state.viewports || {})) if (spaces.has(s) && cloneView(v)) viewports[s] = cloneView(v);
  for (const [id, v] of Object.entries(state.paneViews || {})) if (ids.has(Number(id)) && cloneView(v)) paneViews[id] = cloneView(v);
  return {
    version: WORKSPACE_VERSION,
    layout: state.layout, sync: !!state.sync, linkBands: !!state.linkBands, lockStretch: !!state.lockStretch,
    focusedPane: state.focusedPane, panes, viewports, paneViews,
  };
}

/** A normalised workspace from stored JSON; throws an Error with a readable message when it is unusable. */
export function parseWorkspace(obj) {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) throw new Error("not a workspace (expected a JSON object)");
  if (obj.version != null && obj.version > WORKSPACE_VERSION) throw new Error(`workspace version ${obj.version} is newer than this viewer (${WORKSPACE_VERSION}); update the viewer`);
  const bool = (v, d) => (typeof v === "boolean" ? v : d);
  const str = (v) => (typeof v === "string" && v ? v : null);
  const paneId = (v) => (Number.isInteger(v) && v >= 1 && v <= MAX_PANES ? v : null);
  const panes = [];
  const seen = new Set();
  for (const sp of Array.isArray(obj.panes) ? obj.panes : []) {
    if (!sp || typeof sp !== "object") continue;
    const id = paneId(sp.id);
    if (!id || seen.has(id) || typeof sp.fileId !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(sp.fileId)) continue;
    seen.add(id);
    const rgb = sp.rgb && typeof sp.rgb === "object" ? sp.rgb : {};
    const st = sp.stretch && typeof sp.stretch === "object" ? sp.stretch : {};
    let vmin = finite(st.vmin) ? st.vmin : null, vmax = finite(st.vmax) ? st.vmax : null;
    if (vmin == null || vmax == null || !(vmax > vmin)) vmin = vmax = null;
    const diff = sp.diff && typeof sp.diff === "object" && paneId(sp.diff.paneId) && sp.diff.paneId !== id
      ? { paneId: sp.diff.paneId, vmax: finite(sp.diff.vmax) && sp.diff.vmax > 0 ? sp.diff.vmax : null } : null;
    panes.push({
      id, fileId: sp.fileId, path: str(sp.path), name: str(sp.name), band: str(sp.band),
      cmap: str(sp.cmap), bit: Number.isInteger(sp.bit) && sp.bit >= 0 ? sp.bit : null,
      rgb: {
        enabled: bool(rgb.enabled, false), r: str(rgb.r), g: str(rgb.g), b: str(rgb.b),
        shared: bool(rgb.shared, false), gamma: finite(rgb.gamma) && rgb.gamma > 0 ? rgb.gamma : 1,
        standard: typeof rgb.standard === "string" && STD_NAME_RE.test(rgb.standard) ? rgb.standard : null,
        overlay: bool(rgb.overlay, false),
        exposure: normExposure(rgb.exposure),
        flagged: bool(rgb.flagged, false),
      },
      stretch: { vmin, vmax, ranges: cloneRangesOrNull(st.ranges), scale: st.scale === "log" ? "log" : "linear" },
      diff,
      adjust: normAdjust(sp.adjust),
    });
  }
  panes.sort((a, b) => a.id - b.id);
  const maxId = panes.reduce((m, p) => Math.max(m, p.id), 1);
  let layout = Number.isInteger(obj.layout) && obj.layout >= 1 && obj.layout <= MAX_PANES ? obj.layout : maxId;
  layout = Math.max(layout, maxId);
  const viewports = {}, paneViews = {};
  for (const [s, v] of Object.entries(obj.viewports && typeof obj.viewports === "object" ? obj.viewports : {})) if (cloneView(v)) viewports[s] = cloneView(v);
  for (const [id, v] of Object.entries(obj.paneViews && typeof obj.paneViews === "object" ? obj.paneViews : {})) if (paneId(Number(id)) && cloneView(v)) paneViews[Number(id)] = cloneView(v);
  const focused = paneId(obj.focusedPane);
  return {
    version: WORKSPACE_VERSION, layout,
    sync: bool(obj.sync, true), linkBands: bool(obj.linkBands, true), lockStretch: bool(obj.lockStretch, false),
    focusedPane: focused && focused <= layout ? focused : 1,
    panes, viewports, paneViews,
  };
}
