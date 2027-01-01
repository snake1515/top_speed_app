// Copia sin internet del catálogo. La página abre con lo guardado y se renueva por detrás.
const BASE = 'cat-base-v4', FOTOS = 'cat-fotos';
const ARCHIVOS = ['./', 'catalogo.css', 'buscar.js', 'imagen.js', 'catalogo.js', 'catalogo.json', 'logo.webp', 'sin-foto.svg', 'manifest.webmanifest',
  'barlow-400.woff2', 'barlow-600.woff2', 'barlow-condensed-700.woff2', 'icono-192.png'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(BASE).then(c => c.addAll(ARCHIVOS)));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== BASE && k !== FOTOS).map(k => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener('fetch', e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin) return;   // lo de la app va directo
  const esFoto = url.pathname.includes('/img/');                        // nombre con versión: no cambia
  e.respondWith((async () => {
    const c = await caches.open(esFoto ? FOTOS : BASE);
    const copia = await c.match(req, { ignoreSearch: true });
    if (copia && esFoto) return copia;
    const red = fetch(req, { cache: 'no-cache' }).then(r => { if (r.ok) c.put(req, r.clone()); return r; });
    if (copia) { e.waitUntil(red.catch(() => {})); return copia; }
    return red;
  })());
});
self.addEventListener('message', e => {
  const fotos = e.data && e.data.fotos;
  if (!fotos) return;
  e.waitUntil((async () => {
    const c = await caches.open(FOTOS);
    const quiero = new Set(fotos.map(f => new URL(f, location).href));
    for (const k of await c.keys()) if (!quiero.has(k.url)) await c.delete(k);   // fotos viejas
    for (const f of quiero) if (!await c.match(f)) await c.add(f).catch(() => {});
  })());
});
