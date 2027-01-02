"""Exportación del inventario a Excel: todo, bodega virtual, con inventario, bajo mínimo/agotados y movimientos."""
from datetime import datetime
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from models import TIPOS_MOV, ahora

NEGRO, AMARILLO, ROJO = "0B0A07", "FFC400", "E8243C"
F = "Arial"
PESOS = '"$"#,##0;-"$"#,##0;"-"'
CANT = '#,##0.##;-#,##0.##;"0"'
PCT = '0.0"%";-0.0"%";"-"'


# ---------- fórmulas con su resultado guardado
# openpyxl guarda las fórmulas sin resultado: Excel en "Vista protegida" (archivos descargados) no calcula y las
# muestra vacías. Por eso cada fórmula se registra con el valor que ya calculamos y al guardar se escribe ese
# resultado dentro del archivo: se ve de una vez y la fórmula sigue funcionando al editar.
def _fx(ws, fila, col, formula, valor):
    c = ws.cell(row=fila, column=col, value=formula)
    if not hasattr(ws.parent, "_resultados"):
        ws.parent._resultados = {}
    ws.parent._resultados[(ws.title, c.coordinate)] = valor
    return c


def _guardar(wb):
    import re
    import zipfile
    from xml.sax.saxutils import escape
    crudo = BytesIO()
    wb.save(crudo)
    res = getattr(wb, "_resultados", {})
    if not res:
        crudo.seek(0)
        return crudo
    por_hoja = {}
    for (titulo, celda), v in res.items():
        por_hoja.setdefault(titulo, {})[celda] = v
    rutas = {f"xl/worksheets/sheet{i}.xml": ws.title for i, ws in enumerate(wb.worksheets, 1)}
    zin = zipfile.ZipFile(BytesIO(crudo.getvalue()))
    salida = BytesIO()
    with zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            datos = zin.read(item.filename)
            vals = por_hoja.get(rutas.get(item.filename))
            if vals:
                xml = datos.decode("utf-8")

                def poner(m):
                    attrs, formula = m.group(1), m.group(2)
                    ref = re.search(r'\br="([A-Z]+\d+)"', attrs)
                    if not ref or ref.group(1) not in vals:
                        return m.group(0)
                    v = vals[ref.group(1)]
                    attrs = re.sub(r'\st="[^"]*"', "", attrs)
                    if isinstance(v, str):
                        return f'<c{attrs} t="str">{formula}<v>{escape(v)}</v></c>'
                    return f"<c{attrs}>{formula}<v>{float(v or 0)!r}</v></c>"
                xml = re.sub(r"<c(\s[^>]*)>(<f>.*?</f>)(?:<v>.*?</v>|<v\s*/>)?</c>", poner, xml)
                datos = xml.encode("utf-8")
            zout.writestr(item, datos)
    salida.seek(0)
    return salida


def estado(p):
    if p.virtual:
        return "Virtual"
    if (p.stock or 0) <= 0:
        return "Agotado"
    if p.bajo_minimo:
        return "Bajo mínimo"
    return "Con stock"


def _columnas(ve_costos):
    """(título, ancho, formato, función que saca el valor). Los costos solo salen si el usuario puede verlos."""
    cols = [
        ("Código interno", 13, "@", lambda p, x: p.codigo_interno or ""),
        ("Código proveedor", 22, "@", lambda p, x: p.codigo or ""),
        ("Código de barras", 16, "@", lambda p, x: p.codigo_barras or ""),
        ("Nombre", 44, None, lambda p, x: p.nombre),
        ("Descripción", 40, None, lambda p, x: p.descripcion or ""),
        ("Categoría", 18, None, lambda p, x: p.categoria.nombre if p.categoria else ""),
        ("Marca", 14, None, lambda p, x: p.marca or ""),
        ("Referencia", 14, None, lambda p, x: p.referencia or ""),
        ("Compatibilidad / medida", 36, None, lambda p, x: p.compatibilidad or ""),
        ("Equivalencias", 40, None, lambda p, x: "; ".join(p.lista_equivalencias)),
        ("Ubicación", 11, None, lambda p, x: p.ubicacion or ""),
        ("Unidad", 9, None, lambda p, x: p.unidad or ""),
        ("Bodega", 10, None, lambda p, x: "Virtual" if p.virtual else "Real"),
        ("Estado", 13, None, lambda p, x: estado(p)),
        ("Stock", 9, CANT, lambda p, x: 0 if p.virtual else (p.stock or 0)),
        ("Apartado web", 10, CANT, lambda p, x: x["reservado"].get(p.id, 0)),
        ("Vendido por surtir", 11, CANT, lambda p, x: x["por_surtir"].get(p.id, 0)),
        ("Stock mínimo", 10, CANT, lambda p, x: p.stock_minimo or 0),
    ]
    if ve_costos:
        cols += [
            ("Costo promedio", 13, PESOS, lambda p, x: p.costo_promedio or 0),
            ("Costo virtual", 13, PESOS, lambda p, x: p.costo_virtual or 0),
            ("Último costo", 13, PESOS, lambda p, x: p.ultimo_costo or 0),
            ("Valor inventario", 15, PESOS, None),  # fórmula: Stock × Costo promedio
        ]
    cols += [
        ("Precio detal", 13, PESOS, lambda p, x: p.precio_detal or 0),
        ("Precio mayor", 13, PESOS, lambda p, x: p.precio_mayor or 0),
        ("Precio taller", 13, PESOS, lambda p, x: p.precio_taller or 0),
    ]
    if ve_costos:
        cols.append(("Margen detal %", 11, PCT, lambda p, x: round(p.margen_detal, 1) if p.margen_detal is not None else None))
    cols += [
        ("IVA %", 7, '0"%"', lambda p, x: p.iva_pct or 0),
        ("En tienda web", 9, None, lambda p, x: "SI" if p.en_tienda else "NO"),
        ("Activo", 8, None, lambda p, x: "SI" if p.activo else "NO"),
    ]
    return cols


# Al volver a subir el Excel estas columnas no cambian nada (son informativas). Encabezado gris.
SOLO_LECTURA = {
    "Código interno": "Lo pone la app y no se cambia. Sirve para reconocer el repuesto al subir el archivo. "
                      "Déjalo vacío en las filas nuevas.",
    "Estado": "Informativo.", "Apartado web": "Informativo.", "Vendido por surtir": "Informativo.",
    "Último costo": "Informativo.", "Valor inventario": "Informativo (Stock × Costo promedio).",
    "Margen detal %": "Informativo.",
}
NOTAS = {
    "Stock": "Solo cuenta en repuestos NUEVOS (inventario inicial). Para corregir existencias usa Ajustes o Compras.",
    "Costo promedio": "Solo cuenta en repuestos NUEVOS con stock (costo de cada unidad).",
    "Costo virtual": "Para la bodega virtual: lo que te costaría comprarlo.",
    "Bodega": "Real o Virtual.",
    "Código proveedor": "Código de fábrica o del proveedor. Se puede cambiar.",
    "Activo": "NO = se archiva (deja de salir en la caja y la tienda).",
}


def _encabezado(ws, titulos, anchos, fila=3):
    from openpyxl.comments import Comment
    borde = Border(bottom=Side(style="thin", color=NEGRO))
    for i, (t, w) in enumerate(zip(titulos, anchos), 1):
        c = ws.cell(row=fila, column=i, value=t)
        c.font = Font(name=F, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="7A7A72" if t in SOLO_LECTURA else NEGRO)
        nota = SOLO_LECTURA.get(t) or NOTAS.get(t)
        if nota and ws.title != "Movimientos":
            c.comment = Comment(nota, "Moto Speed")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = borde
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[fila].height = 30


def _titulo(ws, texto, sub, ncols):
    ws["A1"] = texto
    ws["A1"].font = Font(name=F, bold=True, size=14)
    ws["A2"] = sub
    ws["A2"].font = Font(name=F, italic=True, color="666666")
    ws.sheet_view.showGridLines = False


def _hoja_productos(wb, nombre, titulo, sub, productos, cols, extra):
    ws = wb.create_sheet(nombre)
    _titulo(ws, titulo, sub, len(cols))
    _encabezado(ws, [c[0] for c in cols], [c[1] for c in cols])
    idx = {c[0]: i for i, c in enumerate(cols, 1)}
    fila = 4
    sumas = {"Stock": 0.0, "Vendido por surtir": 0.0, "Valor inventario": 0.0}
    for p in productos:
        for i, (t, _, fmt, fn) in enumerate(cols, 1):
            if fn is None:   # Valor inventario
                st, cp = get_column_letter(idx["Stock"]), get_column_letter(idx["Costo promedio"])
                v = f"=MAX({st}{fila},0)*{cp}{fila}"
                c = _fx(ws, fila, i, v, max(p.stock or 0, 0) * (p.costo_promedio or 0))
            else:
                v = fn(p, extra)
                c = ws.cell(row=fila, column=i, value=v)
            c.font = Font(name=F, color=ROJO if (t == "Estado" and v in ("Agotado", "Bajo mínimo")) else NEGRO,
                          bold=(t == "Código interno"))
            if fmt:
                c.number_format = fmt
        for t in sumas:
            if t in idx:
                x = ws.cell(row=fila, column=idx[t]).value
                sumas[t] += (max(p.stock or 0, 0) * (p.costo_promedio or 0)) if t == "Valor inventario" else (x if isinstance(x, (int, float)) else 0)
        fila += 1
    ultima = fila - 1
    if ultima >= 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(len(cols))}{ultima}"
        # totales que siguen los filtros (SUBTOTAL ignora filas ocultas por el filtro)
        ws.cell(row=fila + 1, column=1, value="Totales (filas visibles)").font = Font(name=F, bold=True)
        for t in ("Stock", "Vendido por surtir", "Valor inventario"):
            if t in idx:
                L = get_column_letter(idx[t])
                c = _fx(ws, fila + 1, idx[t], f"=SUBTOTAL(109,{L}4:{L}{ultima})", sumas[t])
                c.font = Font(name=F, bold=True)
                c.number_format = PESOS if t == "Valor inventario" else CANT
        _fx(ws, fila + 1, idx["Nombre"], f"=SUBTOTAL(103,D4:D{ultima})&\" repuesto(s)\"", f"{ultima - 3} repuesto(s)").font = Font(name=F, bold=True)
    else:
        ws.cell(row=4, column=1, value="(sin repuestos en esta lista)").font = Font(name=F, italic=True, color="666666")
    ws.freeze_panes = "E4"
    return ws


def _hoja_movimientos(wb, movimientos, ve_costos, desde, hasta):
    ws = wb.create_sheet("Movimientos")
    _titulo(ws, "Entradas y salidas de inventario (kardex)",
            f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} · cantidad positiva = entra, negativa = sale", 0)
    cols = [("Fecha", 17), ("Código interno", 13), ("Código proveedor", 20), ("Repuesto", 40), ("Movimiento", 22),
            ("Entra", 9), ("Sale", 9), ("Saldo", 9), ("Documento", 16), ("Usuario", 16), ("Nota", 36)]
    if ve_costos:
        cols[8:8] = [("Costo unit.", 12), ("Costo prom. después", 14)]
    _encabezado(ws, [c[0] for c in cols], [c[1] for c in cols])
    fila = 4
    for m in movimientos:
        p = m.producto
        vals = [m.fecha, p.codigo_interno or "", p.codigo or "", p.nombre, TIPOS_MOV.get(m.tipo, m.tipo),
                m.cantidad if m.cantidad > 0 else None, -m.cantidad if m.cantidad < 0 else None, m.saldo]
        fmts = ["dd/mm/yyyy hh:mm", "@", "@", None, None, CANT, CANT, CANT]
        if ve_costos:
            vals += [m.costo_unitario, m.costo_promedio]
            fmts += [PESOS, PESOS]
        vals += [m.documento or "", m.usuario.nombre if m.usuario else "", m.nota or ""]
        fmts += [None, None, None]
        for i, (v, fmt) in enumerate(zip(vals, fmts), 1):
            c = ws.cell(row=fila, column=i, value=v)
            c.font = Font(name=F)
            if fmt:
                c.number_format = fmt
        fila += 1
    if fila > 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(len(cols))}{fila - 1}"
    else:
        ws.cell(row=4, column=1, value="(sin movimientos en el periodo)").font = Font(name=F, italic=True, color="666666")
    ws.freeze_panes = "E4"


def plantilla(ve_costos=True):
    """Excel vacío con el mismo formato del que descarga la app (hoja «Inventario»), para subir repuestos."""
    wb = Workbook()
    wb.remove(wb.active)
    cols = _columnas(ve_costos)
    ws = _hoja_productos(wb, "Inventario", "Moto Speed · Plantilla de repuestos",
                         "Una fila por repuesto. Obligatorio en nuevos: Nombre y Precio detal. Deja vacío el Código "
                         "interno: la app lo asigna. Columnas grises = informativas. Borra la fila de ejemplo.",
                         [], cols, {"reservado": {}, "por_surtir": {}})
    ej = {"Código proveedor": "EJEMPLO-001", "Nombre": "Kit de arrastre 428 (borrar esta fila)",
          "Descripción": "Kit completo: piñón, corona y cadena", "Categoría": "Transmisión", "Marca": "Riffel",
          "Referencia": "KA-428", "Compatibilidad / medida": "Boxer 100, CT 100", "Ubicación": "E2-C3",
          "Unidad": "kit", "Bodega": "Real", "Stock": 3, "Stock mínimo": 2, "Costo promedio": 85000,
          "Precio detal": 129000, "Precio mayor": 115000, "Precio taller": 120000, "IVA %": 0,
          "En tienda web": "SI", "Activo": "SI"}
    for i, (t, _, fmt, _fn) in enumerate(cols, 1):
        c = ws.cell(row=4, column=i, value=ej.get(t))
        c.font = Font(name=F, italic=True, color="666666")
        if fmt:
            c.number_format = fmt
    return _guardar(wb)


