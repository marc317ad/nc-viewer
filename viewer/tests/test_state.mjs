// node --test viewer/tests/test_state.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  createState, serializeHash, parseHash,
  RGB_PRESETS, resolveRgbPreset, rgbPresetOf, defaultRgb, mapRgbByMatchKey, spectralFamilies, stretchLockKey, createPane,
  serializeWorkspace, parseWorkspace, WORKSPACE_VERSION,
  standardsFor, activeStandard, standardChannelText, standardSummary,
  normAdjust, adjustIsIdentity, adjustFilter, adjustText, ADJUST_MIN, ADJUST_MAX,
  normExposure, exposureText,
} from "../static/state.js";

const band = (name, wl, fam = "Rrs", kind = "float") => ({
  name, kind, wavelength: wl, match_key: wl ? `${fam}@${wl}` : name,
  group: kind === "float" ? "Reflectance" : "Flags",
});
const dsf = { id: "a", bands: [
  band("Rrs_B02", 492), band("Rrs_B03", 560), band("Rrs_B04", 665), band("Rrs_B8A", 865), band("Rrs_B12", 2202),
  band("pixel_status", null, null, "status"),
] };
const c2r = { id: "b", bands: [
  band("rrs_B2", 492), band("rrs_B3", 560), band("rrs_B4", 665), band("rrs_B8", 833),
  band("rhown_B4", 665, "rhow"), band("rhown_B3", 560, "rhow"), band("rhown_B2", 492, "rhow"),
  band("conc_chl", null),
] };

test("presets resolve within one spectral family with fallbacks", () => {
  assert.deepEqual(resolveRgbPreset(dsf, "true"), ["Rrs_B04", "Rrs_B03", "Rrs_B02"]);
  assert.deepEqual(resolveRgbPreset(dsf, "nir"), ["Rrs_B8A", "Rrs_B04", "Rrs_B03"]);
  assert.deepEqual(resolveRgbPreset(dsf, "swir"), ["Rrs_B12", "Rrs_B8A", "Rrs_B04"]);
  assert.equal(resolveRgbPreset(dsf, "rededge"), null);
  assert.deepEqual(resolveRgbPreset(c2r, "nir"), ["rrs_B8", "rrs_B4", "rrs_B3"]);   // 833 fallback
  assert.equal(resolveRgbPreset(c2r, "swir"), null);
  assert.equal(resolveRgbPreset(dsf, "nope"), null);
  assert.equal(resolveRgbPreset(null, "true"), null);
});

test("the preferred band's family wins; families are listed in rank order", () => {
  assert.deepEqual(spectralFamilies(c2r, "rhown_B4").slice(0, 2), ["rhow", "Rrs"]);
  assert.deepEqual(resolveRgbPreset(c2r, "true", "rhown_B4"), ["rhown_B4", "rhown_B3", "rhown_B2"]);
  assert.deepEqual(resolveRgbPreset(c2r, "true"), ["rrs_B4", "rrs_B3", "rrs_B2"]);
});

test("rgbPresetOf recognises a preset's channels and reports custom otherwise", () => {
  assert.equal(rgbPresetOf(dsf, ["Rrs_B04", "Rrs_B03", "Rrs_B02"]), "true");
  assert.equal(rgbPresetOf(dsf, ["Rrs_B8A", "Rrs_B04", "Rrs_B03"]), "nir");
  assert.equal(rgbPresetOf(dsf, ["Rrs_B03", "Rrs_B04", "Rrs_B02"]), "custom");
  assert.equal(rgbPresetOf(dsf, null), "custom");
  assert.ok(RGB_PRESETS.every((p) => p.channels.length === 3));
});

test("defaultRgb takes the first preset that resolves, else three float bands, else null", () => {
  assert.deepEqual(defaultRgb(dsf), ["Rrs_B04", "Rrs_B03", "Rrs_B02"]);
  const odd = { bands: [band("a", null), band("b", null), band("c", null), band("f", null, null, "flags")] };
  assert.deepEqual(defaultRgb(odd), ["c", "b", "a"]);
  assert.equal(defaultRgb({ bands: [band("a", null), band("b", null)] }), null);
});

test("mapRgbByMatchKey carries a composite to another product by wavelength", () => {
  assert.deepEqual(mapRgbByMatchKey(dsf, ["Rrs_B04", "Rrs_B03", "Rrs_B02"], c2r), ["rrs_B4", "rrs_B3", "rrs_B2"]);
  assert.equal(mapRgbByMatchKey(dsf, ["Rrs_B12", "Rrs_B8A", "Rrs_B04"], c2r), null);
  assert.equal(mapRgbByMatchKey(dsf, ["Rrs_B04"], c2r), null);
});

