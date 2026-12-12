// PERFORMANCE AUDIT (T1025): lab browser metrics (FCP, LCP, CLS, TTFB, load, requests, transfer)
// against the LOCAL server (scripts/perf_audit/serve.py). Loopback only; no real data.
// usage: node measure_browser.js <cookie> > out.json
const { chromium } = require('playwright');
const BASE = 'http://127.0.0.1:8123';
const cookie = process.argv[2];
const T = { small: '11111111-1111-4111-8111-111111111111', large: '33333333-3333-4333-8333-333333333333' };
const PAGES = [['inbox', '/inbox'], ['catalogue', '/catalogue'], ['quotations', '/quotations'],
  ['enquiries', '/enquiries'], ['settings', '/settings'], ['bookings', '/bookings']];
const PROFILES = {
  'desktop-fast': { vp: { width: 1366, height: 800 }, net: null, cpu: 1 },
  'mobile-4g': { vp: { width: 390, height: 844 }, mobile: true, net: { latency: 150, down: 1.6e6 / 8, up: 750e3 / 8 }, cpu: 4 },
};
(async () => {
  const browser = await chromium.launch();
  const out = [];
  for (const [pname, p] of Object.entries(PROFILES)) {
    for (const [tname, tid] of Object.entries(T)) {
      for (const [label, path] of PAGES) {
        for (const visit of ['first', 'repeat']) {
          // first = fresh context (empty HTTP cache, no SW); repeat = same context, second load
          if (visit === 'first') {
            var ctx = await browser.newContext({ viewport: p.vp, isMobile: !!p.mobile, hasTouch: !!p.mobile, serviceWorkers: 'allow' });
            await ctx.addCookies([{ name: 'session', value: cookie, url: BASE }]);
          }
          const page = await ctx.newPage();
          const cdp = await ctx.newCDPSession(page);
          if (p.net) await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: p.net.latency, downloadThroughput: p.net.down, uploadThroughput: p.net.up });
          if (p.cpu > 1) await cdp.send('Emulation.setCPUThrottlingRate', { rate: p.cpu });
          let reqs = 0, bytes = 0;
          page.on('response', async r => { reqs++; try { const h = r.headers(); bytes += parseInt(h['content-length'] || '0', 10); } catch {} });
          await page.addInitScript(() => {
            window.__m = { lcp: 0, cls: 0 };
            new PerformanceObserver(l => { for (const e of l.getEntries()) window.__m.lcp = e.startTime; }).observe({ type: 'largest-contentful-paint', buffered: true });
            new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) window.__m.cls += e.value; }).observe({ type: 'layout-shift', buffered: true });
          });
          let res = null;
          try {
            await page.goto(`${BASE}/t/${tid}${path}`, { waitUntil: 'load', timeout: 60000 });
            await page.waitForTimeout(800);
            res = await page.evaluate(() => {
              const nav = performance.getEntriesByType('navigation')[0];
              const fcp = (performance.getEntriesByName('first-contentful-paint')[0] || {}).startTime || null;
              const res = performance.getEntriesByType('resource');
              return { ttfb: nav.responseStart, dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd, fcp, lcp: window.__m.lcp, cls: window.__m.cls,
                       html_transfer: nav.transferSize, html_decoded: nav.decodedBodySize,
                       res_count: res.length, res_transfer: res.reduce((a, r) => a + r.transferSize, 0),
                       dom_nodes: document.getElementsByTagName('*').length,
                       heap_mb: performance.memory ? +(performance.memory.usedJSHeapSize / 1048576).toFixed(1) : null };
            });
          } catch (e) { res = { error: String(e).slice(0, 120) }; }
          out.push({ profile: pname, tenant: tname, page: label, visit, ...res });
          await page.close();
        }
        await ctx.close();
      }
    }
  }
  await browser.close();
  console.log(JSON.stringify(out, null, 1));
})();
