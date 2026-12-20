"""Cruce de cotizaciones / facturas de proveedor en PDF (formato Tiger · Agil Software y parecidos).

Lee cada línea (código, nombre, cantidad, valor), propone a cuál de nuestros repuestos corresponde (lo aprendido
antes, el código del proveedor y el parecido del nombre) y cuáles ya están registrados en compras pendientes."""
import re

from models import (Compra, CompraItem, Producto, ProveedorRef, db, normalizar)

_LINEA = re.compile(r'^(\S+)\s+(\d{2})\s+(.+?)\s+(\d+(?:\.\d+)?)\s+([A-ZÑ]+)\s+([\d,]+(?:\.\d+)?)\s+([\d.,]+)\s+([\d,]+(?:\.\d+)?)$')
# Formato «Pedido #N» de la tienda JK2M / Tiger: código, nombre, cant., $catálogo, desc., $neto, $subtotal (precios finales)
_LINEA_PEDIDO = re.compile(r'^(\S+)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s+\$\s?([\d.]+)\s+(\d+(?:[.,]\d+)?\s?%|—|-|–)\s+\$\s?([\d.]+)\s+\$\s?([\d.]+)$')
_RUIDO = {"jk2m", "jkm", "jk", "de", "la", "el", "con", "para", "y", "x", "unidad", "und", "c", "s", "n"}


def _num(s):
    return float(str(s or "0").replace(",", "")) if s else 0.0


def _limpiar(linea):
    """La primera línea de cada página viene mezclada con la raya de guiones («-J-K-M-3-9-0-0---…»): se separa."""
    m = re.match(r'^((?:-+[^-])+)', linea)
    if linea.startswith("-") and m and len(m.group(1)) > 8:
        p = re.sub(r'-{2,}', ' ', m.group(1)).replace('-', '')
        linea = p + linea[len(m.group(1)):]
    return linea.strip()


def leer_pdf(archivo):
    """Devuelve {numero, fecha, lineas:[{codigo,nombre,cantidad,unidad,vunit,subtotal,iva}], subtotal, total, base0}."""
    import pdfplumber
    try:
        with pdfplumber.open(archivo) as pdf:
            texto = "\n".join(p.extract_text() or "" for p in pdf.pages)
    except Exception:
        return None
    lineas = []
    if re.search(r'Pedido\s*#\s*\d+', texto) and "Precio con desc" in texto:
        return _leer_pedido(texto)
    for l in texto.splitlines():
        m = _LINEA.match(_limpiar(l))
        if not m:
            continue
        cod, _bod, nom, cant, uni, vu, _desc, sub = m.groups()
        lineas.append({"codigo": cod, "nombre": nom.strip(), "cantidad": _num(cant), "unidad": uni,
                       "vunit": _num(vu), "subtotal": _num(sub), "iva": 19})
    g = lambda pat: (re.search(pat, texto) or [None, None])[1]
    numero = g(r'(?:COTIZACION|FACTURA)\D*0*(\d+)')
    fecha = g(r'Fecha\s*:.*?(\d{2}/\d{2}/\d{4})') or g(r'(\d{2}/\d{2}/\d{4})')
    total = _num(g(r'\bTOTAL\s+([\d,]+(?:\.\d+)?)'))
    sin_rayas = texto.replace("-", "")   # el resumen de IVA también viene mezclado con la raya de guiones
    m0 = re.search(r'(?<![\d.])0\.00%\s+([\d,]+(?:\.\d+)?)', sin_rayas)
    base0 = _num(m0.group(1)) if m0 else 0
    # la parte sin IVA (0 %): si una línea vale exactamente eso, esa línea va sin IVA
    if base0:
        exactas = [x for x in lineas if abs(x["subtotal"] - base0) < 2]
        if len(exactas) == 1:
            exactas[0]["iva"] = 0
    return {"numero": numero, "fecha": fecha, "lineas": lineas, "total": total, "base0": base0,
            "subtotal": sum(x["subtotal"] for x in lineas)}


def _miles(s):
    return float(str(s or "0").replace(".", "").replace(",", ".")) if s else 0.0


