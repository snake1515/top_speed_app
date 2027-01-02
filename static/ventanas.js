// Ventanas independientes (popup): consultar otra pantalla sin salir de la que se está trabajando.
// - Botón ⧉ de cada opción del menú, y cualquier <a data-ventana="Título">: siempre abren aparte.
// - Con trabajo sin guardar (editar venta o compra, o un formulario ya escrito) el menú abre aparte solo.
(function () {
  if (window.msVentana) return;
  const embed = document.documentElement.classList.contains('embed');
  let n = 0;

  function avisar(t) {
    let d = document.getElementById('av-ventana');
    if (!d) { d = document.createElement('div'); d.id = 'av-ventana'; d.className = 'av-ventana no-print'; d.setAttribute('role', 'status'); document.body.appendChild(d); }
    d.textContent = t; d.classList.add('on'); clearTimeout(d._t); d._t = setTimeout(() => d.classList.remove('on'), 5000);
  }

  // una ventana por pantalla: si ya está abierta se trae al frente, sin recargarla (no se pierde lo que tenga)
  function abrir(url) {
    const u = new URL(url, location.href);
    let nombre = 'ms_' + u.pathname.replace(/[^a-z0-9]+/gi, '_');
    if (window.name === nombre) nombre += '_' + Date.now();
    const an = Math.min(1100, Math.round(screen.availWidth * .62)), al = Math.round(screen.availHeight * .88), paso = (n++ % 5) * 28;
    const x = (screen.availLeft || 0) + Math.max(screen.availWidth - an - 20 - paso, 0), y = (screen.availTop || 0) + 20 + paso;
    const w = window.open('', nombre, `popup=yes,width=${an},height=${al},left=${x},top=${y},resizable=yes,scrollbars=yes`);
    if (!w) return null;
    let esta = false;
    try { esta = w.location.pathname === u.pathname && (!u.search || w.location.search === u.search); } catch (e) {}
    if (!esta) w.location.href = u.href;
    w.focus();
    return w;
  }
  window.msVentana = abrir;

  // trabajo en curso: pantallas de edición, o un formulario que ya se empezó a llenar
  let escrito = false;
  const marca = e => { const f = e.isTrusted && e.target.closest && e.target.closest('main form'); if (f && f.method === 'post') escrito = true; };
  document.addEventListener('input', marca); document.addEventListener('change', marca);
  document.addEventListener('submit', e => { if (!e.defaultPrevented) escrito = false; });
  const trabajando = () => escrito || document.body.hasAttribute('data-trabajo');

  document.addEventListener('click', e => {
    if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || !e.target.closest) return;
    const b = e.target.closest('.nav-v');
    const a = b ? b.closest('a') : e.target.closest('a[data-ventana], .nav a[href], .fb-menu a[href]');
    if (!a) return;
    const pedida = b || a.hasAttribute('data-ventana');
    if (!pedida && (a.target === '_blank' || !trabajando())) return;
    e.preventDefault(); e.stopPropagation();
    const w = abrir(a.href);
    if (!w) {
      if (pedida) avisar('El navegador bloqueó la ventana. Permite las ventanas emergentes de Moto Speed e intenta otra vez.');
      else if (confirm('El navegador bloqueó la ventana aparte. ¿Salir de aquí? Se pierde lo que no has guardado.')) location.href = a.href;
    } else if (!pedida) avisar('Se abrió en otra ventana para que no pierdas lo que estás haciendo aquí.');
    const m = document.getElementById('menu-toggle'); if (m) m.checked = false;
  }, true);

  if (embed) return;
  // botón ⧉ en el menú (Vender y Mi caja no: comparten el carrito de este computador)
  document.querySelectorAll('.nav a[href], .fb-menu a[href]').forEach(a => {
    if (a.target === '_blank' || a.classList.contains('pos-link') || /\/(mi-caja|logout)$/.test(a.pathname)) return;
    const s = document.createElement('span');
    s.className = 'nav-v'; s.title = 'Abrir en otra ventana'; s.setAttribute('role', 'button'); s.setAttribute('aria-label', 'Abrir en otra ventana'); s.textContent = '⧉';
    a.appendChild(s);
  });
})();
