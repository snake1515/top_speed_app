// Buscador de repuestos (catálogo y ventas sin conexión; el servidor usa lo mismo en buscador.py): palabras en cualquier orden, por repuesto y por moto.
//  · «gn125» = «gn 125», «pastillas» = «pastilla», «90/90-18» = «90 90 18»
//  · varios repuestos a la vez separados por coma: «bujía boxer, banda boxer»
const Buscador = (() => {
  const norm = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const partes = s => norm(s).match(/[a-z]+|\d+/g) || [];   // separa letras de números
  const SINONIMOS = { embrague: ['clutch'], clutch: ['embrague'] };
  const SOBRAN = ['de', 'para', 'la', 'el', 'los', 'las'];
  const palabrasDe = s => partes(s).filter(w => !SOBRAN.includes(w));
  const sinCeros = n => n.replace(/^0+(?=\d)/, '');   // «305» = código «0305»

  // medidas de llanta: «9017» también encuentra 90/90-17, y «27518» la 275-18 o 2.75-18
  function medidas(nombre) {
    const n = norm(nombre);
    if (!/llanta|neumatico/.test(n)) return '';
    const out = [];
    for (const m of n.matchAll(/(\d{2,3})\s*\/\s*\d{2,3}\s*-\s*(\d{2})/g)) out.push(m[1] + m[2]);
    for (const m of n.matchAll(/(?<![\d\/])(\d)[.,]?(\d{2})\s*-\s*(\d{2})/g)) out.push(m[1] + m[2] + m[3]);
    return ' ' + out.join(' ');
  }
  function preparar(i, categoria) {
    let texto = [i.cod, i.nom, i.modelo, i.marca, i.compat].join(' ');
    if (/^kit\s+(pinon|sprocket)/.test(norm(i.nom))) texto += ' kit de arrastre';   // así lo piden los clientes
    i._t = partes(texto + medidas(i.nom));
    i._s = ` ${i._t.join(' ')} `;
    i._c = partes(categoria);
  }

  function formas(w) {   // singular y sinónimos
    const f = [w];
    if (w.length > 3 && w.endsWith('s')) f.push(w.slice(0, -1));
    if (w.length > 4 && w.endsWith('es')) f.push(w.slice(0, -2));
    return f.concat(...f.map(x => SINONIMOS[x] || []));
  }

  const cumple = (t, palabras, numeroAMedias) => palabras.every((w, k) => /^\d/.test(w)
    ? t.some(x => sinCeros(x) === sinCeros(w) || (numeroAMedias && k === palabras.length - 1 && x.startsWith(w)))   // 100 no es 1000
    : formas(w).some(v => t.some(x => x.startsWith(v))));

  function uno(items, palabras) {
    let r = items.filter(i => cumple(i._t, palabras));
    if (!r.length) r = items.filter(i => cumple(i._t, palabras, true));
    if (!r.length) r = items.filter(i => cumple(i._t.concat(i._c), palabras, true));   // por categoría
    // primero donde la moto aparece junta («ns 200»), y los agotados al final
    const juntas = palabras.slice(1).map((w, k) => /^\d/.test(w) && !/^\d/.test(palabras[k]) ? ` ${palabras[k]} ${w} ` : null).filter(Boolean);
    const puntos = i => (i.q ? 100 : 0) + juntas.filter(j => i._s.includes(j)).length;
    return r.sort((a, b) => puntos(b) - puntos(a));
  }

  function buscar(items, texto) {
    const pedidos = String(texto).split(/;|,(?=\s)|\s\+\s/).map(palabrasDe).filter(p => p.length);
    if (!pedidos.length) return items.slice();
    return [...new Set(pedidos.flatMap(p => uno(items, p)))];
  }
  // copia del POS sin conexión: productos con «bus» (texto de búsqueda), stock y virtual
  function productos(lista, texto) {
    const items = lista.map(p => {
      if (!p._t) {
        let t = p.bus || '';
        if (/^kit\s+(pinon|sprocket)/.test(norm(p.nombre))) t += ' kit de arrastre';
        p._t = partes(t + medidas(p.nombre));
      }
      return { p, _t: p._t, _s: ` ${p._t.join(' ')} `, _c: [], q: p.virtual || p.servicio || p.stock > 0 ? 1 : 0 };
    });
    let r = buscar(items, texto).map(i => i.p);
    if (!r.length) {   // trozo de palabra o de código
      const pal = norm(texto).split(/\s+/).filter(Boolean);
      r = lista.filter(p => pal.every(w => norm(p.bus).includes(w)));
    }
    return r;
  }
  return { preparar, buscar, productos };
})();
