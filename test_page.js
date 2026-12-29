// Page render self-test: runs the page script against a minimal DOM stub to verify APU and NVIDIA dGPU snapshots
// Usage: node test_page.js <snapshot.json> [nvidia|amd-dgpu]
const fs = require('fs');
const path = require('path');
const assert = require('node:assert/strict');

const html = fs.readFileSync(path.join(__dirname, 'pc-monitor-workbench.html'), 'utf8');
const m = html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
if (!m) { console.error('no script'); process.exit(1); }
const code = m[1];

const snap = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const mode = process.argv[3] || 'apu';
const localPage = process.argv[4] === 'local';
if (mode === 'nvidia') {
  Object.assign(snap.gpu, {
    name: 'NVIDIA GeForce RTX 4070', temp: 66, power: 123.5, powerSource: 'NVIDIA NVML',
    provider: 'nvidia', integrated: false, load: 55, memUsedMB: 2048, memTotalMB: 8192,
    fanRpm: null, fanPct: 42, clockMhz: 2610, memClockMhz: 10501, clockSource: 'NVIDIA NVML',
  });
  snap.power.gpu = 123.5;
  snap.power.total = (snap.power.cpu || 60) + 123.5;
  snap.fans = { cpu: 1250, cpuSource: 'Super I/O · Nuvoton NCT6793D', cpuChannel: 0, cpuNote: null, gpu: null };
} else if (mode === 'amd-dgpu') {
  Object.assign(snap.gpu, {
    name: 'AMD Radeon RX 7900 XTX', temp: 61, power: 245, powerSource: 'AMD ADL PMLog · ASIC_POWER',
    provider: 'amd', integrated: false, load: 33, memUsedMB: 1200, memTotalMB: null,
    fanRpm: 1420, fanPct: 38, clockMhz: 2400, memClockMhz: 2500, clockSource: 'AMD ADL PMLog',
  });
  snap.power.gpu = 245; snap.power.total = (snap.power.cpu || 60) + 245; snap.fans.gpu = 1420;
}

const elems = {};
function ctx2d() {
  const store = {};
  return new Proxy(store, {
    get(t, p) {
      if (p in t) return t[p];
      if (p === 'measureText') return () => ({ width: 24 });
      if (p === 'createLinearGradient' || p === 'createRadialGradient') return () => ({ addColorStop() {} });
      return () => {};
    },
    set(t, p, v) { t[p] = v; return true; },
  });
}
function makeEl(id) {
  const classes = new Set();
  const qs = {};
  const style = new Proxy({}, { get(t, p) { if (p === 'setProperty') return (k, v) => { t[k] = v; }; if (p === 'removeProperty') return () => {}; return t[p] || ''; }, set(t, p, v) { t[p] = v; return true; } });
  const base = {
    id, textContent: '', innerHTML: '', value: '', hidden: false, disabled: false, dataset: {},
    style, children: [], _classes: classes, _qs: qs,
    classList: {
      add(...c) { c.forEach(x => classes.add(x)); },
      remove(...c) { c.forEach(x => classes.delete(x)); },
      toggle(c, f) { if (f === undefined) { classes.has(c) ? classes.delete(c) : classes.add(c); } else if (f) classes.add(c); else classes.delete(c); return classes.has(c); },
      contains(c) { return classes.has(c); },
    },
    appendChild() {}, remove() {}, focus() {}, select() {}, blur() {}, click() {},
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, getAttribute() { return null; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 320, right: 800, bottom: 320 }; },
    getContext() { return ctx2d(); },
    querySelector(sel) { return qs[sel] || (qs[sel] = makeEl(id + ' ' + sel)); },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  return new Proxy(base, {
    get(t, p) {
      if (p in t) return t[p];
      if (['width', 'height', 'clientWidth', 'clientHeight', 'offsetWidth', 'offsetHeight'].includes(p)) return 800;
      return undefined;
    },
    set(t, p, v) { t[p] = v; return true; },
  });
}

global.document = {
  readyState: 'complete',
  getElementById(id) { return elems[id] || (elems[id] = makeEl(id)); },
  querySelector(sel) { const k = 'doc:' + sel; return elems[k] || (elems[k] = makeEl(k)); },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl('created:' + tag); },
  addEventListener() {},
  body: makeEl('body'),
  activeElement: null,
};
global.window = { addEventListener() {}, devicePixelRatio: 1, ResizeObserver: undefined, matchMedia: () => ({ matches: false, addEventListener() {} }) };
global.requestAnimationFrame = (cb) => setTimeout(() => cb(Date.now()), 0);
global.location = new URL(localPage ? 'http://127.0.0.1:188/' : 'http://192.0.2.1:188/');
const browserLocale = { apu: 'en-GB', nvidia: 'zh-Hant-HK', 'amd-dgpu': 'fr-FR' }[mode] || 'en-GB';
const browserDefault = { apu: 'en', nvidia: 'zh-Hant', 'amd-dgpu': 'zh-CN' }[mode] || 'en';
Object.defineProperty(global, 'navigator', { value: { language: browserLocale }, configurable: true });
global.document.documentElement = { lang: '' };
const storage = new Map();
global.localStorage = {
  getItem(key) { return storage.get(key) ?? null; },
  setItem(key, value) { storage.set(key, value); },
};
const timers = [];
global.setInterval = (callback) => timers.push(callback);
const langSeg = global.document.getElementById('langSeg');
let clickLanguage;
langSeg.addEventListener = (type, callback) => { if (type === 'click') clickLanguage = callback; };
let sharedLanguage = null;
let languageRequests = 0;
global.fetch = async (url, options) => {
  if (url !== '/api/language') return { ok: true, status: 200, json: async () => snap };
  languageRequests++;
  if (options?.method === 'POST') sharedLanguage = JSON.parse(options.body).lang;
  const lang = sharedLanguage;
  return { ok: true, status: 200, json: async () => ({ lang }) };
};