test("hash round-trips single bands and rgb composites", () => {
  const s = createState();
  s.layout = 2;
  Object.assign(s.panes[0], { fileId: "abc123", band: "Rrs_B03" });
  Object.assign(s.panes[1], { fileId: "def456", band: "rrs_B3", rgb: { enabled: true, r: "rrs_B4", g: "rrs_B3", b: "rrs_B2", shared: false, gamma: 1 } });
  const h = serializeHash(s);
  const p = parseHash(h);
  assert.equal(p.layout, 2);
  assert.deepEqual(p.panes[1], { fileId: "abc123", band: "Rrs_B03" });
  assert.deepEqual(p.panes[2], { fileId: "def456", band: null, rgb: ["rrs_B4", "rrs_B3", "rrs_B2"], standard: null, overlay: false, exposure: 0 });
  // an rgb pane that is switched off serialises its single band again
  s.panes[1].rgb.enabled = false;
  assert.deepEqual(parseHash(serializeHash(s)).panes[2], { fileId: "def456", band: "rrs_B3" });
});

test("parseHash tolerates malformed rgb fields", () => {
  assert.deepEqual(parseHash("#p1=abc:rgb(a,b)").panes[1], { fileId: "abc", band: null });
  assert.deepEqual(parseHash("#p1=abc:rgb()").panes[1], { fileId: "abc", band: null });
  assert.deepEqual(parseHash("#p1=abc:rgb(a,,c)").panes[1], { fileId: "abc", band: null });
  assert.equal(parseHash("#p1=bad%20id:rgb(a,b,c)").panes[1], undefined);
  assert.deepEqual(parseHash("#p1=abc:plain").panes[1], { fileId: "abc", band: "plain" });
});

test("stretchLockKey groups panes by nominal wavelength across products", () => {
  const pane = (fileInfo, extra = {}) => Object.assign(createPane(1), { fileInfo, band: null }, extra);
  // single band: its match_key, so Rrs_B03 (DSF) and rrs_B3 (C2RCC) lock together
  assert.equal(stretchLockKey(pane(dsf, { band: "Rrs_B03" })), "Rrs@560");
  assert.equal(stretchLockKey(pane(c2r, { band: "rrs_B3" })), "Rrs@560");
  // composite: the three channels' keys, in R/G/B order
  const rgb = (fi, names) => pane(fi, { band: names[0], rgb: { enabled: true, r: names[0], g: names[1], b: names[2], shared: false, gamma: 1 } });
  const kd = stretchLockKey(rgb(dsf, ["Rrs_B04", "Rrs_B03", "Rrs_B02"]));
  assert.equal(kd, "rgb:Rrs@665,Rrs@560,Rrs@492");
  assert.equal(stretchLockKey(rgb(c2r, ["rrs_B4", "rrs_B3", "rrs_B2"])), kd);
  assert.notEqual(stretchLockKey(rgb(dsf, ["Rrs_B02", "Rrs_B03", "Rrs_B04"])), kd);
  // a composite is not in the group of its red channel shown alone
  assert.notEqual(kd, stretchLockKey(pane(dsf, { band: "Rrs_B04" })));
  // no group: empty pane, diff mode, unknown band
  assert.equal(stretchLockKey(createPane(1)), null);
  assert.equal(stretchLockKey(pane(dsf, { band: "Rrs_B03", diff: { enabled: true, paneId: 2 } })), null);
  assert.equal(stretchLockKey(pane(dsf, { band: "nope" })), null);
});

