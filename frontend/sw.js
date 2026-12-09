// RayNews Service Worker
// Cache key includes VERSION + COMMIT_SHA — busted on every build
const CACHE = 'raynews-v{{VERSION}}-{{COMMIT_SHA}}';
const API_CACHE = 'raynews-api-v{{VERSION}}-{{COMMIT_SHA}}';
const BUILD_ID = '{{FULL_BUILD_VERSION}}';
const API_CACHE_MAX_ENTRIES = 96;
let apiCacheWriteQueue = Promise.resolve();

// Files to pre-cache on install
const PRECACHE = [
  '/',
  '/index.html',
  '/manifest.json',
  '/favicon.ico?v=3',
  '/favicon-32x32.png?v=3',
  '/favicon-16x16.png?v=3',
  '/apple-touch-icon.png?v=3',
  '/android-chrome-192x192.png?v=3',
  '/android-chrome-512x512.png?v=3',
  '/vendor/qrcode-generator-2.0.4.js',
];

function normalizedApiRequest(request) {
  const url = new URL(request.url);
  url.searchParams.delete('t');
  return new Request(url.toString(), {
    method: 'GET',
    headers: request.headers,
    mode: request.mode,
    credentials: request.credentials,
    redirect: request.redirect,
  });
}

function cacheApiResponse(event, cacheRequest, cloned) {
  const write = apiCacheWriteQueue.catch(() => {}).then(async () => {
    // Public APIs can report an application error with HTTP 200. Retain the
    // last readable snapshot if that happens during an upstream restart.
    const data = await cloned.clone().json();
    if (!data || data.error) {
      void cloned.body?.cancel();
      return;
    }
    const cache = await caches.open(API_CACHE);
    await cache.put(cacheRequest, cloned);
    const keys = await cache.keys();
    for (const key of keys.slice(0, Math.max(0, keys.length - API_CACHE_MAX_ENTRIES))) {
      await cache.delete(key);
    }
  });
  apiCacheWriteQueue = write;
  // Keep the worker alive until the response and its eviction are committed.
  const completion = write.catch(err => console.warn('SW: API cache write failed', err));
  try {
    event.waitUntil(completion);
  } catch {
    // A late response must still reach the page even if its cache write cannot
    // extend this worker's lifetime.
  }
}

// Marks a cached response served in place of a failed network request. Without
// this, a network failure at the wrong moment (e.g. iOS PWA foreground resume,
// before the network stack is back) is indistinguishable from a real 200 —
// callers like loadSince() would read it as "no new articles" and stay quiet
// instead of retrying. See index.html's isSwFallbackResponse() callers.
function withSwFallbackMarker(cached) {
  const headers = new Headers(cached.headers);
  headers.set('X-SW-Fallback', '1');
  return new Response(cached.body, {
    status: cached.status,
    statusText: cached.statusText,
    headers,
  });
}

// A request issued right after an iOS PWA resume can hang on a socket the OS
// froze — the promise neither resolves nor rejects until the connection is
// reaped, which can outlast the page's own 12s abort and leaves the app on a
// spinner with no way to recover but a manual refresh. Bound the wait so the
// cache fallback (or a clean failure the page can retry) happens promptly.
const NETWORK_TIMEOUT_MS = 8000;

function fetchWithTimeout(request, timeoutMs = NETWORK_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    const controller = new AbortController();
    const abort = () => controller.abort();
    request.signal?.addEventListener('abort', abort, {once: true});
    if (request.signal?.aborted) abort();
    const cleanup = () => {
      clearTimeout(timer);
      request.signal?.removeEventListener('abort', abort);
    };
    const timer = setTimeout(() => {
      const error = new Error('SW network timeout');
      error.name = 'SwNetworkTimeoutError';
      cleanup();
      reject(error);
      abort();
    }, timeoutMs);
    fetch(request, { signal: controller.signal }).then(
      response => { cleanup(); resolve(response); },
      error => { cleanup(); reject(error); },
    );
  });
}

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE).then(cache => {
      // Pre-cache app shell (ignore failures for optional assets)
      return Promise.allSettled(
        PRECACHE.map(url => cache.add(url).catch(() => {}))
      );
    })
  );
});

