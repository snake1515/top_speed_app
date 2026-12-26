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


# ---------- medidas de llanta: el cliente da una, dos o las tres (ancho / perfil - rin)
DE_LLANTA = {"llanta", "llantas", "neumatico", "neumaticos", "rin"}
NO_CUENTAN = SOBRAN | {"x", "moto", "medida", "delantera", "trasera"}
FILTROS = {"tl", "tt", "taco", "pistera", "lineal", "doble", "proposito", "calle", "tiger", "kingstone", "cordial"}


def _juntar_decimal(texto):   # 2.75 = 275
    return re.sub(r"(\d)[.,](\d\d)(?!\d)", r"\1\2", normalizar(texto))


def _es_rin(n):
    return 8 <= n <= 21


def _medida_de(nombre):
    """(ancho, perfil o None, rin) de una llanta."""
    n = _juntar_decimal(nombre)
    if not re.search(r"llanta|neumatico", n):
        return None
    m = re.search(r"(\d{2,3})\s*/\s*(\d{2,3})\s*-\s*(\d{1,2})", n)
    if m:
        return int(m[1]), int(m[2]), int(m[3])
    m = re.search(r"(\d{2,3})\s*[-/]\s*(\d{1,2})(?!\d)", n)
    return (int(m[1]), None, int(m[2])) if m and _es_rin(int(m[2])) else None


def _separar(n):
    """«9017» → 90,17 · «27518» → 275,18 · «909017» → 90,90,17"""
    rin = _es_rin(int(n[-2:]))
    if len(n) == 4:
        return [int(n[:2]), int(n[2:])]
    if len(n) == 5:
        return [int(n[:3]), int(n[3:])]
    if len(n) == 6 and rin:
        return [int(n[:2]), int(n[2:4]), int(n[4:])]
    if len(n) == 7 and rin:
        return [int(n[:3]), int(n[3:5]), int(n[5:])]
    return None


def _pedir_medida(texto):
    """(números, filtros) si lo escrito es una medida de llanta; si no, None."""
    t = _juntar_decimal(texto)
    palabras, grupos = re.findall(r"[a-z]+", t), re.findall(r"\d+", t)
    llanta = any(w in DE_LLANTA for w in palabras)
    filtros = [w for w in palabras if w not in DE_LLANTA | NO_CUENTAN]
    if not grupos or any(w not in FILTROS for w in filtros):   # «ns 200» no es medida
        return None
    nums = [int(g) for g in grupos]
    if len(grupos) == 1 and len(grupos[0]) >= 4:
        nums = _separar(grupos[0])
    elif len(grupos) == 1 and not llanta:   # un número suelto puede ser código
        return None
    if not nums or len(nums) > 3:
        return None
    if len(nums) == 3:
        bien = nums[0] >= 40 and nums[1] >= 40 and _es_rin(nums[2])
    elif len(nums) == 2:
        bien = nums[0] >= 40 and (_es_rin(nums[1]) or nums[1] >= 40)
    else:
        bien = _es_rin(nums[0]) or nums[0] >= 40
    return (nums, filtros) if bien else None


def _cabe(medida, tokens, pedido):
    nums, filtros = pedido
    if not medida or not all(any(x.startswith(w) for x in tokens) for w in filtros):
        return False
    ancho, perfil, rin = medida
    if len(nums) == 3:
        return [ancho, perfil, rin] == nums
    if len(nums) == 2:
        return ancho == nums[0] and (rin == nums[1] if _es_rin(nums[1]) else perfil == nums[1])
    return rin == nums[0] if _es_rin(nums[0]) else ancho == nums[0]


def _prefiltro(w):
    """Condición amplia en la base para traer solo candidatos (no toda la tabla en cada tecla)."""
    if w.isdigit():
        return Producto.busqueda.like(f"%{w.lstrip('0') or '0'}%")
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
    pedidos = []
    for trozo in re.split(r";|,(?=\s)|\s\+\s|\s+[yY]\s+", texto):
        palabras = [w for w in _partes(trozo) if w not in SOBRAN][:8]
        if palabras:
            pedidos.append((palabras, _pedir_medida(trozo)))
    pedidos = pedidos[:6]
    if not pedidos:
        return []
    condiciones = [and_(*[_prefiltro(w) for w in p]) for p, _ in pedidos]
    if any(m for _, m in pedidos):
        condiciones += [Producto.nombre.ilike("%llanta%"), Producto.nombre.ilike("%neumatico%"), Producto.nombre.ilike("%neumático%")]
    filas = (query.filter(or_(*condiciones))
             .with_entities(Producto.id, Producto.busqueda, Producto.nombre, Producto.stock, Producto.virtual, Producto.servicio)
             .order_by(Producto.nombre).all())
    items = []
    for f in filas:
        extra = " kit de arrastre" if re.match(r"kit\s+(pinon|sprocket)", normalizar(f.nombre)) else ""
        items.append((f.id, _partes((f.busqueda or "") + extra), bool(f.virtual or f.servicio or (f.stock or 0) > 0),
                      _medida_de(f.nombre)))
    ids = []
    for palabras, medida in pedidos:
        r = [i for i in items if medida and _cabe(i[3], i[1], medida)]
        if r:   # lo que hay primero; luego por rin, ancho y perfil
            r.sort(key=lambda i: (not i[2], i[3][2], i[3][0], i[3][1] or 0))
        else:
            r = [i for i in items if _cumple(i[1], palabras)] or [i for i in items if _cumple(i[1], palabras, True)]
            juntas = [f" {a} {b} " for a, b in zip(palabras, palabras[1:]) if b.isdigit() and not a.isdigit()]

            def puntos(i):   # primero lo que hay, y donde la moto aparece junta («ns 200»)
                todo = f" {' '.join(i[1])} "
                return (100 if i[2] else 0) + sum(j in todo for j in juntas)
            r = sorted(r, key=puntos, reverse=True)
        ids += [i[0] for i in r if i[0] not in ids]
    ids = ids[:limite]
    por_id = {p.id: p for p in Producto.query.filter(Producto.id.in_(ids))} if ids else {}
    return [por_id[i] for i in ids]