test("a workspace round-trips everything a pane shows", () => {
  const s = createState();
  s.layout = 3; s.sync = true; s.linkBands = false; s.lockStretch = true; s.focusedPane = 2;
  const grid = { space: "EPSG:32617" };
  Object.assign(s.panes[0], { fileId: "aaa111", fileInfo: { ...dsf, path: "X:/a.nc", name: "a.nc", grid }, band: "Rrs_B04", cmap: "gray" });
  s.panes[0].rgb = { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1.5 };
  s.panes[0].stretch = { mode: "manual", vmin: null, vmax: null, ranges: { r: [0.001, 0.02], g: [0.002, 0.03], b: [0.003, 0.025] }, scale: "log" };
  Object.assign(s.panes[1], { fileId: "bbb222", fileInfo: { ...dsf, path: "X:/b.nc", name: "b.nc", grid }, band: "Rrs_B03" });
  s.panes[1].stretch = { mode: "manual", vmin: 0, vmax: 0.025, ranges: null, scale: "linear" };
  Object.assign(s.panes[2], { fileId: "ccc333", fileInfo: { ...dsf, path: "X:/c.nc", name: "c.nc", grid }, band: "Rrs_B03" });
  s.panes[2].diff = { enabled: true, paneId: 2, fileId: "bbb222", band: "Rrs_B03", vmax: 0.004 };
  // pane 4 is outside the layout: not saved
  Object.assign(s.panes[3], { fileId: "ddd444", fileInfo: { ...dsf, path: "X:/d.nc", name: "d.nc", grid: { space: "pixel" } }, band: "Rrs_B03" });
  s.viewports = { "EPSG:32617": { cx: 530000, cy: 3150000, mpp: 25 }, pixel: { cx: 1, cy: 1, mpp: 1 } };
  const ws = serializeWorkspace(s);
  assert.equal(ws.version, WORKSPACE_VERSION);
  assert.deepEqual(ws.panes.map((p) => p.id), [1, 2, 3]);
  assert.deepEqual(Object.keys(ws.viewports), ["EPSG:32617"]);
  assert.equal(ws.panes[0].path, "X:/a.nc");
  // JSON round trip through the server is lossless
  const back = parseWorkspace(JSON.parse(JSON.stringify(ws)));
  assert.deepEqual(back, ws);
  assert.deepEqual(back.panes[0].stretch.ranges, { r: [0.001, 0.02], g: [0.002, 0.03], b: [0.003, 0.025] });
  assert.deepEqual(back.panes[2].diff, { paneId: 2, vmax: 0.004 });
  // saving does not alias the live state
  ws.panes[0].stretch.ranges.r[0] = 99;
  assert.equal(s.panes[0].stretch.ranges.r[0], 0.001);
});

test("parseWorkspace drops or defaults malformed parts", () => {
  assert.throws(() => parseWorkspace(null), /not a workspace/);
  assert.throws(() => parseWorkspace([]), /not a workspace/);
  assert.throws(() => parseWorkspace({ version: 99 }), /newer than this viewer/);
  const w = parseWorkspace({
    layout: 1, focusedPane: 4, sync: "yes",
    panes: [
      { id: 3, fileId: "ok1", band: "B", stretch: { vmin: 0.5, vmax: 0.1, scale: "weird", ranges: { r: [0, 1], g: [1, 0], b: [0, 1] } },
        rgb: { gamma: -2 }, diff: { paneId: 3 }, bit: 1.5 },
      { id: 3, fileId: "dup" },             // duplicate pane id
      { id: 7, fileId: "x" },               // no such pane
      { id: 1, fileId: "../etc" },          // not an id
      "junk",
    ],
    viewports: { s: { cx: 1, cy: 2, mpp: 0 }, t: { cx: 1, cy: 2, mpp: 3 } },
    paneViews: { 9: { cx: 1, cy: 2, mpp: 3 }, 3: { cx: 4, cy: 5, mpp: 6 } },
  });
  assert.equal(w.panes.length, 1);
  const p = w.panes[0];
  assert.equal(w.layout, 3);                // grown to fit pane 3
  assert.equal(w.focusedPane, 1);           // 4 > layout
  assert.equal(w.sync, true);               // non-boolean -> default
  assert.deepEqual(p.stretch, { vmin: null, vmax: null, ranges: null, scale: "linear" });
  assert.equal(p.rgb.gamma, 1);
  assert.equal(p.diff, null);               // a pane cannot diff itself
  assert.equal(p.bit, null);
  assert.deepEqual(w.viewports, { t: { cx: 1, cy: 2, mpp: 3 } });
  assert.deepEqual(w.paneViews, { 3: { cx: 4, cy: 5, mpp: 6 } });
});

// -- fixed display standards -------------------------------------------------------
const stdA = {
  name: "s2tc-a", kind: "two_domain", label: "Standard A", channels: ["Rrs@665", "Rrs@560", "Rrs@492"],
  params: { lagoon: [[0, 0.015], [0, 0.022], [0, 0.013]], ocean: [[0, 0.016], [0, 0.027], [0, 0.022]] },
  source: { date: "2026-12-17" }, mask: "m.geojson",
};
const stdB = {
  name: "s2tc-b", kind: "curve", label: "Standard B", channels: ["Rrs@665", "Rrs@560", "Rrs@492"],
  params: { floor: [0.0157, 0.0115, 0.00265], vmax: [0.0186, 0.0325, 0.0289] }, source: { date: "2026-12-17" },
};
const stdNir = { name: "nir", kind: "curve", channels: ["Rrs@865", "Rrs@665", "Rrs@560"], params: { floor: [1, 1, 1], vmax: [2, 2, 2] } };

