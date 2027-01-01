// Buscador de repuestos (catálogo y ventas sin conexión; el servidor usa lo mismo en buscador.py): palabras en cualquier orden, por repuesto y por moto.
//  · «gn125» = «gn 125», «pastillas» = «pastilla»
//  · llantas por una, dos o tres medidas: «llanta 17», «90-17», «9017», «90/90-17», «275-18», «2.75-18»
//  · varios repuestos a la vez separados por coma: «bujía boxer, banda boxer»
const Buscador = (() => {
  const norm = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const partes = s => norm(s).match(/[a-z]+|\d+/g) || [];   // separa letras de números
  const SINONIMOS = { embrague: ['clutch'], clutch: ['embrague'] };
  const SOBRAN = ['de', 'para', 'la', 'el', 'los', 'las'];
  const palabrasDe = s => partes(s).filter(w => !SOBRAN.includes(w));
  const sinCeros = n => n.replace(/^0+(?=\d)/, '');   // «305» = código «0305»

  // ---------- medidas de llanta: el cliente da una, dos o las tres (ancho / perfil - rin)
  const DE_LLANTA = ['llanta', 'llantas', 'neumatico', 'neumaticos', 'rin'];
  const NO_CUENTAN = [...SOBRAN, 'x', 'moto', 'medida', 'delantera', 'trasera'];
  const FILTROS = ['tl', 'tt', 'taco', 'pistera', 'lineal', 'doble', 'proposito', 'calle', 'tiger', 'kingstone', 'cordial'];
  const juntarDecimal = s => norm(s).replace(/(\d)[.,](\d\d)(?!\d)/g, '$1$2');   // 2.75 = 275
  const esRin = n => n >= 8 && n <= 21;

  function medidaDe(nombre) {   // [ancho, perfil o null, rin] de una llanta
    const n = juntarDecimal(nombre);
    if (!/llanta|neumatico/.test(n)) return null;
    let m = n.match(/(\d{2,3})\s*\/\s*(\d{2,3})\s*-\s*(\d{1,2})/);
    if (m) return [+m[1], +m[2], +m[3]];
    m = n.match(/(\d{2,3})\s*[-\/]\s*(\d{1,2})(?!\d)/);
    return m && esRin(+m[2]) ? [+m[1], null, +m[2]] : null;
  }

  function separar(n) {   // «9017» → 90,17 · «27518» → 275,18 · «909017» → 90,90,17
    const c = (...largos) => { let p = 0; return largos.map(l => +n.slice(p, p += l)); };
    const rin = esRin(+n.slice(-2));
    if (n.length === 4) return c(2, 2);
    if (n.length === 5) return c(3, 2);
    if (n.length === 6 && rin) return c(2, 2, 2);
    if (n.length === 7 && rin) return c(3, 2, 2);
    return null;
  }

  function pedirMedida(texto) {   // {nums, filtros} si lo escrito es una medida de llanta; si no, null
    const t = juntarDecimal(texto), palabras = t.match(/[a-z]+/g) || [], grupos = t.match(/\d+/g) || [];
    const llanta = palabras.some(w => DE_LLANTA.includes(w));
    const filtros = palabras.filter(w => !DE_LLANTA.includes(w) && !NO_CUENTAN.includes(w));
    if (!grupos.length || filtros.some(w => !FILTROS.includes(w))) return null;   // «ns 200» no es medida
    let nums = grupos.map(Number);
    if (grupos.length === 1 && grupos[0].length >= 4) nums = separar(grupos[0]);
    else if (grupos.length === 1 && !llanta) return null;   // un número suelto puede ser código
    if (!nums || nums.length > 3) return null;
    const [a, b, r] = nums;
    const bien = nums.length === 3 ? a >= 40 && b >= 40 && esRin(r) : nums.length === 2 ? a >= 40 && (esRin(b) || b >= 40) : esRin(a) || a >= 40;
    return bien ? { nums, filtros } : null;
  }

  function cabe(item, q) {
    if (!item._m || !q.filtros.every(w => item._t.some(x => x.startsWith(w)))) return false;
    const [ancho, perfil, rin] = item._m, [a, b, r] = q.nums;
    if (q.nums.length === 3) return ancho === a && perfil === b && rin === r;
    if (q.nums.length === 2) return ancho === a && (esRin(b) ? rin === b : perfil === b);
    return esRin(a) ? rin === a : ancho === a;
  }

  function porMedida(items, q) {   // lo que hay primero; luego por rin, ancho y perfil
    const orden = i => [i.q ? 0 : 1, i._m[2], i._m[0], i._m[1] || 0];
    return items.filter(i => cabe(i, q)).sort((x, y) => { const a = orden(x), b = orden(y), k = a.findIndex((v, n) => v !== b[n]); return k < 0 ? 0 : a[k] - b[k]; });
  }

  function preparar(i, categoria) {
    let texto = [i.cod, i.nom, i.modelo, i.marca, i.compat].join(' ');
    if (/^kit\s+(pinon|sprocket)/.test(norm(i.nom))) texto += ' kit de arrastre';   // así lo piden los clientes
    i._t = partes(texto);
    i._m = medidaDe(i.nom);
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
    const pedidos = String(texto).split(/;|,(?=\s)|\s\+\s|\s+[yY]\s+/).filter(t => palabrasDe(t).length);
    if (!pedidos.length) return items.slice();
    return [...new Set(pedidos.flatMap(t => {
      const q = pedirMedida(t), r = q ? porMedida(items, q) : [];
      return r.length ? r : uno(items, palabrasDe(t));
    }))];
  }
  // copia del POS sin conexión: productos con «bus» (texto de búsqueda), stock y virtual
  function productos(lista, texto) {
    const items = lista.map(p => {
      if (!p._t) {
        let t = p.bus || '';
        if (/^kit\s+(pinon|sprocket)/.test(norm(p.nombre))) t += ' kit de arrastre';
        p._t = partes(t);
        p._m = medidaDe(p.nombre);
      }
      return { p, _t: p._t, _m: p._m, _s: ` ${p._t.join(' ')} `, _c: [], q: p.virtual || p.servicio || p.stock > 0 ? 1 : 0 };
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
