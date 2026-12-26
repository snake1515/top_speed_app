"""Buscador de repuestos del POS, Mi caja y preventa. Misma lógica que static/buscar.js (cambiar los dos):
palabras en cualquier orden, por repuesto y por moto · «gn125» = «gn 125» · «pastillas» = «pastilla» ·
varios repuestos separados por coma."""
import re

from sqlalchemy import and_, or_

from models import Producto, normalizar

SINONIMOS = {"embrague": ["clutch"], "clutch": ["embrague"]}
SOBRAN = {"de", "para", "la", "el", "los", "las"}


def _partes(texto):
    return re.findall(r"[a-z]+|\d+", normalizar(texto))


def _formas(w):
    f = [w]
    if len(w) > 3 and w.endswith("s"):
        f.append(w[:-1])
    if len(w) > 4 and w.endswith("es"):
        f.append(w[:-2])
    return f + [s for x in f for s in SINONIMOS.get(x, [])]


def _medidas(nombre):
    """«9017» también encuentra 90/90-17, y «27518» la 275-18 o 2.75-18 (solo llantas y neumáticos)."""
    n = normalizar(nombre)
    if not re.search(r"llanta|neumatico", n):
        return ""
    out = [a + b for a, b in re.findall(r"(\d{2,3})\s*/\s*\d{2,3}\s*-\s*(\d{2})", n)]
    out += [a + b + c for a, b, c in re.findall(r"(?<![\d/])(\d)[.,]?(\d{2})\s*-\s*(\d{2})", n)]
    return " " + " ".join(out)


def _prefiltro(w):
    """Condición amplia en la base para traer solo candidatos (no toda la tabla en cada tecla)."""
    if w.isdigit():
        cond = Producto.busqueda.like(f"%{w.lstrip('0') or '0'}%")
        if len(w) in (4, 5):   # puede ser una medida de llanta
            cond = or_(cond, Producto.busqueda.like("%llanta%"), Producto.busqueda.like("%neumatico%"))
        return cond
    formas = _formas(w) + (["sprocket", "pinon"] if "arrastre".startswith(w) and len(w) > 3 else [])
    return or_(*[Producto.busqueda.like(f"%{f}%") for f in formas])


def _cumple(tokens, palabras, numero_a_medias=False):
    for k, w in enumerate(palabras):
        if w.isdigit():   # 100 no es 1000; «305» = código «0305»
            ultimo = numero_a_medias and k == len(palabras) - 1
            if not any((x.lstrip("0") or "0") == (w.lstrip("0") or "0") or (ultimo and x.startswith(w)) for x in tokens):
                return False
        elif not any(x.startswith(v) for v in _formas(w) for x in tokens):
            return False
    return True


def buscar(query, texto, limite):
    pedidos = [[w for w in _partes(t) if w not in SOBRAN][:8] for t in re.split(r";|,(?=\s)|\s\+\s", texto)]
    pedidos = [p for p in pedidos if p][:6]
    if not pedidos:
        return []
    filas = (query.filter(or_(*[and_(*[_prefiltro(w) for w in p]) for p in pedidos]))
             .with_entities(Producto.id, Producto.busqueda, Producto.nombre, Producto.stock, Producto.virtual, Producto.servicio)
             .order_by(Producto.nombre).all())
    items = []
    for f in filas:
        extra = " kit de arrastre" if re.match(r"kit\s+(pinon|sprocket)", normalizar(f.nombre)) else ""
        items.append((f.id, _partes((f.busqueda or "") + extra + _medidas(f.nombre)), bool(f.virtual or f.servicio or (f.stock or 0) > 0)))
    ids = []
    for palabras in pedidos:
        r = [i for i in items if _cumple(i[1], palabras)] or [i for i in items if _cumple(i[1], palabras, True)]
        juntas = [f" {a} {b} " for a, b in zip(palabras, palabras[1:]) if b.isdigit() and not a.isdigit()]

        def puntos(i):   # primero lo que hay, y donde la moto aparece junta («ns 200»)
            todo = f" {' '.join(i[1])} "
            return (100 if i[2] else 0) + sum(j in todo for j in juntas)
        ids += [i[0] for i in sorted(r, key=puntos, reverse=True) if i[0] not in ids]
    ids = ids[:limite]
    por_id = {p.id: p for p in Producto.query.filter(Producto.id.in_(ids))} if ids else {}
    return [por_id[i] for i in ids]