test("standardsFor matches a composite by its channels' match keys, in order", () => {
  const all = [stdA, stdB, stdNir];
  assert.deepEqual(standardsFor(dsf, ["Rrs_B04", "Rrs_B03", "Rrs_B02"], all).map((s) => s.name), ["s2tc-a", "s2tc-b"]);
  assert.deepEqual(standardsFor(dsf, ["Rrs_B02", "Rrs_B03", "Rrs_B04"], all), []);          // channel order matters
  assert.deepEqual(standardsFor(dsf, ["Rrs_B8A", "Rrs_B04", "Rrs_B03"], all).map((s) => s.name), ["nir"]);
  assert.deepEqual(standardsFor(c2r, ["rhown_B4", "rhown_B3", "rhown_B2"], all), []);      // another quantity
  assert.deepEqual(standardsFor(dsf, ["Rrs_B04", "nope", "Rrs_B02"], all), []);
  assert.deepEqual(standardsFor(null, ["a", "b", "c"], all), []);
});

test("activeStandard falls back to the per-scene stretch when the composite does not fit", () => {
  const p = createPane(1);
  p.fileInfo = dsf;
  p.rgb = { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1, standard: "s2tc-b", overlay: false };
  assert.equal(activeStandard(p, [stdA, stdB]).name, "s2tc-b");
  assert.equal(activeStandard(p, [stdA]), null);                  // unknown name
  p.rgb.r = "Rrs_B8A";
  assert.equal(activeStandard(p, [stdA, stdB]), null);            // channels no longer fit
  p.rgb.r = "Rrs_B04"; p.rgb.enabled = false;
  assert.equal(activeStandard(p, [stdA, stdB]), null);            // not a composite
  p.rgb.enabled = true; p.rgb.standard = null;
  assert.equal(activeStandard(p, [stdA, stdB]), null);            // per-scene
});

test("a fixed standard's numbers and its barrier-island caveat are shown", () => {
  assert.deepEqual(standardChannelText(stdA), ["lagoon 0…0.015 · ocean 0…0.016", "lagoon 0…0.022 · ocean 0…0.027", "lagoon 0…0.013 · ocean 0…0.022"]);
  assert.match(standardChannelText(stdB)[0], /^log k=0\.016 0…0\.019$/);
  assert.match(standardSummary(stdA), /Standard A · sample 2026-12-17 · scale differs across the barrier island/);
  assert.doesNotMatch(standardSummary(stdB), /barrier island/);
  assert.match(standardSummary(null), /per-scene/);
});

test("the display mode round-trips through the hash and a workspace", () => {
  const s = createState();
  s.layout = 2;
  Object.assign(s.panes[0], { fileId: "abc", fileInfo: dsf, band: "Rrs_B03",
    rgb: { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1, standard: "s2tc-a", overlay: true } });
  Object.assign(s.panes[1], { fileId: "def", fileInfo: dsf, band: "Rrs_B03",
    rgb: { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1, standard: null, overlay: false } });
  const p = parseHash(serializeHash(s));
  assert.equal(p.panes[1].standard, "s2tc-a"); assert.equal(p.panes[1].overlay, true);
  assert.equal(p.panes[2].standard, null); assert.equal(p.panes[2].overlay, false);
  const ws = parseWorkspace(JSON.parse(JSON.stringify(serializeWorkspace(s))));
  assert.equal(ws.panes[0].rgb.standard, "s2tc-a"); assert.equal(ws.panes[0].rgb.overlay, true);
  assert.equal(ws.panes[1].rgb.standard, null);
  // junk names are dropped, old workspaces without the fields default to per-scene
  assert.equal(parseHash("#p1=abc:rgb(a,b,c)&m1=../x").panes[1].standard, null);
  const old = parseWorkspace({ panes: [{ id: 1, fileId: "abc", rgb: { enabled: true, r: "a", g: "b", b: "c" } }] });
  assert.equal(old.panes[0].rgb.standard, null); assert.equal(old.panes[0].rgb.overlay, false);
  // a single-band pane never carries a mode in the hash
  s.panes[0].rgb.enabled = false;
  assert.ok(!/m1=|o1=/.test(serializeHash(s)));
});

