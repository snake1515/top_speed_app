// Arma una sola imagen con los repuestos de la búsqueda (foto, nombre y precio) para mandarla por WhatsApp.
const Lamina = (() => {
  const MAXIMO = 18, ANCHO = 1080, M = 24, G = 18;
  const COP = v => '$ ' + Math.round(v || 0).toLocaleString('es-CO');
  const cargar = src => new Promise(ok => { const im = new Image(); im.onload = () => ok(im); im.onerror = () => ok(null); im.src = src; });

  function renglones(g, texto, ancho, maximo) {
    const out = [''];
    for (const w of String(texto).split(/\s+/).filter(Boolean)) {
      const prueba = out[out.length - 1] ? `${out[out.length - 1]} ${w}` : w;
      if (g.measureText(prueba).width <= ancho || !out[out.length - 1]) out[out.length - 1] = prueba;
      else if (out.length < maximo) out.push(w);
      else { out[out.length - 1] += '…'; break; }
    }
    return out;
  }
  function contener(g, im, x, y, w, h) {
    if (!im) return;
    const e = Math.min(w / im.width, h / im.height);
    g.drawImage(im, x + (w - im.width * e) / 2, y + (h - im.height * e) / 2, im.width * e, im.height * e);
  }

  // items: [{nom, cod, precio, foto}] ya recortados a MAXIMO
  async function armar(items, titulo, pie) {
    await Promise.all(['700 40px "Barlow Condensed"', '600 30px Barlow', '400 24px Barlow'].map(f => document.fonts.load(f).catch(() => null)));
    const [logo, sin, ...fotos] = await Promise.all([cargar('logo.webp'), cargar('sin-foto.svg'), ...items.map(i => cargar(i.foto))]);
    const col = items.length <= 1 ? 1 : items.length <= 8 ? 2 : 3;
    const cw = (ANCHO - 2 * M - (col - 1) * G) / col, fh = col === 1 ? 640 : col === 2 ? 340 : 250;
    const tn = col === 3 ? 24 : 28, tp = col === 3 ? 44 : 56, lineas = 3;
    const ch = fh + lineas * (tn + 6) + tp + 66;
    const filas = Math.ceil(items.length / col), arriba = 200, abajo = 100;
    const c = document.createElement('canvas');
    c.width = ANCHO; c.height = arriba + M + filas * (ch + G) - G + M + abajo;
    const g = c.getContext('2d');
    g.fillStyle = '#f4f4f1'; g.fillRect(0, 0, c.width, c.height);

    g.fillStyle = '#0b0a07'; g.fillRect(0, 0, ANCHO, arriba);
    g.fillStyle = '#e8243c'; g.fillRect(0, arriba - 12, ANCHO, 6);
    g.fillStyle = '#ffc400'; g.fillRect(0, arriba - 6, ANCHO, 6);
    contener(g, logo, M, 14, 250, 160);
    g.fillStyle = '#ffc400'; g.textAlign = 'right';
    g.font = '700 58px "Barlow Condensed", sans-serif';
    const t = renglones(g, titulo.toUpperCase(), ANCHO - 320, 2);
    t.forEach((r, k) => g.fillText(r, ANCHO - M, (t.length > 1 ? 82 : 112) + k * 62, ANCHO - 320));

    g.textAlign = 'center';
    items.forEach((i, k) => {
      const x = M + (k % col) * (cw + G), y = arriba + M + Math.floor(k / col) * (ch + G);
      g.fillStyle = '#fff'; g.beginPath(); g.roundRect ? g.roundRect(x, y, cw, ch, 18) : g.rect(x, y, cw, ch); g.fill();
      contener(g, fotos[k] || sin, x + 12, y + 12, cw - 24, fh - 12);
      g.fillStyle = '#15171b'; g.font = `600 ${tn}px Barlow, sans-serif`;
      renglones(g, i.nom, cw - 28, lineas).forEach((r, n) => g.fillText(r, x + cw / 2, y + fh + 34 + n * (tn + 6), cw - 20));
      const yp = y + ch - 40;
      g.fillStyle = '#e8243c'; g.font = `700 ${tp}px "Barlow Condensed", sans-serif`; g.fillText(COP(i.precio), x + cw / 2, yp);
      g.fillStyle = '#6d717a'; g.font = '400 22px Barlow, sans-serif'; g.fillText(`Cód. ${i.cod}`, x + cw / 2, y + ch - 12);
    });

    const yb = c.height - abajo;
    g.fillStyle = '#0b0a07'; g.fillRect(0, yb, ANCHO, abajo);
    g.fillStyle = '#fff'; g.font = '600 28px Barlow, sans-serif';
    pie.forEach((r, k) => g.fillText(r, ANCHO / 2, yb + (pie.length > 1 ? 42 : 60) + k * 36, ANCHO - 2 * M));
    return new Promise(ok => c.toBlob(ok, 'image/jpeg', 0.9));
  }
  return { armar, MAXIMO };
})();
