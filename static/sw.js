const CACHE_NAME = 'gowild-v4';
const FONT_CACHE = 'gowild-fonts-v1';

// Shown when the app is opened with no signal, in place of the browser's error page. It goes
// on to the app by itself once there is a signal again.
const NO_SIGNAL_PAGE = `<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>GoWild Scanner</title><style>
body { margin: 0; min-height: 90vh; display: flex; flex-direction: column; align-items: center; justify-content: center;
       gap: 14px; font-family: system-ui, sans-serif; color: #1A2E22; background: #FAFCFB; text-align: center; padding: 0 24px; }
h1 { font-size: 24px; margin: 0; } p { margin: 0; color: #4A6353; }
button { background: #1B7A3D; color: #fff; border: 0; padding: 14px 28px; border-radius: 12px; font-size: 16px; font-weight: 700; }
</style></head><body><h1>No signal</h1><p>GoWild Scanner opens as soon as you are back online.</p>
<button onclick="location.reload()">Try again</button>
<script>addEventListener('online', () => location.reload());</script></body></html>`;

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.map(k => caches.delete(k)))
    ).then(() => self.skipWaiting())
  );
});

// Pages come from the network first (see fetch below), so an open page never needs to be
// reloaded from here. Doing that threw people back to the start in the middle of looking.
self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);

  if (url.pathname.startsWith('/api/scan')) return;

  if (url.origin.includes('fonts.googleapis.com') || url.origin.includes('fonts.gstatic.com')) {
    e.respondWith(
      caches.open(FONT_CACHE).then(cache =>
        cache.match(e.request).then(r =>
          r || fetch(e.request).then(res => {
            cache.put(e.request, res.clone());
            return res;
          })
        )
      )
    );
    return;
  }

  e.respondWith(
    fetch(e.request).catch(async () => (await caches.match(e.request)) || (e.request.mode === 'navigate'
      ? new Response(NO_SIGNAL_PAGE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } })
      : Response.error()))
  );
});