test("brightness / contrast: clamped, in the hash and the workspace, identity is invisible", () => {
  assert.deepEqual(normAdjust(null), { brightness: 1, contrast: 1 });
  assert.deepEqual(normAdjust({ brightness: 9, contrast: "0.1" }), { brightness: ADJUST_MAX, contrast: ADJUST_MIN });
  assert.deepEqual(normAdjust({ brightness: "x", contrast: -2 }), { brightness: 1, contrast: 1 });
  assert.equal(normAdjust({ brightness: 1.23456 }).brightness, 1.23);
  assert.equal(adjustFilter({ brightness: 1, contrast: 1 }), "none");
  assert.equal(adjustFilter({ brightness: 1.2, contrast: 1.5 }), "brightness(1.2) contrast(1.5)");
  assert.equal(adjustText({ brightness: 1, contrast: 0.5 }), "contrast 0.50");
  assert.ok(adjustIsIdentity(createPane(1).adjust));
  const s = createState();
  s.layout = 2;
  Object.assign(s.panes[0], { fileId: "abc123", band: "Rrs_B03" });
  Object.assign(s.panes[1], { fileId: "def456", band: "Rrs_B03", adjust: { brightness: 1.5, contrast: 2 },
    rgb: { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1, standard: "s2tc-a", overlay: false } });
  const h = serializeHash(s);
  assert.ok(!/a1=/.test(h)); // no adjustment, nothing in the hash
  const p = parseHash(h);
  assert.equal(p.panes[1].adjust, undefined);
  assert.deepEqual(p.panes[2].adjust, { brightness: 1.5, contrast: 2 });
  assert.deepEqual(parseHash("#p1=abc:Rrs_B03&a1=7,junk").panes[1].adjust, { brightness: ADJUST_MAX, contrast: 1 });
  s.panes[0].adjust = { brightness: 0.8, contrast: 1 }; // a single band takes it too
  assert.deepEqual(parseHash(serializeHash(s)).panes[1].adjust, { brightness: 0.8, contrast: 1 });
  const ws = parseWorkspace(JSON.parse(JSON.stringify(serializeWorkspace(s))));
  assert.deepEqual(ws.panes.map((q) => q.adjust), [{ brightness: 0.8, contrast: 1 }, { brightness: 1.5, contrast: 2 }]);
  assert.deepEqual(parseWorkspace({ panes: [{ id: 1, fileId: "abc" }] }).panes[0].adjust, { brightness: 1, contrast: 1 });
});

test("a linear standard lists its range per channel", () => {
  const lin = { name: "s2tc-l", kind: "linear", label: "Standard L", channels: ["Rrs@665", "Rrs@560", "Rrs@492"],
    params: { range: [[0, 0.0128], [0, 0.0204], [0, 0.0161]] }, source: { date: "2026-12-17" } };
  assert.deepEqual(standardChannelText(lin), ["0…0.013", "0…0.020", "0…0.016"]);
  assert.equal(standardSummary(lin), "Standard L · sample 2026-12-17");
});

test("exposure: steps, label, scaled legend, hash and workspace; flagged toggle", () => {
  assert.equal(normExposure("-1.2"), -1);
  assert.equal(normExposure(-9), -3);
  assert.equal(normExposure("x"), 0);
  assert.equal(exposureText(0), "");
  assert.equal(exposureText(-1), "exposure -1 (range ×2)");
  assert.equal(exposureText(0.5), "exposure +0.5 (range ×0.707)");
  const lin = { kind: "linear", params: { range: [[0, 0.01], [0, 0.02], [0, 0.04]] } };
  assert.deepEqual(standardChannelText(lin, -1), ["0…0.020", "0…0.040", "0…0.080"]);
  const s = createState();
  Object.assign(s.panes[0], { fileId: "abc123", band: "Rrs_B03",
    rgb: { enabled: true, r: "Rrs_B04", g: "Rrs_B03", b: "Rrs_B02", shared: false, gamma: 1, standard: "s2tc-l", overlay: false, exposure: -1.5, flagged: true } });
  const h = serializeHash(s);
  assert.ok(/e1=-1.5/.test(h) && /f1=1/.test(h));
  const p = parseHash(h).panes[1];
  assert.equal(p.exposure, -1.5);
  assert.equal(p.flagged, true);
  const ws = parseWorkspace(JSON.parse(JSON.stringify(serializeWorkspace(s))));
  assert.equal(ws.panes[0].rgb.exposure, -1.5);
  assert.equal(ws.panes[0].rgb.flagged, true);
  s.panes[0].rgb.standard = null; // exposure belongs to a standard: not in the hash without one
  assert.ok(!/e1=/.test(serializeHash(s)));
});