const errors = [];
process.on('uncaughtException', (e) => { errors.push(String(e && e.stack || e)); });

try {
  new Function(code)();
} catch (e) {
  console.log('SCRIPT_THROW', e && e.stack || e);
  process.exit(1);
}

async function checkLanguage() {
  assert.equal(document.documentElement.lang, browserDefault);
  assert.equal(storage.get('pcmon_lang'), browserDefault);
  const selected = browserDefault === 'en' ? 'zh-Hant' : 'en';
  clickLanguage({ target: { closest: () => ({ getAttribute: () => selected }) } });
  await new Promise(setImmediate);
  assert.equal(document.documentElement.lang, selected);
  if (localPage) {
    assert.equal(sharedLanguage, selected);
    assert.equal(storage.get('pcmon_lang'), browserDefault);
    sharedLanguage = 'zh-CN';
    timers[0]();
    await new Promise(setImmediate);
    assert.equal(document.documentElement.lang, 'zh-CN');
  } else {
    assert.equal(languageRequests, 0);
    assert.equal(storage.get('pcmon_lang'), selected);
  }
}

setTimeout(async () => {
  try {
    await checkLanguage();
  } catch (error) {
    errors.push(String(error.stack || error));
  }
  const pwr = elems['t-gpu-pwr'];
  const cool = elems['t-gpu-cool'];
  const model = elems['doc:#compBody tr[data-row="gpu"]'] && elems['doc:#compBody tr[data-row="gpu"]']._qs['.comp-model'];
  const ramModelEl = elems['doc:#compBody tr[data-row="ram"]'] && elems['doc:#compBody tr[data-row="ram"]']._qs['.comp-model'];
  const iface = elems['ifaceList'];
  const gpuRow = iface && /GPU 功耗<\/span><span class="iface-src"[^>]*>([^<]*)<\/span>/.exec(iface.innerHTML);
  const clkRow = iface && /GPU 频率<\/span><span class="iface-src"[^>]*>([^<]*)<\/span>/.exec(iface.innerHTML);
  const vramRow = iface && /显存频率<\/span><span class="iface-src"[^>]*>([^<]*)<\/span>/.exec(iface.innerHTML);
  const fanRow = iface && /CPU 风扇转速<\/span><span class="iface-src"[^>]*>([^<]*)<\/span>/.exec(iface.innerHTML);
  const memRow = iface && /内存频率<\/span><span class="iface-src"[^>]*>([^<]*)<\/span>/.exec(iface.innerHTML);
  const htmlStr = iface ? iface.innerHTML : '';
  console.log(JSON.stringify({
    mode,
    language: { localPage, browserDefault, current: document.documentElement.lang },
    errors,
    gpuPowerCell: pwr ? pwr.textContent : null,
    gpuPowerIsNA: pwr ? pwr.classList.contains('na') : null,
    gpuCoolCell: cool ? cool.textContent : null,
    gpuModel: model ? model.textContent : null,
    ramModel: ramModelEl ? ramModelEl.textContent : null,
    ifaceMemClockRow: memRow ? memRow[1] : null,
    kpiMemSubTitle: elems['kpiMemSub'] ? elems['kpiMemSub'].title : null,
    ifaceGpuPowerRow: gpuRow ? gpuRow[1] : null,
    ifaceHasApuNote: htmlStr.includes('核显（APU）不提供独立功耗'),
    ifaceHasNvml: htmlStr.includes('NVIDIA NVML'),
    adviceTitle: elems['adviceTitle'] ? elems['adviceTitle'].textContent : null,
    adviceDesc: elems['adviceDesc'] ? elems['adviceDesc'].textContent : null,
    ssdTempCell: elems['t-ssd-temp'] ? elems['t-ssd-temp'].textContent : null,
    ssdSub: elems['t-ssd-sub'] ? elems['t-ssd-sub'].textContent : null,
    ssdStat: elems['t-ssd-st'] ? elems['t-ssd-st'].textContent : null,
    ramSub: elems['t-ram-sub'] ? elems['t-ram-sub'].textContent : null,
    kpiMemSub: elems['kpiMemSub'] ? elems['kpiMemSub'].innerHTML : null,
    kpiCpuSub: elems['kpiCpuSub'] ? elems['kpiCpuSub'].innerHTML : null,
    kpiCpuSubTitle: elems['kpiCpuSub'] ? elems['kpiCpuSub'].title : null,
    kpiCpuFreq: elems['kpiCpuFreq'] ? elems['kpiCpuFreq'].innerHTML : null,
    kpiCpuFreqTitle: elems['kpiCpuFreq'] ? elems['kpiCpuFreq'].title : null,
    kpiDiskSub: elems['kpiDiskSub'] ? elems['kpiDiskSub'].innerHTML : null,
    kpiGpuSub: elems['kpiGpuSub'] ? elems['kpiGpuSub'].innerHTML : null,
    gpuSub: elems['t-gpu-sub'] ? elems['t-gpu-sub'].textContent : null,
    ifaceGpuClockRow: clkRow ? clkRow[1] : null,
    ifaceGpuMemClockRow: vramRow ? vramRow[1] : null,
    cpuCoolCell: elems['t-cpu-cool'] ? elems['t-cpu-cool'].textContent : null,
    ifaceFanRow: fanRow ? fanRow[1] : null,
    hasVrm: htmlStr.includes('VRM') || htmlStr.includes('t-vrm'),
    ifaceCount: (htmlStr.match(/iface-row /g) || []).length,
  }, null, 2));
  process.exit(errors.length ? 1 : 0);
}, 250);
