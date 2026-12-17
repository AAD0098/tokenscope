// Drive the harness in real Chromium (Playwright). usage: node drive.mjs PORT LABEL OUTJSON [revisitWaitS]
import { chromium } from 'playwright';
import { writeFileSync } from 'node:fs';
const [port, label, out, waitS = '35'] = process.argv.slice(2);
const url = `http://127.0.0.1:${port}/`;
const browser = await chromium.launch({ executablePath: process.env.TS_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe', args: ['--headless=new'] });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
await page.goto(url);
await page.waitForFunction(() => window.__ready === true);
const open = async (name) => {
  const r = await page.evaluate(() => window.openTab());
  await page.evaluate(() => window.closeTab());
  console.log(label, name, JSON.stringify({ any: Math.round(r.marks.any), first: Math.round(r.marks.first), complete: Math.round(r.marks.complete), maxFrameGap: r.maxFrameGap, longTaskMs: r.longTaskMs }));
  return { name, ...r };
};
const runs = [];
runs.push(await open('cold'));
await page.waitForTimeout(2000);
runs.push(await open('reopen_2s'));
await page.waitForTimeout(Number(waitS) * 1000);
runs.push(await open(`reopen_${waitS}s`));
await page.waitForTimeout(3000);
runs.push(await open('reopen_after_bg_refresh'));
// Refresh button on a mounted page: time until nothing is busy, and the worst frame gap meanwhile.
const refresh = await page.evaluate(() => new Promise((resolve) => {
  window.openTab().then(() => {
    const t0 = performance.now(); let maxGap = 0, last = t0, raf = true;
    const frame = (t) => { maxGap = Math.max(maxGap, t - last); last = t; if (raf) requestAnimationFrame(frame); };
    requestAnimationFrame(frame);
    window.clickRefresh();
    const iv = setInterval(() => { const pg = document.querySelector('.ts-page');
      if (pg && pg.getAttribute('aria-busy') === 'false' && performance.now() - t0 > 50) { clearInterval(iv); raf = false; resolve({ refresh_ms: Math.round(performance.now() - t0), maxFrameGap: Math.round(maxGap) }); } }, 5);
  });
}));
console.log(label, 'refresh', JSON.stringify(refresh));
runs.push({ name: 'refresh', ...refresh });
writeFileSync(out, JSON.stringify({ label, runs }, null, 1));
await browser.close();