def _leer_pedido(texto):
    """Pedido impreso desde la tienda (JK2M): los precios ya son finales, sin IVA aparte."""
    lineas = []
    for l in texto.splitlines():
        m = _LINEA_PEDIDO.match(l.strip())
        if not m:
            continue
        cod, nom, cant, _cat, _desc, neto, sub = m.groups()
        lineas.append({"codigo": cod, "nombre": nom.strip(), "cantidad": _miles(cant), "unidad": "UNIDAD",
                       "vunit": _miles(neto), "subtotal": _miles(sub), "iva": 0})
    g = lambda pat: (re.search(pat, texto) or [None, None])[1]
    return {"numero": "P" + (g(r'Pedido\s*#\s*(\d+)') or ""), "fecha": g(r'(\d{1,2}/\d{1,2}/\d{4})'),
            "lineas": lineas, "total": _miles(g(r'Total a pagar\s*\$\s?([\d.]+)')), "base0": 0,
            "subtotal": sum(x["subtotal"] for x in lineas)}


def clave(codigo, nombre):
    return re.sub(r"\s+", " ", normalizar(f"{codigo} {nombre}")).strip()[:200]


def _tokens(t):
    return [w for w in re.split(r"[^0-9a-zñ.]+", normalizar(t)) if w and w not in _RUIDO]


def sugerir(linea, productos, aprendido):
    """Lista de (producto, puntaje) más probables; lo aprendido va primero con puntaje 9."""
    out = []
    pid = aprendido.get(clave(linea["codigo"], linea["nombre"]))
    if pid:
        p = productos.get(pid)
        if p is not None:
            out.append((p, 9.0))
    tl = _tokens(linea["nombre"])
    if not tl:
        return out
    cod = (linea["codigo"] or "").upper()
    for p in productos.values():
        if pid and p.id == pid:
            continue
        tp = _tokens(f"{p.nombre} {p.compatibilidad or ''} {p.marca or ''}")
        if not tp:
            continue
        sp = set(tp)
        hits = 0.0
        for i, w in enumerate(tl):
            if w in sp:
                hits += 1
            elif i == len(tl) - 1 and len(w) >= 2 and any(x.startswith(w) for x in sp):   # última palabra cortada
                hits += 0.8
        s = hits / len(tl)
        # la primera palabra es el tipo de repuesto (BATERIA, DISCO, PIÑON…): si no coincide, casi seguro no es
        # medidas y modelos con números (6202, fz16, 428h…) tienen que coincidir
        for w in tl[:-1] if len(tl) > 1 else tl:
            if any(ch.isdigit() for ch in w) and w not in sp:
                s *= 0.4
        tipo = tl[0].rstrip("s")
        if not any(x.rstrip("s") == tipo or x.startswith(tipo) for x in sp):
            s *= 0.35
        if s >= 0.3 and cod and len(cod) >= 5 and (p.codigo or "").upper().startswith(cod):
            s += 0.5
        if s >= 0.45:
            out.append((p, s))
    out.sort(key=lambda x: -x[1])
    return out[:6]


def cruzar(datos, proveedor):
    """Arma las filas del cruce: sugerencias y compras pendientes del mismo proveedor con ese repuesto."""
    from services import sincronizar_items_pagados
    productos = {p.id: p for p in Producto.query.filter(Producto.activo.is_(True)).all()}
    aprendido = {r.clave: r.producto_id for r in ProveedorRef.query.filter_by(proveedor_id=proveedor.id).all()}
    pendientes = {}
    for c in Compra.query.filter(Compra.anulada.is_(False), Compra.proveedor_id == proveedor.id, Compra.socio_id.is_(None)).all():
        if c.saldo <= 0.5:
            continue
        sincronizar_items_pagados(c)
        for it in c.items:
            if it.por_pagar > 0.5:
                pendientes.setdefault(it.producto_id, []).append(it)
    filas = []
    for i, l in enumerate(datos["lineas"]):
        sug = sugerir(l, productos, aprendido)
        costo = costo_linea(l)
        filas.append({"i": i, "l": l, "sug": sug, "costo": costo, "aprendido": bool(sug and sug[0][1] >= 9)})
    return filas, pendientes



def costo_linea(l):
    """Costo unitario (con IVA) de una línea: el editado a mano si lo hay, si no el que trae el PDF."""
    if l.get("costo_u") is not None:
        return round(float(l["costo_u"]))
    return round(l["subtotal"] * (1 + l["iva"] / 100) / l["cantidad"]) if l.get("cantidad") else 0