def inventario_excel(productos, reservado, por_surtir, movimientos, ve_costos, cfg, desde, hasta):
    wb = Workbook()
    wb.remove(wb.active)
    cols = _columnas(ve_costos)
    extra = {"reservado": reservado, "por_surtir": por_surtir}
    hoy = ahora().strftime("%d/%m/%Y %I:%M %p")
    neg = (cfg.nombre or "Moto Speed").upper()

    virtuales = [p for p in productos if p.virtual]
    reales = [p for p in productos if not p.virtual and (p.stock or 0) > 0]
    alertas = [p for p in productos if not p.virtual and ((p.stock or 0) <= 0 or p.bajo_minimo)]

    # Resumen
    ws = wb.create_sheet("Resumen")
    _titulo(ws, f"{neg} · Inventario", f"Generado el {hoy}", 2)
    filas = [("Repuestos en total", len(productos), CANT),
             ("Con inventario (bodega real)", len(reales), CANT),
             ("Bodega virtual", len(virtuales), CANT),
             ("Bajo mínimo o agotados", len(alertas), CANT),
             ("Unidades en bodega real", sum(max(p.stock or 0, 0) for p in productos if not p.virtual), CANT),
             ("Unidades virtuales vendidas por surtir", sum(por_surtir.values()), CANT)]
    if ve_costos:
        filas.append(("Valor del inventario al costo promedio",
                      ("=SUM('Con inventario'!{L}4:{L}{n})".format(L=get_column_letter([c[0] for c in cols].index("Valor inventario") + 1),
                                                                     n=len(reales) + 3) if reales else 0), PESOS))
    for i, (t, v, fmt) in enumerate(filas, 4):
        ws.cell(row=i, column=1, value=t).font = Font(name=F)
        if isinstance(v, str) and v.startswith("="):
            c = _fx(ws, i, 2, v, sum(max(p.stock or 0, 0) * (p.costo_promedio or 0) for p in reales))
        else:
            c = ws.cell(row=i, column=2, value=v)
        c.font = Font(name=F, bold=True)
        c.number_format = fmt
    ws.cell(row=i + 2, column=1, value="Hojas: Inventario (todo) · Bodega virtual · Con inventario · "
                                        "Bajo mínimo y agotados · Movimientos").font = Font(name=F, italic=True, color="666666")
    ws.column_dimensions["A"].width = 42
    ws.column_dimensions["B"].width = 18

    _hoja_productos(wb, "Inventario", f"{neg} · Inventario completo", f"Todos los repuestos activos · {hoy}",
                    productos, cols, extra)
    _hoja_productos(wb, "Bodega virtual", "Bodega virtual",
                    "Se venden sin tener unidades; pasan a la bodega real cuando se compran", virtuales, cols, extra)
    _hoja_productos(wb, "Con inventario", "Con inventario (bodega real)", "Repuestos con unidades físicas", reales, cols, extra)
    _hoja_productos(wb, "Bajo mínimo y agotados", "Bajo mínimo y agotados", "Para pedir al proveedor", alertas, cols, extra)
    _hoja_movimientos(wb, movimientos, ve_costos, desde, hasta)

    return _guardar(wb)


