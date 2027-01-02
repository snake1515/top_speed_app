// Render (plan Free) duerme la app tras 15 minutos sin peticiones. Aquí se cuenta ese tiempo y se ofrece despertarla.
// - Cuenta desde el último contacto con el servidor en cualquier pestaña de este navegador, no desde el último clic.
// - Recargar: primero despierta la app y después recarga. Con algo a medias (data-conservar, edición o algo ya
//   escrito) solo la despierta y quita el aviso, para no borrar nada.
(function () {
  const MIN = 15, K = 'ms_contacto';
  let propio = Date.now(), descartado = 0, caja = null, ocupado = false, tocado = false;
  const leer = () => { let t = 0; try { t = +localStorage.getItem(K) || 0; } catch (e) {} return Math.max(propio, t > Date.now() ? 0 : t); };
  const contacto = () => { propio = Date.now(); try { localStorage.setItem(K, String(propio)); } catch (e) {} };
  if (navigator.onLine) contacto();

  const pedir = window.fetch.bind(window);
  window.fetch = async function (rec, op) {
    const r = await pedir(rec, op);
    try { if (r.ok && new URL(r.url || (rec && rec.url) || rec, location.href).origin === location.origin) contacto(); } catch (e) {}
    return r;
  };
  if (document.documentElement.classList.contains('embed')) return;   // en la ventana de encima avisa la página principal

  document.addEventListener('input', e => {
    const t = e.target;
    if (e.isTrusted && t.closest && t.closest('main') && t.type !== 'search' && !(t.form && t.form.method === 'get')) tocado = true;
  });
  const conservar = () => tocado || document.body.hasAttribute('data-trabajo') || document.body.hasAttribute('data-conservar')
    || !!document.querySelector('#vmodal.on');

  function cerrar() { if (caja) { caja.remove(); caja = null; } }
  function mostrar() {
    const min = Math.floor((Date.now() - leer()) / 60000);
    if (caja) { if (!ocupado) caja.querySelector('b').textContent = min; return; }
    caja = document.createElement('div'); caja.className = 'dormida no-print';
    caja.innerHTML = `<div class="dormida-caja" role="alertdialog" aria-modal="true" aria-labelledby="dor-t" aria-describedby="dor-p">
      <div class="dormida-ico" aria-hidden="true">😴</div>
      <h2 id="dor-t">Han pasado <b>${min}</b> minutos sin usar la app</h2>
      <p id="dor-p">${conservar() ? 'Dale recargar para seguir. <strong>Lo que tienes aquí no se borra.</strong>' : 'Por favor, dale recargar para seguir trabajando.'}</p>
      <button type="button" class="btn" data-dor-si>🔄 Recargar</button>
      <button type="button" class="dormida-no" data-dor-no>Ahora no</button></div>`;
    document.body.appendChild(caja);
    caja.querySelector('[data-dor-si]').onclick = despertar;
    caja.querySelector('[data-dor-no]').onclick = () => { descartado = leer(); cerrar(); };
    caja.querySelector('[data-dor-si]').focus();
  }

  async function despertar() {
    if (ocupado) return; ocupado = true;
    const b = caja.querySelector('[data-dor-si]'), p = caja.querySelector('#dor-p'), no = caja.querySelector('[data-dor-no]');
    b.disabled = true; b.textContent = 'Despertando la app…'; no.hidden = true;
    p.textContent = 'Puede tardar hasta un minuto. No cierres esta ventana.';
    const fin = Date.now() + 120000; let ok = false;
    while (!ok && Date.now() < fin) {
      const c = new AbortController(), t = setTimeout(() => c.abort(), 70000);
      try { const r = await fetch('/salud', { cache: 'no-store', signal: c.signal }); ok = r.ok && (await r.json()).ok === true; } catch (e) {}
      clearTimeout(t);
      if (!ok) { if (!navigator.onLine) break; await new Promise(s => setTimeout(s, 3000)); }
    }
    ocupado = false;
    if (ok) { if (conservar()) cerrar(); else { b.textContent = 'Recargando…'; location.reload(); } return; }
    b.disabled = false; b.textContent = '🔄 Intentar otra vez'; no.hidden = false;
    p.textContent = navigator.onLine ? 'La app no respondió. Espera un momento e intenta otra vez.' : 'No hay internet. Revisa la conexión e intenta otra vez.';
  }

  function revisar() {
    const ult = leer();
    if (Date.now() - ult >= MIN * 60000) { if (ult !== descartado) mostrar(); }
    else if (!ocupado) cerrar();      // otra pestaña ya la despertó
  }
  setInterval(revisar, 20000);
  ['focus', 'pageshow'].forEach(x => addEventListener(x, revisar));
  document.addEventListener('visibilitychange', revisar);
  addEventListener('storage', e => { if (e.key === K) revisar(); });
})();
