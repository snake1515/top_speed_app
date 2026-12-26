// Buscador del catálogo: palabras en cualquier orden, por repuesto y por moto.
//  · «gn125» = «gn 125», «pastillas» = «pastilla», «90/90-18» = «90 90 18»
//  · varios repuestos a la vez separados por coma: «bujía boxer, banda boxer»
const Buscador = (() => {
  const norm = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const partes = s => norm(s).match(/[a-z]+|\d+/g) || [];   // separa letras de números
  const SINONIMOS = { embrague: ['clutch'], clutch: ['embrague'] };

  function preparar(i, categoria) {
    let texto = [i.cod, i.nom, i.modelo, i.marca, i.compat].join(' ');
    if (/^kit\s+(pinon|sprocket)/.test(norm(i.nom))) texto += ' kit de arrastre';   // así lo piden los clientes
    i._t = partes(texto);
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
    ? t.some(x => x === w || (numeroAMedias && k === palabras.length - 1 && x.startsWith(w)))   // 100 no es 1000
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
    const pedidos = String(texto).split(/;|,(?=\s)|\s\+\s/).map(partes).filter(p => p.length);
    if (!pedidos.length) return items.slice();
    return [...new Set(pedidos.flatMap(p => uno(items, p)))];
  }
  return { preparar, buscar };
})();