def inversion_excel(r, cfg, url_soporte):
    """Inversión inicial: resumen, detalle con soportes, aportes y participación de socios."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    neg = (cfg.nombre or "Moto Speed").upper()
    _titulo(ws, f"{neg} · Inversión inicial", f"Generado el {ahora():%d/%m/%Y %I:%M %p}", 2)
    fila = 4

    def par(t, v, fmt=PESOS, negrita=False):
        nonlocal fila
        ws.cell(row=fila, column=1, value=t).font = Font(name=F, bold=negrita)
        c = _fx(ws, fila, 2, v, sum(i.valor for i in r["invs"])) if isinstance(v, str) and v.startswith("=") else ws.cell(row=fila, column=2, value=v)
        c.font = Font(name=F, bold=True)
        if fmt:
            c.number_format = fmt
        fila += 1

    ndet = len(r["invs"])
    par("Total invertido", f"=SUM(Detalle!E4:E{ndet + 3})" if ndet else 0, negrita=True)
    for t, k in (("Activos (duran años)", "activo"), ("Gastos preoperativos", "gasto"), ("Inventario", "inventario")):
        par("   " + t, r["por_tipo"].get(k, 0))
    if cfg.fecha_apertura:
        par("Fecha de apertura", cfg.fecha_apertura, "dd/mm/yyyy")
    if r["rec"]:
        par("Ganancia neta desde la apertura", r["rec"]["neta"])
        par("Recuperado de la inversión", r["rec"]["pct"] / 100, "0.0%")
    fila += 1
    ws.cell(row=fila, column=1, value="Por categoría").font = Font(name=F, bold=True)
    fila += 1
    for k, v in r["por_cat"]:
        par(k, v)
    ws.column_dimensions["A"].width = 42
    ws.column_dimensions["B"].width = 18

    d = wb.create_sheet("Detalle")
    _titulo(d, "Detalle de la inversión inicial", "Cada cosa que se pagó para montar el negocio", 0)
    cols = [("Fecha", 12), ("Concepto", 40), ("Categoría", 26), ("Tipo", 18), ("Valor", 14), ("Pagó", 20),
            ("Proveedor", 22), ("Medio", 14), ("Nota", 30), ("Soporte", 14), ("Hace parte de", 26)]
    _encabezado(d, [c[0] for c in cols], [c[1] for c in cols])
    from models import TIPOS_INVERSION
    for n_, i in enumerate(r["invs"], 4):
        vals = [i.fecha, i.concepto, i.categoria, TIPOS_INVERSION.get(i.tipo, i.tipo), i.valor,
                i.pago_txt, i.proveedor or "", i.medio or "", i.nota or ""]
        for k, v in enumerate(vals, 1):
            c = d.cell(row=n_, column=k, value=v)
            c.font = Font(name=F)
        d.cell(row=n_, column=1).number_format = "dd/mm/yyyy"
        d.cell(row=n_, column=5).number_format = PESOS
        if i.soportes or i.soporte_v:
            n_s = len(i.soportes) or 1
            c = d.cell(row=n_, column=10, value="Ver soporte" if n_s == 1 else f"Ver soportes ({n_s})")
            c.hyperlink = url_soporte.replace("/0/", f"/{i.id}/")
            c.font = Font(name=F, color="0563C1", underline="single")
        if i.conjunto:
            d.cell(row=n_, column=11, value=i.conjunto).font = Font(name=F)
    if ndet:
        d.auto_filter.ref = f"A3:K{ndet + 3}"
        c = d.cell(row=ndet + 5, column=4, value="Total")
        c.font = Font(name=F, bold=True)
        c = _fx(d, ndet + 5, 5, f"=SUBTOTAL(109,E4:E{ndet + 3})", sum(i.valor for i in r["invs"]))
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
    d.freeze_panes = "C4"

    s = wb.create_sheet("Socios")
    _titulo(s, "Lo que puso cada socio", "Aportes al fondo común + compras que pagó directamente", 0)
    _encabezado(s, ["Socio", "Documento", "Aportes en dinero", "Compras que pagó", "Total", "Participación"],
                [26, 16, 18, 18, 16, 14])
    nsoc = len(r["por_socio"])
    for n_, x in enumerate(r["por_socio"], 4):
        vals = [x["socio"].nombre, x["socio"].documento or "", x["aportes"], x["pagos"], f"=C{n_}+D{n_}",
                f"=IF(SUM($E$4:$E${nsoc + 3})=0,0,E{n_}/SUM($E$4:$E${nsoc + 3}))"]
        calc = {5: x["aportes"] + x["pagos"], 6: x["pct"] / 100}
        for k, v in enumerate(vals, 1):
            c = _fx(s, n_, k, v, calc[k]) if k in calc else s.cell(row=n_, column=k, value=v)
            c.font = Font(name=F)
            c.number_format = PESOS if k in (3, 4, 5) else ("0.0%" if k == 6 else "General")
    s.cell(row=nsoc + 5, column=1, value="Fondo común sin gastar").font = Font(name=F, bold=True)
    c = s.cell(row=nsoc + 5, column=5, value=r["fondo"])
    c.font = Font(name=F, bold=True)
    c.number_format = PESOS

    a = wb.create_sheet("Aportes")
    _titulo(a, "Aportes en dinero al fondo común", "", 0)
    _encabezado(a, ["Fecha", "Socio", "Valor", "Medio", "Nota"], [12, 26, 16, 16, 36])
    for n_, x in enumerate(r["aportes"], 4):
        for k, v in enumerate([x.fecha, x.socio.nombre, x.valor, x.medio or "", x.nota or ""], 1):
            c = a.cell(row=n_, column=k, value=v)
            c.font = Font(name=F)
        a.cell(row=n_, column=1).number_format = "dd/mm/yyyy"
        a.cell(row=n_, column=3).number_format = PESOS

    return _guardar(wb)


def _periodo_txt(r):
    if r["desde"] and r["hasta"]:
        return f"Del {r['desde']:%d/%m/%Y} al {r['hasta']:%d/%m/%Y}"
    if r["desde"]:
        return f"Desde el {r['desde']:%d/%m/%Y}"
    if r["hasta"]:
        return f"Hasta el {r['hasta']:%d/%m/%Y}"
    return "Todos los aportes"


def aportes_excel(r, cfg, sencillo=False):
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen por socio"
    neg = (cfg.nombre or "Moto Speed").upper()
    sub = _periodo_txt(r) + (f" · {r['socio'].nombre}" if r["socio"] else "") + f" · generado {ahora():%d/%m/%Y %I:%M %p}"
    # primera hoja: listado sencillo (cada aporte una vez, los socios y el valor total)
    ls = wb.create_sheet("Listado de aportes", 0)
    _titulo(ls, f"{neg} · Aportes de los socios", sub, 0)
    gc = r["grupos_cols"]
    ng = len(gc)
    cv = 5 + ng   # columna del total
    _encabezado(ls, ["Fecha", "Concepto", "Detalle", "Socios"] + gc + ["Total"], [12, 44, 38, 34] + [18] * ng + [16])
    fila = 4
    for x in r["sencillo"]:
        vals = [x["fecha"], x["concepto"], " · ".join(z for z in [x["tipo"], x["detalle"], x["folio"]] if z), "\n".join(x["socios"])]
        vals += [x["por_grupo"].get(g) or None for g in gc]
        for k, v in enumerate(vals, 1):
            c = ls.cell(row=fila, column=k, value=v)
            c.font = Font(name=F, bold=(k == 2))
            c.alignment = Alignment(vertical="center", wrap_text=k in (2, 3, 4))
            if k > 4:
                c.number_format = PESOS
        if ng:
            c = _fx(ls, fila, cv, f"=SUM(E{fila}:{get_column_letter(cv - 1)}{fila})", x["valor"])
        else:
            c = ls.cell(row=fila, column=cv, value=x["valor"])
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
        c.alignment = Alignment(vertical="center")
        ls.cell(row=fila, column=1).number_format = "dd/mm/yyyy"
        ls.cell(row=fila, column=1).alignment = Alignment(vertical="center")
        fila += 1
    if r["sencillo"]:
        ls.auto_filter.ref = f"A3:{get_column_letter(cv)}{fila - 1}"
        c = ls.cell(row=fila, column=4, value="TOTAL")
        c.font = Font(name=F, bold=True)
        for k in range(5, cv + 1):
            L = get_column_letter(k)
            val = r["total_sencillo"] if k == cv else r["tot_grupo"].get(gc[k - 5], 0)
            c = _fx(ls, fila, k, f"=SUBTOTAL(109,{L}4:{L}{fila - 1})", val)
            c.font = Font(name=F, bold=True)
            c.number_format = PESOS
        for k in range(1, cv + 1):
            ls.cell(row=fila, column=k).fill = PatternFill("solid", fgColor="FFF3C4")
        if ng > 1 and r["total_sencillo"]:
            ls.cell(row=fila + 1, column=4, value="Participación").font = Font(name=F, color="666666")
            for k in range(5, cv + 1):
                L = get_column_letter(k)
                val = 1 if k == cv else r["tot_grupo"].get(gc[k - 5], 0) / r["total_sencillo"]
                c = _fx(ls, fila + 1, k, f"=IF(${get_column_letter(cv)}${fila}=0,0,{L}{fila}/${get_column_letter(cv)}${fila})", val)
                c.font = Font(name=F, color="666666")
                c.number_format = "0.0%"
    else:
        ls.cell(row=4, column=1, value="Sin aportes en el periodo").font = Font(name=F, italic=True)
    ls.freeze_panes = "A4"
    wb.active = 0

    _titulo(ws, f"{neg} · Reporte de aportes de socios", sub, 0)
    _encabezado(ws, ["Socio", "Cédula / NIT", "Puesto en el periodo", "Aportes en dinero (total)", "Compras que pagó (total)",
                     "Total puesto", "Participación"], [28, 16, 18, 20, 20, 16, 14])
    n = len(r["socios"])
    for i, x in enumerate(r["socios"], 4):
        vals = [x["socio"].nombre, x["socio"].documento or "", x["periodo"], x["aportes"], x["pagos"], f"=D{i}+E{i}", x["pct"] / 100]
        for k, v in enumerate(vals, 1):
            c = _fx(ws, i, k, v, x["aportes"] + x["pagos"]) if k == 6 else ws.cell(row=i, column=k, value=v)
            c.font = Font(name=F, bold=(k == 1))
            c.number_format = PESOS if 3 <= k <= 6 else ("0.0%" if k == 7 else "General")
    if n:
        fila = n + 4
        ws.cell(row=fila, column=1, value="TOTAL").font = Font(name=F, bold=True)
        tot = {3: sum(x["periodo"] for x in r["socios"]), 4: sum(x["aportes"] for x in r["socios"]),
               5: sum(x["pagos"] for x in r["socios"]), 6: sum(x["aportes"] + x["pagos"] for x in r["socios"])}
        for k, L in ((3, "C"), (4, "D"), (5, "E"), (6, "F")):
            c = _fx(ws, fila, k, f"=SUM({L}4:{L}{fila - 1})", tot[k])
            c.font = Font(name=F, bold=True)
            c.number_format = PESOS
        ws.cell(row=fila + 2, column=1, value="Fondo común: aportado − gastado").font = Font(name=F)
        c = ws.cell(row=fila + 2, column=6, value=r["fondo"])
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
        ws.cell(row=fila + 3, column=1, value="Total invertido en el negocio").font = Font(name=F)
        c = ws.cell(row=fila + 3, column=6, value=r["total_invertido"])
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
        ws.cell(row=fila + 5, column=1, value="La participación sale de lo que cada socio puso (aportes + compras que pagó). "
                                              "Es una referencia: vale lo que los socios acordaron por escrito.").font = Font(name=F, italic=True, color="666666")

    pc = wb.create_sheet("Por concepto")
    _titulo(pc, "Relación por concepto: en qué se fue lo que puso cada socio", sub, 0)
    cols = r["cols"]
    _encabezado(pc, ["Concepto"] + [so.nombre for so in cols] + ["Total"], [52] + [18] * len(cols) + [18])
    fila, filas_cat = 4, []
    ultima = get_column_letter(len(cols) + 2)
    for c in r["por_concepto"]:
        filas_cat.append(fila)
        pc.cell(row=fila, column=1, value=c["concepto"]).font = Font(name=F, bold=True)
        for k, so in enumerate(cols, 2):
            v = c["por_socio"].get(so.id, 0)
            x = pc.cell(row=fila, column=k, value=v or None)
            x.font = Font(name=F, bold=True)
            x.number_format = PESOS
        x = _fx(pc, fila, len(cols) + 2, f"=SUM(B{fila}:{get_column_letter(len(cols) + 1)}{fila})", c["total"])
        x.font = Font(name=F, bold=True)
        x.number_format = PESOS
        for k in range(1, len(cols) + 3):
            pc.cell(row=fila, column=k).fill = PatternFill("solid", fgColor="F6F4EE")
        fila += 1
        for it in c["lineas"]:
            pc.cell(row=fila, column=1, value=f"    {it['fecha']:%d/%m/%Y} · {it['concepto']}").font = Font(name=F, color="555555")
            for k, so in enumerate(cols, 2):
                v = it["por_socio"].get(so.id, 0)
                x = pc.cell(row=fila, column=k, value=v or None)
                x.font = Font(name=F, color="555555")
                x.number_format = PESOS
            x = pc.cell(row=fila, column=len(cols) + 2, value=it["total"])
            x.font = Font(name=F, color="555555")
            x.number_format = PESOS
            fila += 1
    if filas_cat:
        pc.cell(row=fila + 1, column=1, value="TOTAL").font = Font(name=F, bold=True)
        for k in range(2, len(cols) + 3):
            L = get_column_letter(k)
            x = _fx(pc, fila + 1, k, "=" + "+".join(f"{L}{f}" for f in filas_cat),
                    r["total_periodo"] if k == len(cols) + 2 else r["en_periodo"].get(cols[k - 2].id, 0))
            x.font = Font(name=F, bold=True)
            x.number_format = PESOS
            x.fill = PatternFill("solid", fgColor="FFF3C4")
        pc.cell(row=fila + 1, column=1).fill = PatternFill("solid", fgColor="FFF3C4")
    pc.freeze_panes = "B4"

    d = wb.create_sheet("Detalle de aportes")
    _titulo(d, "Detalle: cada aporte de cada socio", sub, 0)
    _encabezado(d, ["Socio", "Fecha", "Tipo", "Recibo", "Concepto", "Medio", "Valor"], [28, 12, 20, 11, 44, 16, 16])
    fila, subtot = 4, []
    for g in r["grupos"]:
        ini = fila
        for m in g["movs"]:
            vals = [g["socio"].nombre, m["fecha"], m["tipo"], m["folio"], m["concepto"], m["medio"], m["valor"]]
            for k, v in enumerate(vals, 1):
                d.cell(row=fila, column=k, value=v).font = Font(name=F)
            d.cell(row=fila, column=2).number_format = "dd/mm/yyyy"
            d.cell(row=fila, column=7).number_format = PESOS
            fila += 1
        c = d.cell(row=fila, column=5, value=f"Total {g['socio'].nombre}")
        c.font = Font(name=F, bold=True)
        c = _fx(d, fila, 7, f"=SUM(G{ini}:G{fila - 1})", g["total"])
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
        for k in range(1, 8):
            d.cell(row=fila, column=k).fill = PatternFill("solid", fgColor="FFF3C4")
        subtot.append(f"G{fila}")
        fila += 2
    if subtot:
        c = d.cell(row=fila, column=5, value="TOTAL DE TODOS LOS SOCIOS")
        c.font = Font(name=F, bold=True)
        c = _fx(d, fila, 7, "=" + "+".join(subtot), r["total_periodo"])
        c.font = Font(name=F, bold=True)
        c.number_format = PESOS
    else:
        d.cell(row=4, column=1, value="Sin aportes en el periodo").font = Font(name=F, italic=True)
    d.freeze_panes = "A4"
    if sencillo:   # solo el listado: cada aporte, los socios y el valor total
        for h in list(wb.worksheets):
            if h.title != "Listado de aportes":
                wb.remove(h)
        wb.active = 0
    return _guardar(wb)


def aportes_pdf(r, cfg, logo_path, sencillo=False):
    """PDF tamaño carta del reporte de aportes, con firmas de los socios."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage

    def p(v):
        return "$ " + f"{round(v or 0):,.0f}".replace(",", ".")
    NEGRO, AMA, ROJO, GRIS = colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C"), colors.HexColor("#6E6A60")
    st = {
        "t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=NEGRO),
        "s": ParagraphStyle("s", fontName="Helvetica", fontSize=9, leading=12, textColor=GRIS),
        "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11.5, leading=14, textColor=NEGRO, spaceBefore=10, spaceAfter=5),
        "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8.5, leading=10.5),
        "n": ParagraphStyle("n", fontName="Helvetica-Oblique", fontSize=8, leading=10, textColor=GRIS),
    }
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=1.6 * cm, rightMargin=1.6 * cm, topMargin=1.4 * cm, bottomMargin=1.5 * cm,
                            title="Reporte de aportes de socios", author=cfg.nombre or "Moto Speed")
    story = []

    # encabezado: logo + datos del negocio
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255))
        fondo.alpha_composite(im)
        lb = BytesIO()
        fondo.convert("RGB").save(lb, "PNG")
        lb.seek(0)
        ancho = 5.2 * cm
        logo = RLImage(lb, width=ancho, height=ancho * im.height / im.width)
    except Exception:
        logo = Paragraph(cfg.nombre or "Moto Speed", st["t"])
    datos = "<br/>".join(x for x in [f"<b>{(cfg.nombre or 'Moto Speed').upper()}</b>", f"NIT {cfg.nit}" if cfg.nit else "",
                                     cfg.direccion or "", " · ".join(z for z in [cfg.ciudad or "", f"Tel. {cfg.telefono}" if cfg.telefono else ""] if z)] if x)
    enc = Table([[logo, Paragraph(datos, ParagraphStyle("d", fontName="Helvetica", fontSize=9, leading=12, alignment=2))]],
                colWidths=[7 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story += [enc, Spacer(1, 6)]
    franja = Table([[""]], colWidths=[doc.width], rowHeights=[4])
    franja.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), AMA), ("LINEBELOW", (0, 0), (-1, -1), 2, ROJO)]))
    story += [franja, Spacer(1, 10)]
    story.append(Paragraph("REPORTE DE APORTES DE SOCIOS", st["t"]))
    story.append(Paragraph(_periodo_txt(r) + (f" · {r['socio'].nombre}" if r["socio"] else "")
                           + f" · generado el {ahora():%d/%m/%Y %I:%M %p}", st["s"]))

    def tabla(filas, anchos, num_desde, total=False):
        t = Table(filas, colWidths=anchos, repeatRows=1)
        estilo = [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("FONT", (0, 1), (-1, -1), "Helvetica", 8.5),
                  ("BACKGROUND", (0, 0), (-1, 0), NEGRO), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                  ("ALIGN", (num_desde, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                  ("ROWBACKGROUNDS", (0, 1), (-1, -2 if total else -1), [colors.white, colors.HexColor("#F6F4EE")]),
                  ("LINEBELOW", (0, 0), (-1, -1), .25, colors.HexColor("#DDD8CC")),
                  ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
        if total:
            estilo += [("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 9), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF3C4")),
                       ("LINEABOVE", (0, -1), (-1, -1), 1.2, NEGRO)]
        t.setStyle(TableStyle(estilo))
        return t

    if sencillo:
        # listado sencillo: cada aporte una vez, los socios, cuánto puso cada pareja y el valor total
        gc = r["grupos_cols"]
        story.append(Paragraph(f"Aportes ({len(r['sencillo'])})", st["h"]))
        hp = ParagraphStyle("hp", fontName="Helvetica-Bold", fontSize=7.5, leading=9, textColor=colors.white, alignment=2)
        filas = [["Fecha", "Concepto", "Socios"] + [Paragraph(g, hp) for g in gc] + ["Total"]]
        for x in r["sencillo"]:
            sub_ = " · ".join(z for z in [x["tipo"], x["detalle"], x["folio"]] if z)
            filas.append([x["fecha"].strftime("%d/%m/%Y"), Paragraph(f"<b>{x['concepto']}</b><br/><font color='#6E6A60' size='7'>{sub_}</font>", st["c"]),
                          Paragraph("<br/>".join(x["socios"]), ParagraphStyle("so", parent=st["c"], fontSize=7.5, leading=9.5))]
                         + [p(x["por_grupo"].get(g, 0)) if x["por_grupo"].get(g) else "" for g in gc] + [p(x["valor"])])
        if len(filas) == 1:
            filas.append(["", "Sin aportes en el periodo", ""] + [""] * len(gc) + [""])
        filas.append(["", "TOTAL", ""] + [p(r["tot_grupo"].get(g, 0)) for g in gc] + [p(r["total_sencillo"])])
        if len(gc) > 1 and r["total_sencillo"]:
            filas.append(["", "Participación", ""] + [f"{r['tot_grupo'].get(g, 0) / r['total_sencillo'] * 100:.1f} %".replace(".", ",") for g in gc] + ["100 %"])
        w_g = 2.3 * cm
        w_c = doc.width - 1.8 * cm - 4.6 * cm - w_g * len(gc) - 2.3 * cm
        t = tabla(filas, [1.8 * cm, w_c, 4.6 * cm] + [w_g] * len(gc) + [2.3 * cm], 3, total=True)
        if len(gc) > 1 and r["total_sencillo"]:
            t.setStyle(TableStyle([("FONT", (0, -2), (-1, -2), "Helvetica-Bold", 9), ("BACKGROUND", (0, -2), (-1, -2), colors.HexColor("#FFF3C4")),
                                   ("LINEABOVE", (0, -2), (-1, -2), 1.2, NEGRO), ("BACKGROUND", (0, -1), (-1, -1), colors.white),
                                   ("FONT", (0, -1), (-1, -1), "Helvetica", 8), ("TEXTCOLOR", (0, -1), (-1, -1), GRIS),
                                   ("LINEABOVE", (0, -1), (-1, -1), .25, colors.HexColor("#DDD8CC"))]))
        story.append(t)
    else:
        # resumen por socio
        story.append(Paragraph("Resumen por socio", st["h"]))
        filas = [["Socio", "Cédula", "Puesto en\nel periodo", "Aportes en\ndinero (total)", "Compras que\npagó (total)", "Total puesto", "%"]]
        for x in r["socios"]:
            filas.append([Paragraph(f"<b>{x['socio'].nombre}</b>", st["c"]), x["socio"].documento or "", p(x["periodo"]), p(x["aportes"]),
                          p(x["pagos"]), p(x["total"]), f"{x['pct']:.1f} %".replace(".", ",")])
        filas.append(["TOTAL", "", p(sum(x["periodo"] for x in r["socios"])), p(sum(x["aportes"] for x in r["socios"])),
                      p(sum(x["pagos"] for x in r["socios"])), p(sum(x["total"] for x in r["socios"])),
                      "100 %" if not r["socio"] else ""])
        story.append(tabla(filas, [4.6 * cm, 2.3 * cm, 2.4 * cm, 2.5 * cm, 2.5 * cm, 2.4 * cm, 1.5 * cm], 2, total=True))
        story.append(Spacer(1, 6))
        story.append(Paragraph(f"Total invertido en el negocio: <b>{p(r['total_invertido'])}</b> · Fondo común: aportado "
                               f"{p(r['total_aportes'])}, gastado {p(r['del_fondo'])}, "
                               f"{'sin gastar' if r['fondo'] >= 0 else 'faltante'} <b>{p(abs(r['fondo']))}</b>.", st["s"]))

        # relación por concepto
        cols = r["cols"]
        if r["por_concepto"]:
            story.append(Paragraph("Relación por concepto", st["h"]))
            ancho_c = max(1.9 * cm, min(2.6 * cm, (doc.width - 6.2 * cm - 2.3 * cm) / max(len(cols), 1)))
            filas = [["Concepto"] + [Paragraph(f"<b>{so.nombre}</b>", ParagraphStyle("hc", fontName="Helvetica-Bold", fontSize=7.5, leading=9,
                                                                                      textColor=colors.white, alignment=2)) for so in cols] + ["Total"]]
            negritas = []
            for c in r["por_concepto"]:
                negritas.append(len(filas))
                filas.append([Paragraph(f"<b>{c['concepto']}</b>", st["c"])] + [p(c["por_socio"].get(so.id, 0)) if c["por_socio"].get(so.id) else "—" for so in cols] + [p(c["total"])])
                for it in c["lineas"]:
                    filas.append([Paragraph(f"&nbsp;&nbsp;&nbsp;{it['fecha']:%d/%m/%Y} · {it['concepto']}", ParagraphStyle("ci", parent=st["c"], textColor=GRIS))]
                                 + [p(it["por_socio"].get(so.id, 0)) if it["por_socio"].get(so.id) else "" for so in cols] + [p(it["total"])])
            filas.append(["TOTAL"] + [p(r["en_periodo"].get(so.id, 0)) for so in cols] + [p(r["total_periodo"])])
            t = tabla(filas, [doc.width - ancho_c * len(cols) - 2.4 * cm] + [ancho_c] * len(cols) + [2.4 * cm], 1, total=True)
            t.setStyle(TableStyle([("FONT", (1, k), (-1, k), "Helvetica-Bold", 8.5) for k in negritas]
                                  + [("BACKGROUND", (0, k), (-1, k), colors.HexColor("#EFEBE0")) for k in negritas]))
            story.append(t)

        # detalle: cada aporte de cada socio
        story.append(Paragraph(f"Detalle: cada aporte de cada socio ({len(r['movs'])} registros)", st["h"]))
        if not r["grupos"]:
            story.append(Paragraph("Sin aportes en el periodo.", st["s"]))
        for g in r["grupos"]:
            story.append(Paragraph(f"<b>{g['socio'].nombre}</b>" + (f"  ·  C.C. {g['socio'].documento}" if g["socio"].documento else ""),
                                   ParagraphStyle("gs", fontName="Helvetica", fontSize=10, leading=13, spaceBefore=8, spaceAfter=3)))
            filas = [["Fecha", "Tipo", "Recibo", "Concepto", "Medio", "Valor"]]
            for m in g["movs"]:
                filas.append([m["fecha"].strftime("%d/%m/%Y"), Paragraph(m["tipo"], st["c"]), m["folio"] or "—", Paragraph(m["concepto"], st["c"]),
                              Paragraph(m["medio"], st["c"]), p(m["valor"])])
            if g["dinero"] and g["pagos"]:
                filas.append(["", "", "", Paragraph(f"Dinero {p(g['dinero'])} · bolsillo {p(g['pagos'])}", st["c"]), "", ""])
            filas.append(["", "", "", f"TOTAL {g['socio'].nombre.upper()}"[:46], "", p(g["total"])])
            story.append(tabla(filas, [2 * cm, 2.8 * cm, 1.8 * cm, 6.4 * cm, 2.6 * cm, 2.6 * cm], 5, total=True))
        if len(r["grupos"]) > 1:
            tt = Table([["TOTAL DE TODOS LOS SOCIOS", p(r["total_periodo"])]], colWidths=[doc.width - 3.2 * cm, 3.2 * cm])
            tt.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "Helvetica-Bold", 10), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                                    ("BACKGROUND", (0, 0), (-1, -1), AMA), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
            story += [Spacer(1, 8), tt]
        story.append(Spacer(1, 8))
        story.append(Paragraph("La participación sale de lo que cada socio puso (aportes en dinero + compras que pagó de su bolsillo). "
                               "Es una referencia: lo que acordaron los socios por escrito es lo que vale.", st["n"]))

    # constancia antes de las firmas
    from inversion import en_letras
    MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
    def palabras(n_):
        return en_letras(n_).replace(" pesos M/CTE", "").replace(" peso M/CTE", "")
    hoy = ahora()
    dia = "primer (1.er) día" if hoy.day == 1 else f"{palabras(hoy.day)} ({hoy.day}) días"
    negocio = (cfg.nombre or "Moto Speed").upper() + (f", NIT {cfg.nit}," if cfg.nit else "")
    alcance = {"Todos los aportes": "la totalidad de los aportes registrados"}.get(_periodo_txt(r), f"los aportes registrados ({_periodo_txt(r).lower()})")
    if r["socio"]:
        alcance += f" de {r['socio'].nombre}"
    total_c = r["total_sencillo"]
    reparto = ""
    if len(r["grupos_cols"]) > 1 and total_c:
        partes_ = []
        for g in r["grupos_cols"]:
            v_ = r["tot_grupo"].get(g, 0)
            partes_.append(f"{g}, {p(v_)} ({str(round(v_ / total_c * 100, 1)).replace('.', ',')} %)")
        reparto = ", distribuidos así: " + "; ".join(partes_)
    texto = (f"Los socios abajo firmantes declaramos que la presente relación corresponde a {alcance} en dinero y en especie "
             f"para la constitución y puesta en marcha del establecimiento de comercio {negocio} por un valor total de "
             f"<b>{p(total_c)}</b> ({en_letras(total_c)}){reparto}. Revisada la información, la aceptamos como cierta."
             f"<br/><br/>En constancia se firma{(' en ' + cfg.ciudad) if cfg.ciudad else ''}, a los {dia} del mes de {MESES[hoy.month - 1]} "
             f"de {palabras(hoy.year)} ({hoy.year}).")
    constancia = Paragraph(texto.replace("$ ", "$&nbsp;"), ParagraphStyle("cons", fontName="Helvetica", fontSize=9, leading=13, alignment=4))

    # firmas de los socios: el bloque completo va junto (si no cabe, pasa entero a la página siguiente)
    from reportlab.platypus import KeepTogether
    socs = [x["socio"] for x in r["socios"]]
    nc = 2 if len(socs) in (2, 4) else 3
    firmas = [[Paragraph(f"<b>{so.nombre}</b><br/>{('C.C. ' + so.documento) if so.documento else ''}",
                         ParagraphStyle("f", fontName="Helvetica", fontSize=8.5, leading=11, alignment=1)) for so in socs[i:i + nc]]
              for i in range(0, len(socs), nc)]
    if firmas:
        for fila in firmas:
            while len(fila) < nc:
                fila.append("")
        t = Table(firmas, colWidths=[doc.width / nc] * nc, rowHeights=[62] * len(firmas))
        estilo = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 18), ("RIGHTPADDING", (0, 0), (-1, -1), 18),
                  ("TOPPADDING", (0, 0), (-1, -1), 4)]
        for ri, fila in enumerate(firmas):
            for ci, celda in enumerate(fila):
                if celda:
                    estilo.append(("LINEABOVE", (ci, ri), (ci, ri), .8, NEGRO))
        t.setStyle(TableStyle(estilo))
        story.append(KeepTogether([Spacer(1, 16), constancia, Spacer(1, 40), t]))
    else:
        story.append(KeepTogether([Spacer(1, 16), constancia]))

    def pie(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(GRIS)
        canvas.drawString(doc_.leftMargin, 0.9 * cm, f"{cfg.nombre or 'Moto Speed'} · Reporte de aportes de socios")
        canvas.drawRightString(letter[0] - doc_.rightMargin, 0.9 * cm, f"Página {doc_.page}")
        canvas.restoreState()
    doc.build(story, onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf


def caja_mayor_pdf(desde, hasta, filtros, filas, tot, por_concepto, lista, cfg, logo_path, usuario=""):
    """PDF carta horizontal del reporte de caja mayor: saldos por medio, conceptos y movimientos."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage

    def p(v):
        v = round(v or 0)
        return ("-$ " if v < 0 else "$ ") + f"{abs(v):,.0f}".replace(",", ".")
    NEGRO, AMA, ROJO, GRIS = colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C"), colors.HexColor("#6E6A60")
    VERDE = colors.HexColor("#178A4C")
    st = {
        "t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=NEGRO),
        "s": ParagraphStyle("s", fontName="Helvetica", fontSize=9, leading=12, textColor=GRIS),
        "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11.5, leading=14, textColor=NEGRO, spaceBefore=10, spaceAfter=5),
        "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8, leading=10),
        "k": ParagraphStyle("k", fontName="Helvetica", fontSize=8, leading=10, textColor=GRIS),
        "kv": ParagraphStyle("kv", fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=NEGRO),
    }
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter), leftMargin=1.4 * cm, rightMargin=1.4 * cm, topMargin=1.2 * cm,
                            bottomMargin=1.4 * cm, title="Reporte de caja mayor", author=cfg.nombre or "Moto Speed")
    story = []
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255)); fondo.alpha_composite(im)
        lb = BytesIO(); fondo.convert("RGB").save(lb, "PNG"); lb.seek(0)
        logo = RLImage(lb, width=4.6 * cm, height=4.6 * cm * im.height / im.width)
    except Exception:
        logo = Paragraph(cfg.nombre or "Moto Speed", st["t"])
    datos = "<br/>".join(x for x in [f"<b>{(cfg.nombre or 'Moto Speed').upper()}</b>", f"NIT {cfg.nit}" if cfg.nit else "",
                                     cfg.direccion or "", " · ".join(z for z in [cfg.ciudad or "", f"Tel. {cfg.telefono}" if cfg.telefono else ""] if z)] if x)
    enc = Table([[logo, Paragraph(datos, ParagraphStyle("d", fontName="Helvetica", fontSize=9, leading=12, alignment=2))]], colWidths=[7 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    franja = Table([[""]], colWidths=[doc.width], rowHeights=[4])
    franja.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), AMA), ("LINEBELOW", (0, 0), (-1, -1), 2, ROJO)]))
    story += [enc, Spacer(1, 5), franja, Spacer(1, 8),
              Paragraph("REPORTE DE CAJA MAYOR", st["t"]),
              Paragraph(f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y}" + (f" · {filtros}" if filtros else "")
                        + f" · generado el {ahora():%d/%m/%Y %I:%M %p}" + (f" por {usuario}" if usuario else ""), st["s"]), Spacer(1, 8)]

    kp = [[Paragraph("Saldo inicial", st["k"]), Paragraph("Traslados recibidos", st["k"]), Paragraph("Otras entradas", st["k"]),
           Paragraph("Pagos y salidas", st["k"]), Paragraph(f"Saldo al {hasta:%d/%m/%Y}", st["k"])],
          [Paragraph(p(tot["inicial"]), st["kv"]), Paragraph(f"<font color='#178A4C'>{p(tot['traslados'])}</font>", st["kv"]),
           Paragraph(p(tot["otras"]), st["kv"]), Paragraph(f"<font color='#E8243C'>{p(tot['salidas'])}</font>", st["kv"]),
           Paragraph(p(tot["final"]) + (f"<br/><font size='7.5' color='#6E6A60'>efectivo {p(tot.get('efectivo'))} · bancos {p(tot.get('bancos'))}</font>" if "bancos" in tot else ""), st["kv"])]]
    k = Table(kp, colWidths=[doc.width / 5] * 5)
    k.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .5, colors.HexColor("#DDD8CC")), ("INNERGRID", (0, 0), (-1, -1), .5, colors.HexColor("#DDD8CC")),
                           ("BACKGROUND", (4, 0), (4, 1), colors.HexColor("#FFF3C4")), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.append(k)

    def tabla(filas_t, anchos, num_desde, total=False):
        t = Table(filas_t, colWidths=anchos, repeatRows=1)
        est = [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("FONT", (0, 1), (-1, -1), "Helvetica", 8.5),
               ("BACKGROUND", (0, 0), (-1, 0), NEGRO), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
               ("ALIGN", (num_desde, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
               ("ROWBACKGROUNDS", (0, 1), (-1, -2 if total else -1), [colors.white, colors.HexColor("#F6F4EE")]),
               ("LINEBELOW", (0, 0), (-1, -1), .25, colors.HexColor("#DDD8CC")),
               ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5)]
        if total:
            est += [("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 9), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF3C4")),
                    ("LINEABOVE", (0, -1), (-1, -1), 1.2, NEGRO)]
        t.setStyle(TableStyle(est))
        return t

    story.append(Paragraph("Saldos por medio de pago", st["h"]))
    ft = [["Medio", "Saldo inicial", "Traslados", "Otras entradas", "Pagos y salidas", "Saldo final"]]
    for f in filas:
        ft.append([f["medio"].nombre, p(f["inicial"]), p(f["traslados"]), p(f["otras"]), p(f["salidas"]), p(f["final"])])
    if len(ft) == 1:
        ft.append(["Sin movimientos", "", "", "", "", ""])
    if len(filas) > 1:
        for etq, cond in (("Subtotal efectivo", True), ("Subtotal bancos", False)):
            sub = [f for f in filas if f["medio"].es_efectivo == cond]
            ft.append([etq] + [p(sum(f[k] for f in sub)) for k in ("inicial", "traslados", "otras", "salidas", "final")])
    ft.append(["TOTAL", p(tot["inicial"]), p(tot["traslados"]), p(tot["otras"]), p(tot["salidas"]), p(tot["final"])])
    t = tabla(ft, [6 * cm] + [(doc.width - 6 * cm) / 5] * 5, 1, total=True)
    t.setStyle(TableStyle([("FONT", (-1, 1), (-1, -1), "Helvetica-Bold", 8.5)]))
    story.append(t)

    if por_concepto:
        story.append(Paragraph("Resumen por concepto", st["h"]))
        fc = [["Tipo", "Concepto", "Movimientos", "Valor"]]
        for (tp, kk), (num, val) in por_concepto:
            fc.append(["Entrada" if tp == "entrada" else "Salida", kk, str(num), ("+ " if tp == "entrada" else "- ") + p(val)])
        t = tabla(fc, [3 * cm, 10 * cm, 3 * cm, 4 * cm], 2); t.hAlign = "LEFT"
        for i, ((tp, _), _) in enumerate(por_concepto, 1):
            t.setStyle(TableStyle([("TEXTCOLOR", (3, i), (3, i), VERDE if tp == "entrada" else ROJO)]))
        story.append(t)

    story.append(Paragraph(f"Movimientos ({len(lista)})", st["h"]))
    fm = [["Fecha", "Comprob.", "Tipo", "Concepto / beneficiario", "Medio", "Entrada", "Salida", "Saldo medio"]]
    for x in lista:
        m = x["m"]
        det = " · ".join(z for z in [m.categoria or "", f"→ {m.beneficiario}" if m.beneficiario else ""] if z)
        fm.append([m.fecha.strftime("%d/%m/%Y %I:%M %p"), m.folio, Paragraph(x["etiqueta"], st["c"]),
                   Paragraph(f"{m.concepto}" + (f"<br/><font color='#6E6A60' size='7'>{det}</font>" if det else ""), st["c"]),
                   m.medio.nombre, p(m.valor) if m.tipo == "entrada" else "", p(m.valor) if m.tipo == "salida" else "", p(x["saldo"])])
    if len(fm) == 1:
        fm.append(["", "", "", "Sin movimientos en el periodo", "", "", "", ""])
    anchos = [3.3 * cm, 1.8 * cm, 3.6 * cm, None, 2.6 * cm, 2.4 * cm, 2.4 * cm, 2.6 * cm]
    anchos[3] = doc.width - sum(a for a in anchos if a)
    t = tabla(fm, anchos, 5)
    t.setStyle(TableStyle([("TEXTCOLOR", (5, 1), (5, -1), VERDE), ("TEXTCOLOR", (6, 1), (6, -1), ROJO), ("FONT", (0, 1), (0, -1), "Helvetica", 7.5)]))
    story.append(t)
    story.append(Paragraph("Los movimientos anulados no se incluyen. «Saldo medio» es lo que quedaba en ese medio después de cada movimiento.", st["s"]))
    story.append(Spacer(1, 26))
    fir = Table([["_" * 38, "", "_" * 38], ["Elaboró", "", "Revisó"]], colWidths=[8 * cm, None, 8 * cm])
    fir.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONT", (0, 1), (-1, 1), "Helvetica", 9), ("TEXTCOLOR", (0, 1), (-1, 1), GRIS)]))
    story.append(fir)

    def pie(canv, d):
        canv.saveState(); canv.setFont("Helvetica", 7.5); canv.setFillColor(GRIS)
        canv.drawRightString(d.pagesize[0] - 1.4 * cm, 0.8 * cm, f"{cfg.nombre or 'Moto Speed'} · Reporte de caja mayor · página {d.page}")
        canv.restoreState()
    doc.build(story, onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf


ABC_TEXTO = [
    ("A", "Los que sostienen el negocio",
     "Pocos repuestos que juntos dejan el 80 % de la utilidad. Nunca deben faltar: revisar su stock seguido, "
     "negociar mejor precio con el proveedor y tenerlos bien exhibidos."),
    ("B", "Los de apoyo",
     "Dejan el siguiente 15 % de la utilidad (del 80 % al 95 %). Se venden con regularidad pero aportan menos: "
     "mantener stock moderado y vigilar si suben a A o bajan a C."),
    ("C", "Los de poco aporte",
     "El último 5 % de la utilidad y los que no se vendieron o dejaron pérdida en el periodo. No conviene "
     "comprar mucho de ellos: pedir solo bajo demanda, promocionarlos o liquidar el sobrestock."),
]
ABC_NOTA = ("La clasificación ABC (principio de Pareto 80/20) ordena los repuestos por la utilidad que dejaron en el "
            "periodo, de mayor a menor, y va sumando: los primeros hasta completar el 80 % de la utilidad son A, los "
            "que siguen hasta el 95 % son B y el resto son C.")


def _txt_dias(x):
    return "—" if x is None else (f"{x:,.0f}".replace(",", ".") + " días")


def indicadores_excel(r, desde, hasta, cfg):
    """Excel de indicadores de inventario: resumen, ABC explicado, detalle por repuesto, rankings y alertas."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    _titulo(ws, f"Indicadores de inventario · {cfg.nombre or 'Moto Speed'}",
            f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} ({r['dias']} días) · generado el {ahora():%d/%m/%Y %I:%M %p}", 4)
    filas = [
        ("Rotación del inventario (veces en el periodo)", r["rotacion"], '0.00'),
        ("Rotación anualizada (veces al año)", r["anual"], '0.0'),
        ("Días de inventario (lo que tarda en venderse lo que hay)", r["dias_inv"], '#,##0'),
        ("Costo de lo vendido", r["costo_ventas"], PESOS),
        ("Inventario promedio (al costo)", r["promedio"], PESOS),
        ("Inventario al inicio", r["inv_ini"], PESOS),
        ("Inventario al final", r["inv_fin"], PESOS),
        ("Utilidad total del periodo", r["total_util"], PESOS),
    ]
    for i, (k, v, fmt) in enumerate(filas, 4):
        ws.cell(row=i, column=1, value=k).font = Font(name=F, bold=True)
        c = ws.cell(row=i, column=2, value=v if v is not None else "—")
        c.number_format = fmt; c.font = Font(name=F); c.alignment = Alignment(horizontal="right")
    nota = ws.cell(row=13, column=1, value="Rotación = costo de lo vendido ÷ inventario promedio. En repuestos de moto, entre 3 y 6 veces al año es lo normal; "
                                          "menos indica mercancía quieta. Con menos de 30 días de historia el indicador todavía no es confiable.")
    nota.font = Font(name=F, italic=True, color="666666"); nota.alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells("A13:D14"); ws.row_dimensions[13].height = 30
    # ABC
    _encabezado(ws, ["Clase", "Qué significa", "Repuestos", "Utilidad", "% de la utilidad", "Ventas"], [12, 70, 12, 16, 16, 16], fila=16)
    ws.column_dimensions["A"].width = 52
    colores = {"A": "D9F2E3", "B": "FFF3C4", "C": "F4E1E1"}
    tot = r["total_util"] or 0
    for i, (k, titulo, txt) in enumerate(ABC_TEXTO, 17):
        d = r["abc"][k]
        vals = [f"{k} · {titulo}", txt, d["n"], d["utilidad"], (d["utilidad"] / tot * 100) if tot else 0, d["ventas"]]
        for j, v in enumerate(vals, 1):
            c = ws.cell(row=i, column=j, value=v); c.font = Font(name=F, bold=(j == 1))
            c.fill = PatternFill("solid", fgColor=colores[k]); c.alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(row=i, column=4).number_format = PESOS; ws.cell(row=i, column=5).number_format = PCT; ws.cell(row=i, column=6).number_format = PESOS
        ws.row_dimensions[i].height = 48
    n = ws.cell(row=21, column=1, value=ABC_NOTA); n.font = Font(name=F, italic=True, color="666666")
    n.alignment = Alignment(wrap_text=True, vertical="top"); ws.merge_cells("A21:F22"); ws.row_dimensions[21].height = 34

    # Detalle
    d = wb.create_sheet("Detalle por repuesto")
    _titulo(d, "Detalle por repuesto", f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} · ordenado por utilidad", 15)
    cols = [("Código", 12), ("Código proveedor", 18), ("Repuesto", 44), ("Categoría", 18), ("Marca", 14), ("ABC", 7),
            ("Unidades vendidas", 11), ("Ventas", 14), ("Costo", 14), ("Utilidad", 14), ("Margen %", 10), ("Stock", 9),
            ("Valor inventario", 15), ("Cobertura (días)", 11), ("Rotación", 10), ("Virtual", 8)]
    _encabezado(d, [c[0] for c in cols], [c[1] for c in cols])
    for i, f in enumerate(r["filas"], 4):
        p = f["p"]
        vals = [p.codigo_interno or "", p.codigo, p.nombre, p.categoria.nombre if p.categoria else "", p.marca or "", f["abc"],
                f["cantidad"], f["ventas"], f["costo"], f["utilidad"], f["margen"], f["stock"], f["valor"],
                round(f["cobertura"]) if f["cobertura"] is not None else None,
                round(f["rotacion"], 2) if f["rotacion"] is not None else None, "Sí" if p.virtual else ""]
        for j, v in enumerate(vals, 1):
            c = d.cell(row=i, column=j, value=v); c.font = Font(name=F)
        for j, fmt in ((7, CANT), (8, PESOS), (9, PESOS), (10, PESOS), (11, PCT), (12, CANT), (13, PESOS), (14, '#,##0'), (15, '0.00')):
            d.cell(row=i, column=j).number_format = fmt
        d.cell(row=i, column=6).fill = PatternFill("solid", fgColor=colores[f["abc"]])
    ult = 3 + len(r["filas"])
    d.freeze_panes = "D4"
    if r["filas"]:
        d.auto_filter.ref = f"A3:P{ult}"
        t = ult + 1
        d.cell(row=t, column=3, value="TOTAL").font = Font(name=F, bold=True)
        for j, col, val in ((7, "G", sum(f["cantidad"] for f in r["filas"])), (8, "H", sum(f["ventas"] for f in r["filas"])),
                            (9, "I", sum(f["costo"] for f in r["filas"])), (10, "J", sum(f["utilidad"] for f in r["filas"])),
                            (13, "M", sum(f["valor"] or 0 for f in r["filas"]))):
            c = _fx(d, t, j, f"=SUBTOTAL(9,{col}4:{col}{ult})", val)
            c.font = Font(name=F, bold=True); c.number_format = PESOS if j != 7 else CANT

    # Rankings
    rk = wb.create_sheet("Rankings")
    _titulo(rk, "Rankings del periodo", "Top 10 en cada criterio", 8)
    col = 1
    for titulo, clave, campo, fmt in (("Más vendido (unidades)", "por_unidades", "cantidad", CANT), ("Más vendido (plata)", "por_ventas", "ventas", PESOS),
                                      ("Más rentable (utilidad)", "por_utilidad", "utilidad", PESOS), ("Mejor margen", "por_margen", "margen", PCT)):
        rk.cell(row=3, column=col, value=titulo).font = Font(name=F, bold=True, color="FFFFFF")
        rk.cell(row=3, column=col).fill = PatternFill("solid", fgColor=NEGRO); rk.cell(row=3, column=col + 1).fill = PatternFill("solid", fgColor=NEGRO)
        rk.column_dimensions[get_column_letter(col)].width = 40; rk.column_dimensions[get_column_letter(col + 1)].width = 14
        for i, f in enumerate(r[clave], 4):
            rk.cell(row=i, column=col, value=f"{i - 3}. {f['p'].nombre}").font = Font(name=F)
            c = rk.cell(row=i, column=col + 1, value=f[campo]); c.number_format = fmt; c.font = Font(name=F)
        col += 3

    # Alertas
    for nombre, clave, sub in (("Por agotarse", "agotarse", "Se acaban en menos de 15 días al ritmo de venta del periodo: pedir pronto"),
                               ("Sobrestock", "sobrestock", "Alcanzan para más de 180 días: plata quieta, no volver a comprar por ahora")):
        a = wb.create_sheet(nombre)
        _titulo(a, nombre, sub, 7)
        _encabezado(a, ["Código", "Repuesto", "ABC", "Stock", "Vendidas en el periodo", "Cobertura (días)", "Valor inventario"], [12, 46, 7, 9, 12, 12, 15])
        for i, f in enumerate(r[clave], 4):
            p = f["p"]
            for j, v in enumerate([p.codigo_interno or p.codigo, p.nombre, f["abc"], f["stock"], f["cantidad"],
                                   round(f["cobertura"]) if f["cobertura"] is not None else None, f["valor"]], 1):
                c = a.cell(row=i, column=j, value=v); c.font = Font(name=F)
            a.cell(row=i, column=4).number_format = CANT; a.cell(row=i, column=5).number_format = CANT; a.cell(row=i, column=7).number_format = PESOS
        if not r[clave]:
            a.cell(row=4, column=1, value="Nada en esta lista. 👍").font = Font(name=F, italic=True)
    return _guardar(wb)


def indicadores_pdf(r, desde, hasta, cfg, logo_path, usuario=""):
    """PDF carta horizontal de indicadores de inventario, con la clasificación ABC explicada."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage

    def p(v):
        v = round(v or 0)
        return ("-$ " if v < 0 else "$ ") + f"{abs(v):,.0f}".replace(",", ".")

    def c_(v):
        return "—" if v is None else (f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", "."))
    NEG, AMA, ROJO, GRIS = colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C"), colors.HexColor("#6E6A60")
    st = {
        "t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=NEG),
        "s": ParagraphStyle("s", fontName="Helvetica", fontSize=9, leading=12, textColor=GRIS),
        "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11.5, leading=14, textColor=NEG, spaceBefore=10, spaceAfter=5),
        "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8, leading=10),
        "cb": ParagraphStyle("cb", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5),
        "k": ParagraphStyle("k", fontName="Helvetica", fontSize=8, leading=10, textColor=GRIS),
        "kv": ParagraphStyle("kv", fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=NEG),
    }
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter), leftMargin=1.4 * cm, rightMargin=1.4 * cm, topMargin=1.2 * cm,
                            bottomMargin=1.4 * cm, title="Indicadores de inventario", author=cfg.nombre or "Moto Speed")
    story = []
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255)); fondo.alpha_composite(im)
        lb = BytesIO(); fondo.convert("RGB").save(lb, "PNG"); lb.seek(0)
        logo = RLImage(lb, width=4.2 * cm, height=4.2 * cm * im.height / im.width)
    except Exception:
        logo = Paragraph(cfg.nombre or "Moto Speed", st["t"])
    datos = "<br/>".join(x for x in [f"<b>{(cfg.nombre or 'Moto Speed').upper()}</b>", f"NIT {cfg.nit}" if cfg.nit else "",
                                     cfg.direccion or "", cfg.ciudad or ""] if x)
    enc = Table([[logo, Paragraph(datos, ParagraphStyle("d", fontName="Helvetica", fontSize=9, leading=12, alignment=2))]], colWidths=[7 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    franja = Table([[""]], colWidths=[doc.width], rowHeights=[4])
    franja.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), AMA), ("LINEBELOW", (0, 0), (-1, -1), 2, ROJO)]))
    story += [enc, Spacer(1, 5), franja, Spacer(1, 8), Paragraph("INDICADORES DE INVENTARIO", st["t"]),
              Paragraph(f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} ({r['dias']} días) · generado el {ahora():%d/%m/%Y %I:%M %p}"
                        + (f" por {usuario}" if usuario else ""), st["s"]), Spacer(1, 8)]
    rot = f"{r['rotacion']:.2f} veces".replace(".", ",") if r["rotacion"] else "—"
    anual = f"{r['anual']:.1f} al año".replace(".", ",") if r["anual"] else ""
    kp = [[Paragraph(x, st["k"]) for x in ("Rotación del inventario", "Días de inventario", "Costo de lo vendido", "Inventario promedio", "Utilidad del periodo")],
          [Paragraph(rot + (f"<br/><font size='7.5' color='#6E6A60'>{anual}</font>" if anual else ""), st["kv"]),
           Paragraph(_txt_dias(r["dias_inv"]), st["kv"]), Paragraph(p(r["costo_ventas"]), st["kv"]), Paragraph(p(r["promedio"]), st["kv"]),
           Paragraph(p(r["total_util"]), st["kv"])]]
    k = Table(kp, colWidths=[doc.width / 5] * 5)
    k.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .5, colors.HexColor("#DDD8CC")), ("INNERGRID", (0, 0), (-1, -1), .5, colors.HexColor("#DDD8CC")),
                           ("BACKGROUND", (0, 0), (0, 1), colors.HexColor("#FFF3C4")), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [k, Spacer(1, 4), Paragraph("Rotación = costo de lo vendido ÷ inventario promedio. En repuestos de moto, entre 3 y 6 veces al año es lo normal; "
                                         "menos indica mercancía quieta." + (" Con menos de 30 días de historia todavía no es confiable." if r["dias_efectivos"] < 30 else ""), st["k"])]

    def tabla(filas_t, anchos, num_desde, colorear=None):
        t = Table(filas_t, colWidths=anchos, repeatRows=1)
        est = [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("FONT", (0, 1), (-1, -1), "Helvetica", 8.5),
               ("BACKGROUND", (0, 0), (-1, 0), NEG), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
               ("ALIGN", (num_desde, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F6F4EE")]),
               ("LINEBELOW", (0, 0), (-1, -1), .25, colors.HexColor("#DDD8CC")),
               ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5)]
        est += colorear or []
        t.setStyle(TableStyle(est))
        return t
    COL = {"A": colors.HexColor("#D9F2E3"), "B": colors.HexColor("#FFF3C4"), "C": colors.HexColor("#F4E1E1")}
    # ABC explicado
    tot = r["total_util"] or 0
    fa = [["Clase", "Qué significa y qué hacer", "Repuestos", "Utilidad", "% utilidad"]]
    for kk, titulo, txt in ABC_TEXTO:
        d = r["abc"][kk]
        fa.append([Paragraph(f"<b>{kk}</b><br/>{titulo}", st["cb"]), Paragraph(txt, st["c"]), str(d["n"]), p(d["utilidad"]),
                   (f"{d['utilidad'] / tot * 100:.0f} %" if tot else "—")])
    story += [Paragraph("Clasificación ABC: qué repuestos sostienen el negocio", st["h"]), Paragraph(ABC_NOTA, st["s"]), Spacer(1, 5),
              tabla(fa, [3.6 * cm, None, 2.2 * cm, 3 * cm, 2.2 * cm], 2,
                    [("BACKGROUND", (0, i), (-1, i), COL[x[0]]) for i, x in enumerate(ABC_TEXTO, 1)])]
    # Rankings: dos tablas lado a lado
    def rank(titulo, clave, campo, fmt):
        f = [[f"{titulo}", ""]] + [[Paragraph(f"{i}. {x['p'].nombre}", st["c"]), fmt(x[campo])] for i, x in enumerate(r[clave], 1)]
        if len(f) == 1:
            f.append(["Sin ventas en el periodo", ""])
        return tabla(f, [None, 2.6 * cm], 1)
    w = (doc.width - .6 * cm) / 2
    par = lambda a, b: Table([[a, b]], colWidths=[w, w], style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (0, 0), .6 * cm)])
    pct = lambda v: "—" if v is None else f"{v:.0f} %"
    story += [Paragraph("Rankings del periodo", st["h"]),
              par(rank("Más vendido (unidades)", "por_unidades", "cantidad", lambda v: c_(v) + " und."), rank("Más vendido (plata)", "por_ventas", "ventas", p)),
              Spacer(1, 8),
              par(rank("Más rentable (utilidad)", "por_utilidad", "utilidad", p), rank("Mejor margen", "por_margen", "margen", pct))]
    # Alertas
    for titulo, clave, sub in (("Por agotarse", "agotarse", "Se acaban en menos de 15 días al ritmo de venta del periodo: pedir pronto."),
                               ("Sobrestock", "sobrestock", "Alcanzan para más de 180 días: plata quieta, no volver a comprar por ahora.")):
        f = [["Repuesto", "ABC", "Stock", "Vendidas", "Cobertura", "Valor inventario"]]
        for x in r[clave]:
            f.append([Paragraph(f"{x['p'].nombre} <font color='#6E6A60'>{x['p'].codigo_interno or x['p'].codigo}</font>", st["c"]), x["abc"],
                      c_(x["stock"]), c_(x["cantidad"]), _txt_dias(x["cobertura"]), p(x["valor"])])
        if len(f) == 1:
            f.append(["Nada en esta lista.", "", "", "", "", ""])
        story += [KeepTogether([Paragraph(titulo, st["h"]), Paragraph(sub, st["s"]), Spacer(1, 4),
                                tabla(f, [None, 1.3 * cm, 1.8 * cm, 2 * cm, 2.4 * cm, 3 * cm], 1)])]
    # Detalle completo
    story += [PageBreak(), Paragraph("Detalle por repuesto (ordenado por utilidad)", st["h"])]
    f = [["Repuesto", "ABC", "Und.", "Ventas", "Utilidad", "Margen", "Stock", "Valor inv.", "Cobertura"]]
    colores = []
    for i, x in enumerate(r["filas"], 1):
        f.append([Paragraph(f"{x['p'].nombre} <font color='#6E6A60'>{x['p'].codigo_interno or x['p'].codigo}</font>", st["c"]), x["abc"],
                  c_(x["cantidad"]), p(x["ventas"]), p(x["utilidad"]), pct(x["margen"]), c_(x["stock"]), p(x["valor"]), _txt_dias(x["cobertura"])])
        colores.append(("BACKGROUND", (1, i), (1, i), COL[x["abc"]]))
    story.append(tabla(f, [None, 1.2 * cm, 1.5 * cm, 2.6 * cm, 2.6 * cm, 1.8 * cm, 1.6 * cm, 2.6 * cm, 2.3 * cm], 1, colores))

    def pie(canv, d):
        canv.setFont("Helvetica", 7.5); canv.setFillColor(GRIS)
        canv.drawString(d.leftMargin, 0.8 * cm, f"{cfg.nombre or 'Moto Speed'} · Indicadores de inventario {desde:%d/%m/%Y} – {hasta:%d/%m/%Y}")
        canv.drawRightString(d.pagesize[0] - d.rightMargin, 0.8 * cm, f"Página {d.page}")
    doc.build(story, onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf


# ================================================================ cuentas por pagar (por proveedor)
def _cxp_nombre(d):
    if d.get("socio"):
        return f"{d['socio'].nombre} (socio)"
    return d["proveedor"].nombre if d.get("proveedor") else "Sin proveedor"


def _cxp_pagos(c):
    return sorted([pg for pg in c.pagos], key=lambda pg: pg.fecha or datetime.min)


def cxp_excel(filas, hoy, cfg, titulo):
    """Cuentas por pagar en Excel: Resumen por proveedor, Compras pendientes y Pagos hechos a esas compras."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    _titulo(ws, titulo, f"{cfg.nombre or 'Moto Speed'} · corte {hoy:%d/%m/%Y} · generado {ahora():%d/%m/%Y %I:%M %p}", 8)
    cab = ["Proveedor", "NIT", "Teléfono", "Compras", "Saldo por pagar", "Vencido", "Vence en 7 días", "Próximo vencimiento"]
    _encabezado(ws, cab, [34, 16, 16, 10, 16, 14, 14, 14])
    f = 4
    for d in filas:
        pv = d.get("proveedor")
        ws.cell(row=f, column=1, value=_cxp_nombre(d))
        ws.cell(row=f, column=2, value=(pv.nit if pv else "") or "")
        ws.cell(row=f, column=3, value=(pv.telefono if pv else "") or "")
        ws.cell(row=f, column=4, value=len(d["compras"]))
        for col, k in ((5, "saldo"), (6, "vencido"), (7, "pronto")):
            ws.cell(row=f, column=col, value=round(d[k])).number_format = PESOS
        if d.get("proximo"):
            ws.cell(row=f, column=8, value=d["proximo"]).number_format = "dd/mm/yyyy"
        f += 1
    ws.cell(row=f, column=1, value="TOTAL").font = Font(name=F, bold=True)
    for col, k in ((4, None), (5, "saldo"), (6, "vencido"), (7, "pronto")):
        L = get_column_letter(col)
        val = sum(len(d["compras"]) for d in filas) if k is None else round(sum(d[k] for d in filas))
        c = _fx(ws, f, col, f"=SUM({L}4:{L}{f - 1})" if f > 4 else "=0", val)
        c.font = Font(name=F, bold=True)
        if k:
            c.number_format = PESOS
    ws.freeze_panes = "A4"

    w2 = wb.create_sheet("Compras pendientes")
    _titulo(w2, "Compras con saldo", "Saldo = Total − Devuelto − Pagado. Días: negativos = días de vencida.", 10)
    _encabezado(w2, ["Proveedor", "Compra", "Factura", "Fecha", "Vence", "Días para vencer", "Total", "Devuelto", "Pagado", "Saldo"],
                [32, 11, 16, 12, 12, 12, 14, 12, 14, 14])
    f = 4
    for d in filas:
        for c in d["compras"]:
            w2.cell(row=f, column=1, value=_cxp_nombre(d))
            w2.cell(row=f, column=2, value=f"C-{c.numero:05d}")
            w2.cell(row=f, column=3, value=c.factura or "")
            w2.cell(row=f, column=4, value=c.fecha.date() if c.fecha else None).number_format = "dd/mm/yyyy"
            if c.vence:
                w2.cell(row=f, column=5, value=c.vence).number_format = "dd/mm/yyyy"
                w2.cell(row=f, column=6, value=(c.vence - hoy).days)
            w2.cell(row=f, column=7, value=round(c.total or 0)).number_format = PESOS
            w2.cell(row=f, column=8, value=round(c.devuelto or 0)).number_format = PESOS
            w2.cell(row=f, column=9, value=round(c.pagado or 0)).number_format = PESOS
            _fx(w2, f, 10, f"=G{f}-H{f}-I{f}", round(c.saldo)).number_format = PESOS
            f += 1
    w2.cell(row=f, column=1, value="TOTAL").font = Font(name=F, bold=True)
    for col in (7, 8, 9, 10):
        L = get_column_letter(col)
        val = round(sum(((c.total or 0), (c.devuelto or 0), (c.pagado or 0), c.saldo)[col - 7] for d in filas for c in d["compras"]))
        c_ = _fx(w2, f, col, f"=SUM({L}4:{L}{f - 1})" if f > 4 else "=0", val)
        c_.number_format, c_.font = PESOS, Font(name=F, bold=True)
    w2.freeze_panes = "A4"
    w2.auto_filter.ref = f"A3:J{max(f - 1, 3)}"

    w3 = wb.create_sheet("Pagos hechos")
    _titulo(w3, "Pagos y abonos a esas compras", "Lo que ya se les ha pagado (por eso el saldo es menor que el total).", 6)
    _encabezado(w3, ["Proveedor", "Compra", "Factura", "Fecha del pago", "Medio", "Valor"], [32, 11, 16, 14, 26, 14])
    f = 4
    for d in filas:
        for c in d["compras"]:
            for pg in _cxp_pagos(c):
                w3.cell(row=f, column=1, value=_cxp_nombre(d))
                w3.cell(row=f, column=2, value=f"C-{c.numero:05d}")
                w3.cell(row=f, column=3, value=c.factura or "")
                w3.cell(row=f, column=4, value=pg.fecha.date() if pg.fecha else None).number_format = "dd/mm/yyyy"
                w3.cell(row=f, column=5, value=pg.concepto or (pg.medio.nombre if pg.medio else ""))
                w3.cell(row=f, column=6, value=round(pg.valor or 0)).number_format = PESOS
                f += 1
    if f == 4:
        w3.cell(row=4, column=1, value="Sin pagos registrados a estas compras.").font = Font(name=F, italic=True, color="666666")
    w3.freeze_panes = "A4"
    for hoja in wb.worksheets:
        for fila in hoja.iter_rows(min_row=4):
            for c in fila:
                if c.font is None or not c.font.b:
                    c.font = Font(name=F, bold=bool(c.font and c.font.b))
    return _guardar(wb)


def cxp_pdf(filas, hoy, cfg, logo_path, titulo, usuario=""):
    """Estado de cuenta de cuentas por pagar (uno o varios proveedores), carta vertical."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage

    def p(v):
        v = round(v or 0)
        return ("-$ " if v < 0 else "$ ") + f"{abs(v):,.0f}".replace(",", ".")
    NEG, AMA, ROJO, GRIS, LIN = (colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C"),
                                 colors.HexColor("#6E6A60"), colors.HexColor("#DDD8CC"))
    st = {
        "t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=NEG),
        "s": ParagraphStyle("s", fontName="Helvetica", fontSize=8.5, leading=11, textColor=GRIS),
        "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11, leading=13, textColor=NEG),
        "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8, leading=10),
        "cr": ParagraphStyle("cr", fontName="Helvetica", fontSize=8, leading=10, alignment=2),
        "cb": ParagraphStyle("cb", fontName="Helvetica-Bold", fontSize=8, leading=10),
        "cbr": ParagraphStyle("cbr", fontName="Helvetica-Bold", fontSize=8, leading=10, alignment=2),
        "pg": ParagraphStyle("pg", fontName="Helvetica", fontSize=7.3, leading=9, textColor=GRIS),
        "k": ParagraphStyle("k", fontName="Helvetica", fontSize=7.5, leading=9, textColor=GRIS),
        "kv": ParagraphStyle("kv", fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=NEG),
    }
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=1.4 * cm, rightMargin=1.4 * cm, topMargin=1.2 * cm,
                            bottomMargin=1.4 * cm, title=titulo, author=cfg.nombre or "Moto Speed")
    story = []
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255)); fondo.alpha_composite(im)
        lb = BytesIO(); fondo.convert("RGB").save(lb, "PNG"); lb.seek(0)
        logo = RLImage(lb, width=3.8 * cm, height=3.8 * cm * im.height / im.width)
    except Exception:
        logo = Paragraph(cfg.nombre or "Moto Speed", st["t"])
    datos = "<br/>".join(x for x in [f"<b>{(cfg.nombre or 'Moto Speed').upper()}</b>", f"NIT {cfg.nit}" if cfg.nit else "",
                                     cfg.direccion or "", cfg.ciudad or ""] if x)
    enc = Table([[logo, Paragraph(datos, ParagraphStyle("d", fontName="Helvetica", fontSize=8.5, leading=11, alignment=2))]], colWidths=[6 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    franja = Table([[""]], colWidths=[doc.width], rowHeights=[4])
    franja.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), AMA), ("LINEBELOW", (0, 0), (-1, -1), 2, ROJO)]))
    story += [enc, Spacer(1, 5), franja, Spacer(1, 8), Paragraph(titulo.upper(), st["t"]),
              Paragraph(f"Corte al {hoy:%d/%m/%Y} · generado el {ahora():%d/%m/%Y %I:%M %p}" + (f" por {usuario}" if usuario else ""), st["s"]),
              Spacer(1, 8)]
    tot = sum(d["saldo"] for d in filas)
    kp = [[Paragraph(x, st["k"]) for x in ("Total por pagar", "Vencido", "Vence en 7 días", "Compras con saldo")],
          [Paragraph(p(tot), st["kv"]), Paragraph(p(sum(d["vencido"] for d in filas)), st["kv"]),
           Paragraph(p(sum(d["pronto"] for d in filas)), st["kv"]), Paragraph(str(sum(len(d["compras"]) for d in filas)), st["kv"])]]
    k = Table(kp, colWidths=[doc.width / 4] * 4)
    k.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .5, LIN), ("INNERGRID", (0, 0), (-1, -1), .5, LIN),
                           ("BACKGROUND", (0, 0), (0, 1), colors.HexColor("#FFF3C4")), ("TOPPADDING", (0, 0), (-1, -1), 5),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [k, Spacer(1, 12)]
    anchos = [1.9 * cm, 2.6 * cm, 2 * cm, 2.9 * cm, 2.6 * cm, 2.6 * cm, None]
    for d in filas:
        pv = d.get("proveedor")
        sub = " · ".join(x for x in [f"NIT {pv.nit}" if pv and pv.nit else "", (pv.telefono or "") if pv else "",
                                     "pagó de su bolsillo: se le debe al socio" if d.get("socio") else ""] if x)
        cab = [Paragraph(f"{_cxp_nombre(d)}", st["h"]), Paragraph(f"Saldo {p(d['saldo'])}", ParagraphStyle("hs", parent=st["h"], alignment=2))]
        th = Table([cab], colWidths=[doc.width * .65, doc.width * .35])
        th.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 1.2, NEG), ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        bloque = [th]
        if sub:
            bloque.append(Paragraph(sub, st["s"]))
        rows = [[Paragraph(x, st["cb"]) for x in ("Compra", "Factura", "Fecha", "Vence")]
                + [Paragraph(x, st["cbr"]) for x in ("Total", "Pagado", "Saldo")]]
        estilo = [("LINEBELOW", (0, 0), (-1, 0), .6, NEG), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                  ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]
        for c in d["compras"]:
            dias = (c.vence - hoy).days if c.vence else None
            vence = "sin fecha" if dias is None else (f"{c.vence:%d/%m/%Y}<br/><font color='#E8243C'>vencida hace {-dias} d</font>" if dias < 0
                                                     else f"{c.vence:%d/%m/%Y}<br/><font color='#6E6A60'>{'hoy' if dias == 0 else f'en {dias} d'}</font>")
            rows.append([Paragraph(f"C-{c.numero:05d}", st["c"]), Paragraph(c.factura or "—", st["c"]),
                         Paragraph(f"{c.fecha:%d/%m/%Y}" if c.fecha else "", st["c"]), Paragraph(vence, st["c"]),
                         Paragraph(p(c.total), st["cr"]), Paragraph(p(c.pagado), st["cr"]), Paragraph(f"<b>{p(c.saldo)}</b>", st["cr"])])
            estilo.append(("LINEABOVE", (0, len(rows) - 1), (-1, len(rows) - 1), .3, LIN))
            for pg in _cxp_pagos(c):
                medio = pg.concepto or (pg.medio.nombre if pg.medio else "")
                rows.append([Paragraph("", st["pg"]), Paragraph(f"Pago {pg.fecha:%d/%m/%y}" if pg.fecha else "Pago", st["pg"]),
                             Paragraph(medio, st["pg"]), "", "", Paragraph(p(pg.valor), ParagraphStyle("pgr", parent=st["pg"], alignment=2)), ""])
                estilo.append(("SPAN", (2, len(rows) - 1), (4, len(rows) - 1)))
        rows.append([Paragraph("", st["c"])] * 4 + [Paragraph(p(sum(c.total or 0 for c in d["compras"])), st["cbr"]),
                                                     Paragraph(p(sum(c.pagado or 0 for c in d["compras"])), st["cbr"]),
                                                     Paragraph(p(d["saldo"]), st["cbr"])])
        estilo += [("LINEABOVE", (0, len(rows) - 1), (-1, len(rows) - 1), .8, NEG),
                   ("BACKGROUND", (0, len(rows) - 1), (-1, len(rows) - 1), colors.HexColor("#FFF8DC"))]
        t = Table(rows, colWidths=anchos, repeatRows=1)
        t.setStyle(TableStyle(estilo))
        bloque += [Spacer(1, 4), t, Spacer(1, 14)]
        story.append(KeepTogether(bloque) if len(rows) < 25 else bloque[0])
        if len(rows) >= 25:
            story += bloque[1:]

    def pie(canvas, doc_):
        canvas.saveState(); canvas.setFont("Helvetica", 7.5); canvas.setFillColor(GRIS)
        canvas.drawString(doc_.leftMargin, 0.8 * cm, f"{cfg.nombre or 'Moto Speed'} · {titulo}")
        canvas.drawRightString(letter[0] - doc_.rightMargin, 0.8 * cm, f"Página {doc_.page}")
        canvas.restoreState()
    doc.build(story, onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf


# ================================================================ pagos hechos a proveedores
def pagos_prov_excel(grupos, desde, hasta, cfg, titulo):
    """grupos: [(nombre, nit, [PagoCompra])]. Hoja Resumen por proveedor y hoja Detalle de cada pago."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    _titulo(ws, titulo, f"{cfg.nombre or 'Moto Speed'} · del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} · generado {ahora():%d/%m/%Y %I:%M %p}", 4)
    _encabezado(ws, ["Proveedor", "NIT", "Pagos", "Total pagado"], [36, 16, 10, 16])
    f = 4
    for nombre, nit, pagos in grupos:
        ws.cell(row=f, column=1, value=nombre)
        ws.cell(row=f, column=2, value=nit or "")
        ws.cell(row=f, column=3, value=len(pagos))
        ws.cell(row=f, column=4, value=round(sum(p.valor or 0 for p in pagos))).number_format = PESOS
        f += 1
    ws.cell(row=f, column=1, value="TOTAL").font = Font(name=F, bold=True)
    c = _fx(ws, f, 3, f"=SUM(C4:C{f - 1})" if f > 4 else "=0", sum(len(p) for _, _, p in grupos)); c.font = Font(name=F, bold=True)
    c = _fx(ws, f, 4, f"=SUM(D4:D{f - 1})" if f > 4 else "=0", round(sum(p.valor or 0 for _, _, ps in grupos for p in ps)))
    c.number_format, c.font = PESOS, Font(name=F, bold=True)
    ws.freeze_panes = "A4"
    w2 = wb.create_sheet("Detalle de pagos")
    _titulo(w2, "Cada pago hecho", "Fecha, compra, factura, medio y de dónde salió la plata.", 8)
    _encabezado(w2, ["Proveedor", "Fecha del pago", "Compra", "Factura", "Medio", "Salió de", "Registró", "Valor"], [32, 14, 11, 16, 22, 18, 18, 14])
    f = 4
    for nombre, nit, pagos in grupos:
        for p in pagos:
            w2.cell(row=f, column=1, value=nombre)
            w2.cell(row=f, column=2, value=p.fecha.date() if p.fecha else None).number_format = "dd/mm/yyyy"
            w2.cell(row=f, column=3, value=f"C-{p.compra.numero:05d}")
            w2.cell(row=f, column=4, value=p.compra.factura or "")
            w2.cell(row=f, column=5, value=p.concepto or (p.medio.nombre if p.medio else ""))
            w2.cell(row=f, column=6, value=getattr(p, "_fuente", ""))
            w2.cell(row=f, column=7, value=getattr(p, "_usuario", ""))
            w2.cell(row=f, column=8, value=round(p.valor or 0)).number_format = PESOS
            f += 1
    w2.cell(row=f, column=1, value="TOTAL").font = Font(name=F, bold=True)
    c = _fx(w2, f, 8, f"=SUM(H4:H{f - 1})" if f > 4 else "=0", round(sum(p.valor or 0 for _, _, ps in grupos for p in ps)))
    c.number_format, c.font = PESOS, Font(name=F, bold=True)
    w2.freeze_panes = "A4"
    w2.auto_filter.ref = f"A3:H{max(f - 1, 3)}"
    return _guardar(wb)


