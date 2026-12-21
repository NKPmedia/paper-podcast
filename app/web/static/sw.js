// Service worker of the installable app (served as /sw.js so it controls the whole site).
// - App shell: CSS and JS by versioned URL (?v=…) from the cache; icons from the cache, refreshed in the background.
// - After an update the new worker takes over at once and app.js reloads the open page once, so it does not
//   keep running with the previous version's CSS and JS.
// - Pages: always from the network; the last copy is kept for when you are offline.
// - Episodes saved for offline listening: played from the cache, with seeking (range requests).
// - Push: shows notifications and opens the right page when you tap one.
"use strict";

const VERSION = "__VERSION__";
const STATIC = `static-${VERSION}`;
const PAGES = "pages";  // kept across versions; emptied on logout
const AUDIO = "audio";  // episodes saved for offline listening; emptied on logout
// Pages load the static files as /static/<file>?v=<VERSION>, so the cache keys carry the version too.
const ASSETS = [
  "style.css", "app.js", "nodes.js", "graph.js",
  // the graph libraries (vendored, so the graph page also opens offline once visited)
  "vendor/cytoscape.min.js", "vendor/cytoscape-dagre.min.js",
].map((name) => `/static/${name}?v=${VERSION}`);
const SHELL = [...ASSETS, "/offline", "/icons/icon-192.png", "/icons/badge-96.png"];

self.addEventListener("install", (event) => {
  // cache: "reload" skips the browser's HTTP cache, which may still hold files of the previous version
  event.waitUntil(caches.open(STATIC)
    .then((cache) => cache.addAll(SHELL.map((url) => new Request(url, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith("static-") && name !== STATIC) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

const AUDIO_PATH = /^\/episodes\/[^/]+\/audio$/;
const PAGE_PATH = /^\/($|episodes\/[^/]+$|new$)/;

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (AUDIO_PATH.test(url.pathname) && !url.search) {
    event.respondWith(audio(request));
  } else if (url.pathname.startsWith("/static/")) {
    event.respondWith(staticFile(request));
  } else if (url.pathname.startsWith("/icons/")) {
    event.respondWith(staleWhileRevalidate(request));
  } else if (request.mode === "navigate") {
    event.respondWith(page(request, url));
  }
});

// A versioned file never changes: the exact URL from the cache, else from the network (and kept).
// Offline, an older version of the same file is better than nothing.
async function staticFile(request) {
  const cache = await caches.open(STATIC);
  const cached = await cache.match(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    if (response.ok && new URL(request.url).searchParams.has("v")) cache.put(request, response.clone());
    return response;
  } catch (error) {
    return (await cache.match(request, { ignoreSearch: true })) || Response.error();
  }
}

async function staleWhileRevalidate(request) {
  const cache = await caches.open(STATIC);
  const cached = await cache.match(request, { ignoreSearch: true });
  const fresh = fetch(request).then((response) => {
    if (response.ok) cache.put(request, response.clone());
    return response;
  }).catch(() => cached);
  return cached || fresh;
}

async function page(request, url) {
  try {
    const response = await fetch(request);
    if (response.ok && !response.redirected && PAGE_PATH.test(url.pathname) && !url.search) {
      const cache = await caches.open(PAGES);
      cache.put(url.pathname, response.clone());
    }
    return response;
  } catch (error) {
    const cached = await caches.match(url.pathname, { cacheName: PAGES });
    return cached || (await caches.match("/offline")) || Response.error();
  }
}

async function audio(request) {
  const cached = await caches.match(new URL(request.url).pathname, { cacheName: AUDIO });
  if (!cached) return fetch(request);
  const range = request.headers.get("range");
  if (!range) return cached;
  const blob = await cached.blob();
  const match = /bytes=(\d*)-(\d*)/.exec(range);
  let start = match && match[1] ? Number(match[1]) : 0;
  let end = match && match[2] ? Number(match[2]) : blob.size - 1;
  if (match && !match[1] && match[2]) { start = Math.max(0, blob.size - Number(match[2])); end = blob.size - 1; }
  end = Math.min(end, blob.size - 1);
  if (start > end) return new Response(null, { status: 416, headers: { "Content-Range": `bytes */${blob.size}` } });
  return new Response(blob.slice(start, end + 1), {
    status: 206,
    headers: {
      "Content-Type": cached.headers.get("Content-Type") || "audio/mpeg",
      "Content-Range": `bytes ${start}-${end}/${blob.size}`,
      "Content-Length": String(end - start + 1),
      "Accept-Ranges": "bytes",
    },
  });
}

self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { body: event.data && event.data.text() }; }
  event.waitUntil(self.registration.showNotification(data.title || "Paper Podcast", {
    body: data.body || "",
    tag: data.tag || undefined,
    renotify: Boolean(data.tag),
    icon: "/icons/icon-192.png",
    badge: "/icons/badge-96.png",
    data: { url: data.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if ("focus" in client) {
        await client.focus();
        if ("navigate" in client) return client.navigate(target);
        return undefined;
      }
    }
    return self.clients.openWindow(target);
  })());
});

self.addEventListener("message", (event) => {
  if (event.data === "logout") event.waitUntil(Promise.all([caches.delete(PAGES), caches.delete(AUDIO)]));
});