self.addEventListener('message', event => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    event.waitUntil(self.skipWaiting());
  } else if (event.data && event.data.type === 'GET_BUILD_ID' && event.ports[0]) {
    event.ports[0].postMessage({ buildId: BUILD_ID });
  }
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => {
      return Promise.all(
        keys.map(key => {
          // Remove old cache versions
          if (key !== CACHE && key !== API_CACHE) {
            return caches.delete(key);
          }
        })
      );
    }).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // External assets use the browser network path directly.
  if (url.origin !== self.location.origin || event.request.method !== 'GET') {
    return;
  }

  // ── AI endpoints: bypass SW to avoid timeout issues with long-running AI calls ──
  if (url.pathname.startsWith('/ai/')) {
    return;
  }

  // Auth/session mutations must always hit the network.
  if (url.pathname.startsWith('/auth/')) {
    return;
  }

  // Source categories are edited by administrators at runtime. Let the page
  // handle its own short-lived IndexedDB fallback instead of serving an old
  // API response as if it were fresh after a network timeout.
  if (url.pathname === '/api/sources' || url.pathname === '/sources/public') {
    return;
  }

  // Poll results depend on a live cursor. Cache storage is for readable snapshots.
  if (url.pathname === '/api/news/title-updates' ||
      (url.pathname === '/api/news' && url.searchParams.has('since'))) {
    event.respondWith(fetchWithTimeout(event.request));
    return;
  }

  // List, search and article detail use live data with an offline fallback.
  if (url.pathname.startsWith('/api/')) {
    const cacheRequest = normalizedApiRequest(event.request);
    event.respondWith(
      fetchWithTimeout(event.request).then(network => {
        if (network.status >= 500) throw new Error('News API unavailable');
        if (network.ok && network.headers.get('Content-Type')?.includes('application/json')) {
          const cloned = network.clone();
          cacheApiResponse(event, cacheRequest, cloned);
        }
        return network;
      }).catch(error => {
        return caches.open(API_CACHE).then(cache => cache.match(cacheRequest)).then(cached => {
          if (cached) return withSwFallbackMarker(cached);
          throw error;
        });
      })
    );
    return;
  }

  // ── Static assets: cache-first ──
  if (url.pathname.match(/\.(js|css|png|jpg|jpeg|gif|ico|svg|woff2?)$/)) {
    event.respondWith(
      caches.open(CACHE).then(cache => {
        return cache.match(event.request).then(cached => {
          return cached || fetch(event.request).then(network => {
            const cloned = network.clone();
            cache.put(event.request, cloned).catch(err => {
              console.warn('SW: asset cache.put failed', err);
            });
            return network;
          });
        });
      })
    );
    return;
  }

  // ── Navigation / HTML: network-first, fallback to cache ──
  if (event.request.mode === 'navigate' || url.pathname === '/' || url.pathname === '/index.html') {
    event.respondWith(
      fetchWithTimeout(event.request).then(network => {
        if (network.status >= 500) throw new Error('App shell unavailable');
        if (!network.ok || !network.headers.get('Content-Type')?.includes('text/html')) return network;
        const cloned = network.clone();
        return caches.open(CACHE).then(cache => {
          cache.put(event.request, cloned).catch(err => {
            console.warn('SW: nav cache.put failed', err);
          });
          return network;
        });
      }).catch(error => {
        return caches.match(event.request).then(cached => cached || caches.match('/index.html')).then(fallback => {
          if (fallback) return fallback;
          throw error;
        });
      })
    );
    return;
  }

  // ── Everything else: network-first ──
  event.respondWith(
    fetch(event.request).catch(error => caches.match(event.request).then(cached => {
      if (cached) return cached;
      throw error;
    }))
  );
});
