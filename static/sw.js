// Service worker de Moto Speed.
// - Siempre va al servidor primero: los datos de ventas e inventario deben ser los reales.
// - Sin internet: si el negocio activó «POS sin conexión», abre la copia guardada del POS (/pos/offline);
//   si no, muestra el aviso de sin conexión.
// - Los archivos de diseño (CSS, letras, logo, íconos) se sirven de la copia si no hay internet.
const CACHE = 'motospeed-v4';
const POS = 'motospeed-pos';          // la copia del POS la guarda la propia página del POS (ver pos.html)
const OFFLINE = '/static/offline.html';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, '/static/logo-192.png'])));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE && k !== POS).map(k => caches.delete(k)))));
  self.clients.claim();
});
async function sinRed(req) {
  const url = new URL(req.url);
  // páginas del panel (no la tienda pública): si hay copia del POS, se abre el POS sin conexión
  const publica = url.pathname.startsWith('/tienda') || url.pathname.startsWith('/r/');
  if (!publica) {
    if (url.pathname === '/mi-caja') {   // caja fácil del cajero: su propia copia
      const mc = await caches.open(POS).then(c => c.match('/mi-caja')).catch(() => null);
      if (mc) return mc;
    }
    const pos = await caches.open(POS).then(c => c.match('/pos/offline')).catch(() => null);
    if (pos) return pos;
  }
  return (await caches.match(OFFLINE)) || new Response('Sin conexión', { status: 503 });
}
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (req.mode === 'navigate') {
    e.respondWith((async () => {
      // con copia del POS: si el servidor no responde en 20 s (internet muy malo o el servidor despertando), usa la copia
      const hayPos = await caches.open(POS).then(c => c.match('/pos/offline')).then(Boolean).catch(() => false);
      try {
        const ctrl = new AbortController();
        const t = hayPos ? setTimeout(() => ctrl.abort(), 20000) : null;
        const r = await fetch(req, { signal: ctrl.signal });
        if (t) clearTimeout(t);
        return r;
      } catch (err) { return sinRed(req); }
    })());
    return;
  }
  if (url.pathname.startsWith('/static/') || url.pathname === '/logo') {
    // diseño: si hay copia de este mismo archivo (misma versión), se usa de una (no espera al servidor);
    // si no, se pide al servidor y, si no responde, sirve la copia de cualquier versión.
    e.respondWith((async () => {
      const exacta = await caches.match(req);
      if (exacta) return exacta;
      try { return await fetch(req); }
      catch (err) { return (await caches.match(req, { ignoreSearch: true })) || new Response('', { status: 504 }); }
    })());
  }
});
