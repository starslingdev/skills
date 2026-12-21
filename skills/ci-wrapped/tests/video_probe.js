// node video_probe.js <page.html>: steps the page's ?video=1 mode frame by frame (30 fps), with a
// screenshot each frame as a recording would, and prints one JSON line per frame:
// the screen shown and every count-up's text. Used by test_wrapped_stats.py.
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 864, height: 1080 }, deviceScaleFactor: 1.25 });
  await p.goto('file://' + process.argv[2] + '?video=1');
  await p.evaluate(() => document.fonts.ready);
  const api = await p.evaluate(() => !!(window.ciWrappedVideo && window.ciWrappedVideo.seconds));
  if (!api) { console.log(JSON.stringify({ error: 'no window.ciWrappedVideo' })); await b.close(); return; }
  const secs = await p.evaluate(() => window.ciWrappedVideo.seconds);
  await p.waitForTimeout(300); // nothing may move before the first step, however long a recording waits
  const moved = await p.evaluate(() => document.getAnimations().filter(a => a.playState !== 'paused' || a.currentTime > 0).length);
  console.log(JSON.stringify({ seconds: secs, moved }));
  const frames = Math.round(secs * 30);
  for (let n = 0; n < frames; n++) {
    const s = await p.evaluate(() => {
      const sc = document.querySelector('.scr.in');
      return { key: sc && sc.getAttribute('data-key'),
        cu: [...(sc ? sc.querySelectorAll('.cu[data-n]') : [])].map(e => [e.textContent, e.getAttribute('data-keep') && e.getAttribute('data-keep').replace(/<[^>]+>/g, '')]) };
    });
    console.log(JSON.stringify(s));
    await p.waitForTimeout(25); // a recording's screenshot takes real time; the video must not care
    await p.evaluate(() => window.ciWrappedVideo.step(1000 / 30));
  }
  await b.close();
})();