def pagos_prov_pdf(grupos, desde, hasta, cfg, logo_path, titulo, usuario=""):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage

    def p_(v):
        v = round(v or 0)
        return ("-$ " if v < 0 else "$ ") + f"{abs(v):,.0f}".replace(",", ".")
    NEG, AMA, ROJO, GRIS, LIN = (colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C"),
                                 colors.HexColor("#6E6A60"), colors.HexColor("#DDD8CC"))
    st = {"t": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=NEG),
          "s": ParagraphStyle("s", fontName="Helvetica", fontSize=8.5, leading=11, textColor=GRIS),
          "h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11, leading=13, textColor=NEG),
          "hr": ParagraphStyle("hr", fontName="Helvetica-Bold", fontSize=11, leading=13, textColor=NEG, alignment=2),
          "c": ParagraphStyle("c", fontName="Helvetica", fontSize=8, leading=10),
          "cr": ParagraphStyle("cr", fontName="Helvetica", fontSize=8, leading=10, alignment=2),
          "cb": ParagraphStyle("cb", fontName="Helvetica-Bold", fontSize=8, leading=10),
          "cbr": ParagraphStyle("cbr", fontName="Helvetica-Bold", fontSize=8, leading=10, alignment=2),
          "k": ParagraphStyle("k", fontName="Helvetica", fontSize=7.5, leading=9, textColor=GRIS),
          "kv": ParagraphStyle("kv", fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=NEG)}
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=1.4 * cm, rightMargin=1.4 * cm, topMargin=1.2 * cm,
                            bottomMargin=1.4 * cm, title=titulo, author=cfg.nombre or "Moto Speed")
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255)); fondo.alpha_composite(im)
        lb = BytesIO(); fondo.convert("RGB").save(lb, "PNG"); lb.seek(0)
        logo = RLImage(lb, width=3.8 * cm, height=3.8 * cm * im.height / im.width)
    except Exception:
        logo = Paragraph(cfg.nombre or "Moto Speed", st["t"])
    datos = "<br/>".join(x for x in [f"<b>{(cfg.nombre or 'Moto Speed').upper()}</b>", f"NIT {cfg.nit}" if cfg.nit else "",
                                     cfg.direccion or "", cfg.ciudad or ""] if x)
    enc = Table([[logo, Paragraph(datos, ParagraphStyle("d", fontName="Helvetica", fontSize=8.5, leading=11, alignment=2))]], colWidths=[6 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    franja = Table([[""]], colWidths=[doc.width], rowHeights=[4])
    franja.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), AMA), ("LINEBELOW", (0, 0), (-1, -1), 2, ROJO)]))
    total = sum(p.valor or 0 for _, _, ps in grupos for p in ps)
    story = [enc, Spacer(1, 5), franja, Spacer(1, 8), Paragraph(titulo.upper(), st["t"]),
             Paragraph(f"Del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y} · generado el {ahora():%d/%m/%Y %I:%M %p}" + (f" por {usuario}" if usuario else ""), st["s"]),
             Spacer(1, 8)]
    k = Table([[Paragraph(x, st["k"]) for x in ("Total pagado", "Pagos", "Proveedores")],
               [Paragraph(p_(total), st["kv"]), Paragraph(str(sum(len(ps) for _, _, ps in grupos)), st["kv"]), Paragraph(str(len(grupos)), st["kv"])]],
              colWidths=[doc.width / 3] * 3)
    k.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .5, LIN), ("INNERGRID", (0, 0), (-1, -1), .5, LIN),
                           ("BACKGROUND", (0, 0), (0, 1), colors.HexColor("#FFF3C4")), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [k, Spacer(1, 12)]
    if not grupos:
        story.append(Paragraph("No hay pagos a proveedores en ese periodo.", st["s"]))
    for nombre, nit, pagos in grupos:
        th = Table([[Paragraph(nombre, st["h"]), Paragraph(f"Pagado {p_(sum(p.valor or 0 for p in pagos))}", st["hr"])]], colWidths=[doc.width * .62, doc.width * .38])
        th.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 1.2, NEG), ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        rows = [[Paragraph(x, st["cb"]) for x in ("Fecha", "Compra", "Factura", "Medio", "Salió de")] + [Paragraph("Valor", st["cbr"])]]
        for p in pagos:
            rows.append([Paragraph(f"{p.fecha:%d/%m/%Y}" if p.fecha else "", st["c"]), Paragraph(f"C-{p.compra.numero:05d}", st["c"]),
                         Paragraph(p.compra.factura or "—", st["c"]), Paragraph(p.concepto or (p.medio.nombre if p.medio else ""), st["c"]),
                         Paragraph(getattr(p, "_fuente", ""), st["c"]), Paragraph(p_(p.valor), st["cr"])])
        rows.append([Paragraph("", st["c"])] * 5 + [Paragraph(p_(sum(p.valor or 0 for p in pagos)), st["cbr"])])
        t = Table(rows, colWidths=[2.2 * cm, 2.2 * cm, 2.8 * cm, 4.2 * cm, 3.6 * cm, None], repeatRows=1)
        t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), .6, NEG), ("LINEBELOW", (0, 1), (-1, -2), .3, LIN),
                               ("LINEABOVE", (0, -1), (-1, -1), .8, NEG), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF8DC")),
                               ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        sub = [Paragraph(f"NIT {nit}", st["s"])] if nit else []
        bloque = [th] + sub + [Spacer(1, 4), t, Spacer(1, 14)]
        story += [KeepTogether(bloque)] if len(rows) < 30 else bloque

    def pie(canvas, doc_):
        canvas.saveState(); canvas.setFont("Helvetica", 7.5); canvas.setFillColor(GRIS)
        canvas.drawString(doc_.leftMargin, 0.8 * cm, f"{cfg.nombre or 'Moto Speed'} · {titulo}")
        canvas.drawRightString(letter[0] - doc_.rightMargin, 0.8 * cm, f"Página {doc_.page}")
        canvas.restoreState()
    doc.build(story, onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf


def toma_fisica_pdf(titulo, sub, filas, cfg, logo_path, valores=False, ciega=False):
    """PDF carta para la toma física. filas: (producto, sistema, físico, diferencia[, motivo]); sin contar = casilla en blanco.
    Con «ciega» es la planilla para contar sin ver el sistema: casillas «Conteo 1» y «Conteo 2» (reconteo)."""
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from PIL import Image as PILImage
    NEGRO, AMA, ROJO = colors.HexColor("#0B0A07"), colors.HexColor("#FFC400"), colors.HexColor("#E8243C")
    VERDE, LINEA = colors.HexColor("#178A4C"), colors.HexColor("#CFCABD")
    base = ParagraphStyle("b", fontName="Helvetica", fontSize=8, leading=9.6)
    num = lambda v: f"{v or 0:g}".replace(".", ",")
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=1.2 * cm, rightMargin=1.2 * cm, topMargin=1.1 * cm,
                            bottomMargin=1.4 * cm, title=titulo.capitalize(), author=cfg.nombre or "Moto Speed")
    try:
        im = PILImage.open(logo_path).convert("RGBA")
        fondo = PILImage.new("RGBA", im.size, (255, 255, 255, 255))
        fondo.alpha_composite(im)
        fondo.thumbnail((420, 420))     # el logo original pesa más de 1 MB
        lb = BytesIO()
        fondo.convert("RGB").save(lb, "PNG")
        lb.seek(0)
        logo = RLImage(lb, width=3.8 * cm, height=3.8 * cm * im.height / im.width)
    except Exception:
        logo = Paragraph(escape(cfg.nombre or "Moto Speed"), base)
    enc = Table([[logo, Paragraph(f"<b><font size='14'>{escape(titulo)}</font></b><br/>{escape(sub)}",
                                  ParagraphStyle("e", parent=base, fontSize=8.5, leading=15, alignment=2))]], colWidths=[4.4 * cm, None])
    enc.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), 3, AMA)]))
    if ciega:
        valores = False
        cab, anchos = ["Código", "Repuesto", "Ubicación", "Conteo 1", "Conteo 2"], [3.1 * cm, None, 2 * cm, 2.2 * cm, 2.2 * cm]
    else:
        cab = ["Código", "Repuesto", "Ubicación", "Sistema", "Físico", "Diferencia"] + (["Valor costo"] if valores else [])
        anchos = [3.1 * cm, None, 2 * cm, 1.6 * cm, 1.9 * cm, 1.9 * cm] + ([2.3 * cm] if valores else [])
    anchos[1] = doc.width - sum(a for a in anchos if a)
    datos, est, grupo, total = [cab], [], None, 0
    for p, sis, fis, dif, *mot in filas:
        nom = escape(p.nombre) + (f"<br/><font size='7.5' color='#A3172A'><b>Motivo:</b> {escape(mot[0])}</font>" if dif and mot and mot[0] else "")
        cat = p.categoria.nombre if p.categoria else "Sin categoría"
        if cat != grupo:
            grupo, i = cat, len(datos)
            datos.append([cat] + [""] * (len(cab) - 1))
            est += [("SPAN", (0, i), (-1, i)), ("BACKGROUND", (0, i), (-1, i), colors.HexColor("#FFF3C4")), ("FONT", (0, i), (-1, i), "Helvetica-Bold", 8.5)]
        i = len(datos)
        cods = "<b>" + escape(p.codigo_interno or p.codigo) + "</b>"
        if p.codigo_interno and p.codigo != p.codigo_interno:
            cods += f"<br/><font size='6.5' color='#6E6A60'>{escape(p.codigo)}</font>"
        if ciega:
            datos.append([Paragraph(cods, base), Paragraph(nom, base), Paragraph(escape(p.ubicacion or ""), base),
                          "" if fis is None else num(fis), ""])
            continue
        fila = [Paragraph(cods, base), Paragraph(nom, base), Paragraph(escape(p.ubicacion or ""), base), num(sis),
                "" if fis is None else num(fis), "" if dif is None else ("+" if dif > 0 else "") + num(dif)]
        if valores:
            v = round((dif or 0) * (p.costo_ref or p.ultimo_costo or 0))
            total += v
            fila.append(("-" if v < 0 else "") + "$" + f"{abs(v):,}".replace(",", "."))
        datos.append(fila)
        if dif:
            est += [("TEXTCOLOR", (5, i), (-1, i), VERDE if dif > 0 else ROJO), ("FONT", (5, i), (5, i), "Helvetica-Bold", 9)]
    if valores and filas:
        datos.append(["Total diferencias al costo"] + [""] * (len(cab) - 2) + [("-" if total < 0 else "") + "$" + f"{abs(total):,}".replace(",", ".")])
        est += [("SPAN", (0, -1), (-2, -1)), ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 9), ("LINEABOVE", (0, -1), (-1, -1), 1.2, NEGRO)]
    tb = Table(datos, colWidths=anchos, repeatRows=1)
    tb.setStyle(TableStyle([("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("BACKGROUND", (0, 0), (-1, 0), NEGRO), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                            ("FONT", (3, 1), (-1, -1), "Helvetica", 9), ("ALIGN", (3, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                            ("GRID", (0, 1), (-1, -1), .35, LINEA), ("TOPPADDING", (0, 0), (-1, -1), 6 if ciega else 3),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 6 if ciega else 3)] + est))

    def pie(c, d):
        c.saveState()
        c.setFont("Helvetica", 7.5)
        c.drawString(d.leftMargin, .8 * cm, "Contó: ______________________    Revisó: ______________________")
        c.drawRightString(letter[0] - d.rightMargin, .8 * cm, f"Página {d.page}")
        c.restoreState()
    doc.build([enc, Spacer(1, 8), tb if filas else Paragraph("No hay repuestos para mostrar.", base)], onFirstPage=pie, onLaterPages=pie)
    buf.seek(0)
    return buf
