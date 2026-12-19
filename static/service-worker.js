/* Rwanda Healthcare Locator service worker.
 *
 * Served from the site root (see the /service-worker.js route in app.py)
 * so it controls the whole app. Strategy:
 *   - Page navigations: network first. The page shows the load-balanced
 *     "Served by" badge, so the HTML must never be served from cache while
 *     online. Offline, the last saved copy of the page is shown.
 *   - /api/* requests: network only. Facility and health data must be live;
 *     nothing from the API is cached.
 *   - Static files: stale-while-revalidate, so the app opens instantly.
 */

const CACHE_VERSION = "rhl-v1";
const SHELL_CACHE = CACHE_VERSION + "-shell";
const RUNTIME_CACHE = CACHE_VERSION + "-runtime";

const SHELL_ASSETS = [
  "/",
  "/static/style.css",
  "/static/app.js",
  "/static/pwa.js",
  "/static/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png"
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(SHELL_CACHE).then(function (cache) {
      // Add each file separately so one missing file does not block install.
      return Promise.all(SHELL_ASSETS.map(function (url) {
        return cache.add(url).catch(function () { /* skip */ });
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (key) {
        if (key !== SHELL_CACHE && key !== RUNTIME_CACHE) {
          return caches.delete(key);
        }
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("message", function (event) {
  if (event.data === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("fetch", function (event) {
  const request = event.request;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Live data is never cached.
  if (url.pathname.startsWith("/api/")) return;

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(function () {
        return caches.match("/").then(function (cached) {
          return cached || new Response(
            "<h1>You are offline</h1><p>Reconnect to load the latest facilities.</p>",
            { headers: { "Content-Type": "text/html; charset=utf-8" } }
          );
        });
      })
    );
    return;
  }

  event.respondWith(
    caches.open(RUNTIME_CACHE).then(function (cache) {
      return cache.match(request).then(function (cached) {
        const network = fetch(request).then(function (response) {
          if (response && response.ok) {
            cache.put(request, response.clone());
          }
          return response;
        }).catch(function () { return cached; });
        return cached || network;
      });
    })
  );
});
