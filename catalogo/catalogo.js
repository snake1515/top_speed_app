// Catálogo rápido de Moto Speed. Abre con la copia publicada (sin esperar al servidor), lo despierta por detrás
// y, cuando responde, muestra precios y disponibilidad al día. El pedido y el pago siguen en la app.
(() => {
  const APP = 'https://top-speed-app.onrender.com';
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const COP = v => '$ ' + Math.round(v || 0).toLocaleString('es-CO');
  const norm = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const leer = (k, def) => { try { return JSON.parse(localStorage.getItem(k)) || def; } catch (e) { return def; } };
  const escribir = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} };
  const llave = i => i.id + '.' + i.v;

  let datos = null, lista = [], pintados = 0, cat = 0, despierto = false;
  let pedido = leer('cat_pedido', {});          // { "id.v": cantidad }

  const wa = texto => {
    const n = String(datos?.whatsapp || '').replace(/\D/g, '');
    return `https://wa.me/${n.length === 10 ? '57' + n : n}?text=${encodeURIComponent(texto)}`;
  };
  const nombre = i => i.modelo ? `${i.nom} · ${i.modelo}` : i.nom;
  const foto = i => i.img ? `img/${i.id}-${i.img}.jpg` : 'sin-foto.svg';
  // si la foto es más nueva que la copia publicada, se pide a la app; si tampoco, dibujo de «sin foto»
  document.addEventListener('error', e => {
    const im = e.target;
    if (im.tagName !== 'IMG' || !im.dataset.pid) return;
    if (!im.dataset.intento) { im.dataset.intento = 1; im.src = `${APP}/img/p/${im.dataset.pid}?s=t&v=${im.dataset.v}`; }
    else { im.removeAttribute('data-pid'); im.className = 'sin'; im.src = 'sin-foto.svg'; }
  }, true);
  const img = i => `<img ${i.img ? `data-pid="${i.id}" data-v="${i.img}"` : 'class="sin"'} src="${foto(i)}" alt="${esc(nombre(i))}" loading="lazy">`;
  const sello = i => i.q === 0 ? '<span class="sello">Agotado</span>' : i.q < 3 ? `<span class="sello pocas">Últimas ${+i.q}</span>`
    : i.dest ? '<span class="sello dest">Destacado</span>' : '';

  const tarjeta = i => `<article class="tarjeta ${i.q ? '' : 'agotado'}">
    <button type="button" class="ver" data-ver="${llave(i)}"><span class="foto">${img(i)}${sello(i)}</span>
      <span class="cuerpo"><span class="cod">Cód. ${esc(i.cod)}</span><span class="nom">${esc(i.nom)}</span>
      ${i.modelo ? `<span class="det">🏍 Para ${esc(i.modelo)}</span>` : `<span class="det">${esc([i.marca, i.compat].filter(Boolean).join(' · ').slice(0, 60))}</span>`}
      <span class="precio">${COP(i.precio)}</span></span></button>
    ${i.q ? `<button type="button" class="btn" data-mas="${llave(i)}">${pedido[llave(i)] ? `En tu pedido: ${+pedido[llave(i)]}` : 'Agregar'}</button>`
    : `<a class="btn sec" target="_blank" rel="noopener" href="${wa(`Hola, ¿cuándo les llega ${nombre(i)} (cód. ${i.cod})?`)}">Preguntar</a>`}
  </article>`;

  function pintarMas() {
    if (pintados >= lista.length) return;
    $('grilla').insertAdjacentHTML('beforeend', lista.slice(pintados, pintados + 40).map(tarjeta).join(''));
    pintados += 40;
  }
  function filtrar() {
    const texto = $('buscar').value.trim();
    lista = Buscador.buscar(datos.items.filter(i => !cat || i.cat === cat), texto);
    if (/^\d{1,8}(-\d{1,3})?$/.test(texto)) {   // código exacto, con o sin ceros a la izquierda
      const quitar = c => String(c).replace(/^0+/, '');
      const ex = datos.items.filter(i => quitar(i.cod) === quitar(texto) || quitar(String(i.cod).split('-')[0]) === quitar(texto));
      if (ex.length) lista = ex;
    }
    const o = $('orden').value;
    if (o) lista = [...lista].sort((a, b) => o === 'menor' ? a.precio - b.precio : b.precio - a.precio);
    $('grilla').innerHTML = ''; pintados = 0; pintarMas();
    $('total').textContent = `${lista.length} repuesto(s)`;
    $('lamina').hidden = !(texto || cat) || !lista.some(i => i.q);
    $('vacio').hidden = lista.length > 0;
    $('vacio-wa').href = wa(`Hola, busco: ${texto}`);
  }

  function usar(d) {
    datos = d;
    const nombres = Object.fromEntries(d.cats);
    d.items.forEach(i => Buscador.preparar(i, nombres[i.cat]));
    $('cats').innerHTML = '<button type="button" id="ver-cats">▾ Ver todas</button>' + [[0, 'Todo'], ...d.cats].map(([id, n]) => `<button type="button" data-cat="${+id}" aria-pressed="${id === cat}">${esc(n)}</button>`).join('');
    abrirCats($('cats').classList.contains('abiertas'));
    $('pie').innerHTML = `<p><b>${esc(d.nombre)}</b><br>${esc([d.direccion, d.ciudad].filter(Boolean).join(', '))}<br>
      ${d.horario.map(([a, b]) => `${esc(a)}: ${esc(b)}`).join('<br>')}</p>
      <p>${d.mapa ? `<a target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(d.mapa)}">Cómo llegar</a> · ` : ''}
      <a target="_blank" rel="noopener" href="${wa('Hola, quiero información sobre un repuesto')}">WhatsApp</a>
      ${[['Facebook', d.facebook], ['Instagram', d.instagram]].filter(x => /^https?:/.test(x[1] || '')).map(([n, u]) => ` · <a target="_blank" rel="noopener" href="${esc(u)}">${n}</a>`).join('')}</p>
      <p>${esc(d.envio)}</p><p><a href="${APP}/login">Ingreso del equipo</a></p>`;
    if (d.activa === false) { d.items = []; }
    const y = scrollY, cuantos = pintados;
    filtrar();
    while (pintados < cuantos && pintados < lista.length) pintarMas();
    scrollTo(0, y);
    if (d.activa === false) $('total').textContent = 'La tienda está cerrada en este momento.';
    pintarBarra();
  }

  // ---------------------------------------------------------- pedido
  const enPedido = () => Object.entries(pedido).map(([k, n]) => ({ i: datos.items.find(x => llave(x) === k), k, n })).filter(x => x.i && x.i.q);
  function pintarBarra() {
    const p = enPedido(), n = p.reduce((a, x) => a + x.n, 0);
    $('barra-pedido').hidden = !n;
    $('barra-pedido').textContent = `Ver mi pedido (${n}) · ${COP(p.reduce((a, x) => a + x.n * x.i.precio, 0))}`;
  }
  function cambiar(k, delta) {
    const i = datos.items.find(x => llave(x) === k);
    const tope = i && i.q < 3 ? i.q : 99;
    pedido[k] = Math.min((pedido[k] || 0) + delta, tope);
    if (pedido[k] <= 0) delete pedido[k];
    escribir('cat_pedido', pedido);
    document.querySelectorAll(`[data-mas="${k}"]`).forEach(b => { b.textContent = pedido[k] ? `En tu pedido: ${pedido[k]}` : 'Agregar'; });
    pintarBarra();
  }
  function abrirCats(si) {   // en el celular: muestra todas las categorías juntas
    $('cats').classList.toggle('abiertas', si);
    const b = $('ver-cats');
    if (b) b.textContent = si ? '▴ Cerrar' : '▾ Ver todas';
  }
  const hoja = $('hoja');
  const cab = t => `<div class="cab"><h2>${esc(t)}</h2><button type="button" class="cerrar" data-cerrar aria-label="Cerrar">✕</button></div>`;
  function ver(k) {
    const i = datos.items.find(x => llave(x) === k);
    hoja.innerHTML = `<div class="hoja">${cab(nombre(i))}<span class="foto">${img(i)}</span>
      <div class="det">Cód. ${esc(i.cod)}${i.marca ? ' · ' + esc(i.marca) : ''}</div>
      ${i.compat && !i.modelo ? `<div>🏍 ${esc(i.compat)}</div>` : ''}
      <div class="precio">${COP(i.precio)}</div>
      <div>${i.q === 0 ? 'Agotado por ahora' : i.q < 3 ? `Quedan ${+i.q}` : 'Disponible'}</div>
      ${i.q ? `<button type="button" class="btn" data-mas="${k}">${pedido[k] ? `En tu pedido: ${+pedido[k]}` : 'Agregar'}</button>` : ''}
      <a class="btn wa" target="_blank" rel="noopener" href="${wa(`Hola, me interesa ${nombre(i)} (cód. ${i.cod}) de ${COP(i.precio)}`)}">Preguntar por WhatsApp</a></div>`;
    hoja.showModal();
    if (despierto && i.img) {   // foto grande solo cuando el servidor ya está despierto
      const g = new Image(), destino = hoja.querySelector('.foto img');
      g.onload = () => { destino.src = g.src; };
      g.src = `${APP}/img/p/${i.id}?v=${i.img}`;
    }
  }
  function verPedido() {
    const p = enPedido();
    if (!p.length) return hoja.close();
    const total = p.reduce((a, x) => a + x.n * x.i.precio, 0);
    const texto = `Hola ${datos.nombre}, quiero pedir:\n` + p.map(x => `${x.n} × ${nombre(x.i)} (cód. ${x.i.cod}) ${COP(x.i.precio)}`).join('\n') + `\nTotal: ${COP(total)}`;
    hoja.innerHTML = `<div class="hoja">${cab('Tu pedido')}
      ${p.map(x => `<div class="linea"><div><b>${esc(nombre(x.i))}</b><br><span class="det">${COP(x.i.precio)} c/u</span></div>
        <div class="cant"><button type="button" data-d="-1" data-k="${x.k}" aria-label="Quitar uno">−</button><b>${x.n}</b><button type="button" data-d="1" data-k="${x.k}" aria-label="Agregar uno">+</button></div></div>`).join('')}
      <div class="precio">Total ${COP(total)}</div>
      <button type="button" class="btn" id="pedir">Hacer el pedido y pagar</button>
      <a class="btn wa" target="_blank" rel="noopener" href="${wa(texto)}">Pedir por WhatsApp</a></div>`;
    if (!hoja.open) hoja.showModal();
  }
  // ---------------------------------------------------------- imagen para enviar
  let archivo = null, urlLamina = '';
  async function verLamina() {
    const hay = lista.filter(i => i.q), elegidos = hay.slice(0, Lamina.MAXIMO);
    if (!elegidos.length) return;
    let titulo = $('buscar').value.trim() || (datos.cats.find(c => c[0] === cat) || [0, 'Repuestos'])[1];
    if (elegidos.every(i => /^llanta/i.test(i.nom)) && !/llanta/i.test(titulo)) titulo = `Llantas ${titulo}`;
    hoja.innerHTML = `<div class="hoja">${cab('Imagen para enviar')}<p id="lam-estado">Armando la imagen…</p></div>`;
    hoja.showModal();
    const fecha = new Date().toLocaleDateString('es-CO', { day: 'numeric', month: 'long' });
    const blob = await Lamina.armar(elegidos.map(i => ({ nom: nombre(i), cod: i.cod, precio: i.precio, foto: foto(i) })), titulo,
      [[datos.nombre, datos.whatsapp && `WhatsApp ${datos.whatsapp}`].filter(Boolean).join(' · '),
       [[datos.direccion, datos.ciudad].filter(Boolean).join(', '), `Precios del ${fecha}`].filter(Boolean).join(' · ')]);
    if (!hoja.open || !$('lam-estado')) return;
    URL.revokeObjectURL(urlLamina); urlLamina = URL.createObjectURL(blob);
    archivo = new File([blob], `motospeed-${norm(titulo).replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'repuestos'}.jpg`, { type: 'image/jpeg' });
    const comparte = !!navigator.canShare?.({ files: [archivo] });
    hoja.innerHTML = `<div class="hoja">${cab('Imagen para enviar')}
      ${hay.length > elegidos.length ? `<p class="det">Van los primeros ${elegidos.length} de ${hay.length}. Escribe algo más en la búsqueda para escoger.</p>` : ''}
      <img class="lamina" src="${urlLamina}" alt="Repuestos encontrados">
      ${comparte ? '<button type="button" class="btn" id="lam-compartir">Enviar por WhatsApp</button>' : ''}
      ${window.ClipboardItem ? '<button type="button" class="btn sec" id="lam-copiar">Copiar imagen</button>' : ''}
      <a class="btn sec" download="${archivo.name}" href="${urlLamina}">Descargar</a></div>`;
  }
  async function copiarLamina(boton) {
    try {   // el portapapeles solo recibe PNG
      const png = new Promise(async ok => {
        const im = await createImageBitmap(archivo), c = document.createElement('canvas');
        c.width = im.width; c.height = im.height; c.getContext('2d').drawImage(im, 0, 0); c.toBlob(ok, 'image/png');
      });
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]);
      boton.textContent = 'Copiada. Pégala en el chat.';
    } catch (e) { boton.textContent = 'No se pudo copiar. Usa Descargar.'; }
  }
  async function irALaTienda(boton) {
    if (!navigator.onLine) { boton.textContent = 'Sin internet. Pide por WhatsApp.'; return; }
    boton.disabled = true;
    if (!despierto) { boton.textContent = 'Abriendo la tienda, un momento…'; await despertar(); }
    boton.disabled = false;
    if (!despierto) { boton.textContent = 'La tienda no respondió. Intentar otra vez'; return; }
    const lineas = enPedido().map(x => `${x.i.id}.${x.i.v}.${x.n}`).join(',');
    pedido = {}; escribir('cat_pedido', pedido); hoja.close(); pintarBarra(); filtrar();
    location.href = `${APP}/tienda?pedido=1#agregar=${lineas}`;
  }

  // ---------------------------------------------------------- servidor
  let enCurso = null;
  function despertar() {
    if (enCurso) return enCurso;
    enCurso = (async () => {
      for (let intento = 0; intento < 20 && navigator.onLine; intento++) {
        try {
          const r = await fetch(APP + '/catalogo.json', { cache: 'no-store', signal: AbortSignal.timeout(90000) });
          const d = await r.json();
          if (Array.isArray(d.items)) {
            despierto = true;
            d.generado = new Date().toISOString();
            usar(d); escribir('cat_datos', d);
            $('estado').textContent = '● Precios al día'; $('estado').className = 'estado vivo';
            return;
          }
        } catch (e) {}
        await new Promise(ok => setTimeout(ok, 5000));
      }
    })().finally(() => { enCurso = null; });
    return enCurso;
  }

  document.addEventListener('click', e => {
    const t = s => e.target.closest(s);
    let b;
    if ((b = t('[data-mas]'))) cambiar(b.dataset.mas, 1);
    else if ((b = t('[data-ver]'))) ver(b.dataset.ver);
    else if (t('#ver-cats')) abrirCats(!$('cats').classList.contains('abiertas'));
    else if ((b = t('[data-cat]'))) { cat = +b.dataset.cat; document.querySelectorAll('[data-cat]').forEach(x => x.setAttribute('aria-pressed', x === b)); abrirCats(false); b.scrollIntoView({ block: 'nearest', inline: 'center' }); filtrar(); scrollTo(0, 0); }
    else if ((b = t('[data-d]'))) { cambiar(b.dataset.k, +b.dataset.d); verPedido(); }
    else if (t('[data-cerrar]') || e.target === hoja) hoja.close();
    else if (t('#barra-pedido')) verPedido();
    else if (t('#lamina')) verLamina();
    else if (t('#lam-compartir')) navigator.share({ files: [archivo] }).catch(() => {});
    else if ((b = t('#lam-copiar'))) copiarLamina(b);
    else if ((b = t('#pedir'))) irALaTienda(b);
  });
  $('buscar').addEventListener('input', () => {
    if (!datos) return;
    if (cat && $('buscar').value.trim()) {   // al escribir se busca en todo, no solo en la categoría elegida
      cat = 0;
      document.querySelectorAll('[data-cat]').forEach(x => x.setAttribute('aria-pressed', x.dataset.cat === '0'));
    }
    filtrar();
  });
  $('orden').addEventListener('change', () => datos && filtrar());
  new IntersectionObserver(x => { if (x[0].isIntersecting && datos) pintarMas(); }, { rootMargin: '900px' }).observe($('mas'));
  addEventListener('online', despertar);
  // actualización periódica mientras está abierto, y al volver a la app
  let ultima = Date.now();
  const refrescar = () => { if (document.visibilityState === 'visible' && !hoja.open && Date.now() - ultima > 10 * 60000) { ultima = Date.now(); despertar(); } };
  document.addEventListener('visibilitychange', refrescar);
  setInterval(refrescar, 60000);

  // ---------------------------------------------------------- instalar y sin internet
  let aviso = null;
  addEventListener('beforeinstallprompt', e => { e.preventDefault(); aviso = e; $('instalar').hidden = false; });
  $('instalar').addEventListener('click', async () => { $('instalar').hidden = true; await aviso.prompt(); });
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});
  function guardarFotos() {   // solo en la app instalada y sin «ahorro de datos»
    if (!matchMedia('(display-mode: standalone)').matches || navigator.connection?.saveData) return;
    navigator.serviceWorker?.ready.then(r => r.active.postMessage({ fotos: [...new Set(datos.items.filter(i => i.img).map(foto))] }));
  }

  (async () => {
    const local = leer('cat_datos', null);
    if (local) usar(local);
    try {
      const d = await (await fetch('catalogo.json')).json();
      if (!datos || (d.generado || '') > (datos.generado || '')) usar(d);
    } catch (e) {}
    if (datos && !despierto) $('estado').textContent = `Precios del ${new Date(datos.generado).toLocaleDateString('es-CO', { day: 'numeric', month: 'short' })}`;
    else if (!datos) $('estado').textContent = 'Conectando…';
    await despertar();
    if (datos) guardarFotos();
  })();
})();
