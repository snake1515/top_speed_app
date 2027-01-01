"""Cálculos de reportes: ventas, costo, utilidad, gastos, nómina y ganancia neta."""
from collections import defaultdict
from datetime import datetime, timedelta
from io import BytesIO

from models import ahora
from models import (MOTIVOS_AJUSTE, Ajuste, Devolucion, Gasto, MovCaja, PagoNomina, Producto, Venta,
                    VentaItem, db)


def _rango(desde, hasta):
    return datetime.combine(desde, datetime.min.time()), datetime.combine(hasta + timedelta(days=1), datetime.min.time())


def datos_periodo(desde, hasta):
    """Lo que necesita resumen(), en una sola pasada. Para varios periodos que se cruzan (hoy, mes, 30 días) se trae
    una vez el más largo y se le pasa a cada resumen(): se ahorran consultas."""
    ini, fin = _rango(desde, hasta)
    return {
        "ventas": Venta.query.filter(Venta.fecha >= ini, Venta.fecha < fin, Venta.estado != "anulada").all(),
        "devs": (Devolucion.query.join(Venta).filter(Devolucion.fecha >= ini, Devolucion.fecha < fin,
                                                     Venta.estado != "anulada").all()),
        "gastos": Gasto.query.filter(Gasto.fecha >= ini, Gasto.fecha < fin, Gasto.anulado.is_(False)).all(),
        "nominas": PagoNomina.query.filter(PagoNomina.fecha_pago >= desde, PagoNomina.fecha_pago <= hasta,
                                           PagoNomina.anulada.is_(False)).all(),
        "ajustes": Ajuste.query.options(db.selectinload(Ajuste.items)).filter(Ajuste.fecha >= ini, Ajuste.fecha < fin, Ajuste.anulado.is_(False),
                                       Ajuste.motivo != "inicial").all(),
        # ingresos por medio (dinero real que entró)
        "movs": MovCaja.query.filter(MovCaja.fecha >= ini, MovCaja.fecha < fin, MovCaja.anulado.is_(False),
                                     MovCaja.origen.in_(["venta", "abono"])).all(),
    }


def resumen(desde, hasta, datos=None):
    ini, fin = _rango(desde, hasta)
    datos = datos or datos_periodo(desde, hasta)
    en = lambda nombre: [x for x in datos[nombre] if ini <= x.fecha < fin]
    ventas, devs = en("ventas"), en("devs")
    bruto = sum(v.total for v in ventas)
    iva = sum(v.iva for v in ventas)
    costo = sum(v.costo for v in ventas)
    dev_valor = sum(d.valor for d in devs)
    dev_iva = sum(d.iva for d in devs)
    dev_costo = sum(d.costo for d in devs)
    ventas_netas = bruto - dev_valor
    sin_iva = ventas_netas - (iva - dev_iva)
    costo_neto = costo - dev_costo
    utilidad_bruta = sin_iva - costo_neto
    gastos = en("gastos")
    total_gastos = sum(g.valor for g in gastos)
    gastos_cat = defaultdict(float)
    for g in gastos:
        gastos_cat[g.categoria] += g.valor
    nominas = [x for x in datos["nominas"] if desde <= x.fecha_pago <= hasta]
    total_nomina = sum(p.costo_empresa for p in nominas)
    ajustes = en("ajustes")
    perdidas = sum(a.valor if a.sentido == "salida" else -a.valor for a in ajustes)
    neta = utilidad_bruta - total_gastos - total_nomina - perdidas
    # por día
    dias = defaultdict(lambda: {"ventas": 0.0, "utilidad": 0.0})
    for v in ventas:
        k = v.fecha.date()
        dias[k]["ventas"] += v.total
        dias[k]["utilidad"] += v.total - v.iva - v.costo
    for d in devs:
        k = d.fecha.date()
        dias[k]["ventas"] -= d.valor
        dias[k]["utilidad"] -= d.valor - d.iva - d.costo
    serie = []
    d = desde
    while d <= hasta:
        serie.append((d, dias[d]["ventas"], dias[d]["utilidad"]))
        d += timedelta(days=1)
    movs = en("movs")
    por_medio = defaultdict(float)
    for m in movs:
        por_medio[m.medio.nombre] += m.valor
    return {
        "ventas": ventas, "num_ventas": len(ventas), "bruto": bruto, "devoluciones": dev_valor,
        "ventas_netas": ventas_netas, "iva": iva - dev_iva, "sin_iva": sin_iva, "costo": costo_neto,
        "utilidad_bruta": utilidad_bruta, "margen": (utilidad_bruta / sin_iva * 100) if sin_iva else 0,
        "gastos": total_gastos, "gastos_cat": sorted(gastos_cat.items(), key=lambda x: -x[1]),
        "nomina": total_nomina, "perdidas": perdidas, "neta": neta, "serie": serie,
        "por_medio": sorted(por_medio.items(), key=lambda x: -x[1]),
        "ticket_promedio": (bruto / len(ventas)) if ventas else 0,
        "credito": sum(v.saldo for v in ventas),
    }


def top_productos(desde, hasta, limite=15):
    ini, fin = _rango(desde, hasta)
    filas = (db.session.query(VentaItem.producto_id, VentaItem.codigo, VentaItem.nombre,
                              db.func.sum(VentaItem.cantidad - VentaItem.devuelto),
                              db.func.sum(VentaItem.neto * (VentaItem.cantidad - VentaItem.devuelto) / VentaItem.cantidad),
                              db.func.sum(VentaItem.costo_unitario * (VentaItem.cantidad - VentaItem.devuelto)))
             .join(Venta).filter(Venta.fecha >= ini, Venta.fecha < fin, Venta.estado != "anulada")
             .group_by(VentaItem.producto_id, VentaItem.codigo, VentaItem.nombre).all())
    out = [{"id": f[0], "codigo": f[1], "nombre": f[2], "cantidad": float(f[3] or 0), "ventas": float(f[4] or 0),
            "costo": float(f[5] or 0)} for f in filas]
    for o in out:
        o["utilidad"] = o["ventas"] - o["costo"]
    return sorted(out, key=lambda o: -o["ventas"])[:limite]


def sin_movimiento(dias=90, limite=30):
    """Repuestos con stock que no se venden hace tiempo (plata quieta)."""
    corte = ahora() - timedelta(days=dias)
    vendidos = {pid for (pid,) in db.session.query(VentaItem.producto_id).join(Venta)
                .filter(Venta.fecha >= corte, Venta.estado != "anulada").distinct()}
    prods = Producto.query.filter(Producto.activo.is_(True), Producto.stock > 0).all()
    quietos = [p for p in prods if p.id not in vendidos and p.creado and p.creado < corte]
    return sorted(quietos, key=lambda p: -p.valor_inventario)[:limite]


def excel(desde, hasta, cfg):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    r = resumen(desde, hasta)
    wb = Workbook()
    titulo = Font(bold=True, size=14)
    neg = Font(bold=True, color="FFFFFF")
    relleno = PatternFill("solid", fgColor="0B0A07")
    moneda = '"$" #,##0'

    def hoja(ws, encabezados, filas, formatos=None):
        ws.append(encabezados)
        for c in ws[ws.max_row]:
            c.font = neg
            c.fill = relleno
            c.alignment = Alignment(vertical="center")
        for f in filas:
            ws.append(list(f))
        for i, _ in enumerate(encabezados, 1):
            ws.column_dimensions[get_column_letter(i)].width = 18
        for col, fmt in (formatos or {}).items():
            for celda in ws[col][1:]:
                celda.number_format = fmt
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Resumen"
    ws.append([f"{cfg.nombre} · Resultados del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y}"])
    ws["A1"].font = titulo
    ws.append([])
    for etq, val in [("Ventas brutas", r["bruto"]), ("Devoluciones", -r["devoluciones"]),
                     ("Ventas netas (con IVA)", r["ventas_netas"]), ("IVA", -r["iva"]),
                     ("Ventas sin IVA", r["sin_iva"]), ("Costo de lo vendido (promedio)", -r["costo"]),
                     ("Utilidad bruta", r["utilidad_bruta"]), ("Gastos", -r["gastos"]),
                     ("Nómina (costo empresa)", -r["nomina"]), ("Pérdidas por ajustes", -r["perdidas"]),
                     ("GANANCIA NETA", r["neta"])]:
        ws.append([etq, round(val)])
        ws.cell(ws.max_row, 2).number_format = moneda
    ws.cell(ws.max_row, 1).font = Font(bold=True)
    ws.cell(ws.max_row, 2).font = Font(bold=True)
    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 18

    ws = wb.create_sheet("Ventas")
    hoja(ws, ["Folio", "Fecha", "Cliente", "Vendedor", "Origen", "Total", "Devuelto", "IVA", "Costo", "Utilidad",
              "Pagado", "Saldo", "Estado"],
         [(v.folio, v.fecha.strftime("%Y-%m-%d %H:%M"), v.cliente_nombre or "", v.usuario.nombre if v.usuario else "",
           v.origen, v.total, v.devuelto, v.iva, round(v.costo), round(v.ganancia), v.pagado, v.saldo, v.estado)
          for v in r["ventas"]], {c: moneda for c in "FGHIJKL"})

    ws = wb.create_sheet("Más vendidos")
    hoja(ws, ["Código", "Repuesto", "Unidades", "Ventas", "Costo", "Utilidad"],
         [(t["codigo"], t["nombre"], t["cantidad"], round(t["ventas"]), round(t["costo"]), round(t["utilidad"]))
          for t in top_productos(desde, hasta, 500)], {c: moneda for c in "DEF"})

    ws = wb.create_sheet("Inventario")
    prods = Producto.query.filter(Producto.activo.is_(True)).order_by(Producto.nombre).all()
    hoja(ws, ["Código", "Repuesto", "Categoría", "Marca", "Ubicación", "Stock", "Mínimo", "Costo promedio",
              "Valor inventario", "Precio detal", "Precio mayor", "Precio taller"],
         [(p.codigo, p.nombre, p.categoria.nombre if p.categoria else "", p.marca or "", p.ubicacion or "",
           p.stock, p.stock_minimo, round(p.costo_promedio), round(p.valor_inventario), p.precio_detal,
           p.precio_mayor, p.precio_taller) for p in prods], {c: moneda for c in "HIJKL"})

    ws = wb.create_sheet("Gastos")
    ini, fin = _rango(desde, hasta)
    gastos = Gasto.query.filter(Gasto.fecha >= ini, Gasto.fecha < fin, Gasto.anulado.is_(False)).order_by(Gasto.fecha).all()
    hoja(ws, ["Fecha", "Categoría", "Descripción", "Valor", "Medio"],
         [(g.fecha.strftime("%Y-%m-%d"), g.categoria, g.descripcion, g.valor, g.medio.nombre if g.medio else "")
          for g in gastos], {"D": moneda})

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


__all__ = ["resumen", "top_productos", "sin_movimiento", "excel", "MOTIVOS_AJUSTE"]


# ------------------------------------------------------------------ indicadores de inventario
def valor_inventario_en(momento):
    """Valor del inventario (al costo promedio) en un momento: último saldo de cada repuesto antes de esa hora.
    Devuelve (total, {producto_id: valor})."""
    from models import Movimiento
    ult = (db.session.query(db.func.max(Movimiento.id)).filter(Movimiento.fecha < momento)
           .group_by(Movimiento.producto_id).subquery())
    filas = (db.session.query(Movimiento.producto_id, Movimiento.saldo, Movimiento.costo_promedio)
             .filter(Movimiento.id.in_(db.select(ult))).all())
    por = {pid: max(saldo or 0, 0) * (cp or 0) for pid, saldo, cp in filas}
    return sum(por.values()), por


def indicadores(desde, hasta):
    """Rotación del inventario, días de inventario, rankings (más vendido / más rentable) y clasificación ABC."""
    ini, fin = _rango(desde, hasta)
    dias = (hasta - desde).days + 1
    ventas = {o["id"]: o for o in top_productos(desde, hasta, limite=100000)}
    inv_ini, por_ini = valor_inventario_en(ini)
    inv_fin, por_fin = valor_inventario_en(fin)
    # Inventario promedio: se mide cada semana (si el negocio empezó dentro del periodo, desde el primer movimiento).
    from models import Movimiento
    primero = db.session.query(db.func.min(Movimiento.fecha)).scalar()
    arranque = max(ini, primero) if primero else ini
    puntos, t = [], arranque
    while t < fin:
        puntos.append(valor_inventario_en(t + timedelta(hours=23, minutes=59))[0])
        t += timedelta(days=7)
    puntos.append(inv_fin)
    promedio = sum(puntos) / len(puntos) if puntos else 0
    dias_efectivos = max((fin - arranque).days, 1)
    costo_ventas = sum(o["costo"] for o in ventas.values())
    rotacion = costo_ventas / promedio if promedio else None
    dias_inv = dias_efectivos / rotacion if rotacion else None

    prods = {p.id: p for p in Producto.query.filter(
        db.or_(Producto.activo.is_(True), Producto.id.in_(list(ventas) or [0]))).all()}
    filas = []
    for pid, p in prods.items():
        v = ventas.get(pid, {"cantidad": 0, "ventas": 0, "costo": 0, "utilidad": 0})
        if not v["cantidad"] and (p.stock or 0) <= 0 and not p.virtual:
            continue
        diario = v["cantidad"] / dias if dias else 0
        prom_p = (por_ini.get(pid, 0) + por_fin.get(pid, 0)) / 2
        filas.append({
            "p": p, "cantidad": v["cantidad"], "ventas": v["ventas"], "costo": v["costo"], "utilidad": v["utilidad"],
            "margen": v["utilidad"] / v["ventas"] * 100 if v["ventas"] else None,
            "stock": 0 if p.virtual else (p.stock or 0), "valor": p.valor_inventario,
            "cobertura": ((p.stock or 0) / diario) if diario and not p.virtual else None,
            "rotacion": (v["costo"] / prom_p) if prom_p else None,
        })

    # ABC por utilidad: A = el grupo que deja el 80 % de la utilidad, B = el siguiente 15 %, C = el resto
    total_util = sum(max(f["utilidad"], 0) for f in filas)
    acum = 0
    for f in sorted(filas, key=lambda f: -f["utilidad"]):
        if f["utilidad"] > 0 and total_util:
            antes = acum / total_util
            acum += f["utilidad"]
            f["abc"] = "A" if antes < 0.80 else ("B" if antes < 0.95 else "C")
        else:
            f["abc"] = "C"
    abc = {k: {"n": 0, "utilidad": 0.0, "ventas": 0.0} for k in "ABC"}
    for f in filas:
        abc[f["abc"]]["n"] += 1
        abc[f["abc"]]["utilidad"] += f["utilidad"]
        abc[f["abc"]]["ventas"] += f["ventas"]

    vendidos = [f for f in filas if f["cantidad"] > 0]
    return {
        "dias": dias, "inv_ini": inv_ini, "inv_fin": inv_fin, "promedio": promedio, "costo_ventas": costo_ventas,
        "rotacion": rotacion, "dias_inv": dias_inv, "dias_efectivos": dias_efectivos,
        "anual": (rotacion * 365 / dias_efectivos) if rotacion else None,
        "por_unidades": sorted(vendidos, key=lambda f: -f["cantidad"])[:10],
        "por_ventas": sorted(vendidos, key=lambda f: -f["ventas"])[:10],
        "por_utilidad": sorted(vendidos, key=lambda f: -f["utilidad"])[:10],
        "por_margen": sorted([f for f in vendidos if f["utilidad"] > 0], key=lambda f: -(f["margen"] or 0))[:10],
        "agotarse": sorted([f for f in filas if f["cobertura"] is not None and f["cobertura"] < 15],
                           key=lambda f: f["cobertura"])[:15],
        "sobrestock": sorted([f for f in filas if f["cobertura"] is not None and f["cobertura"] > 180],
                             key=lambda f: -f["valor"])[:15],
        "filas": sorted(filas, key=lambda f: (-f["utilidad"], -f["ventas"])), "abc": abc, "total_util": total_util,
    }


def forma_pago(v):
    """Cómo se pagó una venta: «Efectivo», «Efectivo $10.000 + BOLD $5.000», «Crédito (debe $8.000)»."""
    p = lambda x: "$" + f"{round(x):,}".replace(",", ".")
    medios = defaultdict(float)
    for pago in v.pagos:
        if not pago.anulado:
            medios[pago.medio.nombre] += pago.valor
    partes = [f"{m} {p(x)}" for m, x in medios.items()]
    if v.saldo:
        partes.append(f"Crédito (debe {p(v.saldo)})")
    elif len(medios) == 1:
        partes = list(medios)
    return " + ".join(partes) or "Sin pago registrado"


def forma_salida(x, mayor=False):
    """Con qué y de dónde se pagó algo (pago a proveedor, gasto o nómina): «Efectivo · caja del día»."""
    if not x.medio:
        return getattr(x, "concepto", None) or "Sin medio registrado"
    if mayor:
        return f"{x.medio.nombre} · caja mayor"
    return f"{x.medio.nombre} · caja del día" if x.mov_caja_id else x.medio.nombre


def forma_compra(c):
    """Cómo va pagada una compra: «Efectivo · caja del día», «BOLD $5.000 + Crédito (debe $3.000)»."""
    p = lambda v: "$" + f"{round(v):,}".replace(",", ".")
    medios = defaultdict(float)
    for pg in c.pagos:
        medios[forma_salida(pg, bool(pg.mov_mayor_id))] += pg.valor
    solo = len(medios) == 1 and not c.saldo
    partes = list(medios) if solo else [f"{m} {p(v)}" for m, v in medios.items()]
    if c.saldo:
        partes.append(f"Crédito (debe {p(c.saldo)})")
    return " + ".join(partes) or "Sin pago registrado"


def totales_por_medio(ventas, compras, gastos, nominas):
    """Totalizador del día: cuánto de las ventas, compras y gastos fue en efectivo, BOLD, otros y a crédito."""
    col = defaultdict(lambda: [0.0, 0.0, 0.0])
    col["Efectivo"], col["BOLD"]
    credito = [sum(v.saldo for v in ventas), sum(c.saldo for c in compras), 0.0]
    for i, docs in enumerate((ventas, compras)):
        for d in docs:
            for pg in d.pagos:
                if not getattr(pg, "anulado", False):
                    col[pg.medio.nombre if pg.medio else "Sin medio"][i] += pg.valor
    for g in gastos:
        col[g.medio.nombre if g.medio else "Sin medio"][2] += g.valor
    for n in nominas:
        col[n.medio.nombre if n.medio else "Sin medio"][2] += n.costo_empresa
    filas = list(col.items()) + [("Crédito", credito)]
    return filas, [sum(f[1][i] for f in filas) for i in range(3)]


def medios_mano_obra(manos):
    """{id de la mano de obra: {medio: valor}} según cómo la pagó el cliente (puede ser mixto)."""
    ids = {m.id: [int(x) for x in (m.movs or "").split(",") if x.strip().isdigit()] for m in manos}
    todos = [x for l in ids.values() for x in l]
    movs = {x.id: x for x in MovCaja.query.filter(MovCaja.id.in_(todos)).all()} if todos else {}
    res = {}
    for m in manos:
        medios = defaultdict(float)
        for x in ids[m.id]:
            if x in movs and not movs[x].anulado:
                medios[movs[x].medio.nombre] += movs[x].valor
        res[m.id] = dict(medios) or {"Sin medio registrado": m.valor}
    return res


def resumen_dia(dia):
    """Todo lo de un día, con detalle: ventas, plata que entró, compras, pagos a proveedores y gastos."""
    from sqlalchemy.orm import selectinload
    from models import Compra, CompraItem, ManoObra, MovCajaMayor, PagoCompra, PagoMecanico, PagoVenta
    ini, fin = _rango(dia, dia)
    r = resumen(dia, dia)
    if r["ventas"]:                      # de una vez ítems y pagos (si no, una consulta por cada venta)
        Venta.query.options(selectinload(Venta.items), selectinload(Venta.pagos)).filter(
            Venta.id.in_([v.id for v in r["ventas"]])).populate_existing().all()
    ventas = sorted(r["ventas"], key=lambda v: v.fecha)
    ingresos = defaultdict(float)        # por medio: lo cobrado de ventas y abonos
    por_cobrar = 0.0                     # «Crédito contraentrega»: figura como pago pero la plata no ha llegado
    for p in (PagoVenta.query.join(Venta).filter(PagoVenta.fecha >= ini, PagoVenta.fecha < fin,
                                                 PagoVenta.anulado.is_(False), Venta.estado != "anulada").all()):
        if "contraentrega" in (p.medio.nombre or "").lower():
            por_cobrar += p.valor
        else:
            ingresos[p.medio.nombre] += p.valor
    extras = (MovCaja.query.filter(MovCaja.fecha >= ini, MovCaja.fecha < fin, MovCaja.anulado.is_(False),
                                   MovCaja.tipo == "ingreso", MovCaja.origen == "manual").order_by(MovCaja.fecha).all())
    # mano de obra: es del mecánico, se muestra aparte (cómo la pagó el cliente y qué se le entregó a él)
    p_ = lambda x: "$" + f"{round(x):,}".replace(",", ".")
    manos = ManoObra.query.filter(ManoObra.fecha >= ini, ManoObra.fecha < fin, ManoObra.anulado.is_(False)).order_by(ManoObra.fecha).all()
    mo_medios = medios_mano_obra(manos)
    mano_obra, mo_por_medio, mo_venta = sum(m.valor for m in manos), defaultdict(float), defaultdict(list)
    formas_mo = {}
    for m in manos:
        md = mo_medios[m.id]
        formas_mo[m.id] = next(iter(md)) if len(md) == 1 else " + ".join(f"{k} {p_(x)}" for k, x in md.items())
        mo_venta[m.venta_id].append(m)
        for k, x in md.items():
            mo_por_medio[k] += x
    pagos_mec = PagoMecanico.query.filter(PagoMecanico.fecha >= ini, PagoMecanico.fecha < fin,
                                          PagoMecanico.anulado.is_(False)).order_by(PagoMecanico.fecha).all()
    compras = Compra.query.options(selectinload(Compra.items).selectinload(CompraItem.producto), selectinload(Compra.pagos),
                                   selectinload(Compra.proveedor)).filter(Compra.fecha >= ini, Compra.fecha < fin,
                                  Compra.anulada.is_(False)).order_by(Compra.fecha).all()
    pagos = (PagoCompra.query.join(Compra).filter(PagoCompra.fecha >= ini, PagoCompra.fecha < fin,
                                                  Compra.anulada.is_(False)).order_by(PagoCompra.fecha).all())
    gastos = Gasto.query.filter(Gasto.fecha >= ini, Gasto.fecha < fin,
                                Gasto.anulado.is_(False)).order_by(Gasto.fecha).all()
    nominas = PagoNomina.query.filter(PagoNomina.fecha_pago == dia, PagoNomina.anulada.is_(False)).all()
    de_mayor = {m.ref_id for m in MovCajaMayor.query.filter(
        MovCajaMayor.origen == "gasto", MovCajaMayor.anulado.is_(False), MovCajaMayor.gmf_de_id.is_(None),
        MovCajaMayor.ref_id.in_([g.id for g in gastos])).all()} if gastos else set()
    filas_medio, suma_medio = totales_por_medio(ventas, compras, gastos, nominas)
    faltan = [k for k in mo_por_medio if k not in {m for m, _ in filas_medio}]
    filas_medio = filas_medio[:-1] + [(k, [0.0, 0.0, 0.0]) for k in faltan] + filas_medio[-1:]
    return {
        "filas_medio": filas_medio, "suma_medio": suma_medio,
        "formas_compra": {c.id: forma_compra(c) for c in compras},
        "formas_pago": {p.id: forma_salida(p, bool(p.mov_mayor_id)) for p in pagos},
        "formas_gasto": {g.id: forma_salida(g, g.id in de_mayor) for g in gastos},
        "formas_nomina": {n.id: forma_salida(n) for n in nominas},
        "dia": dia, "r": r, "ventas": ventas, "formas": {v.id: forma_pago(v) for v in ventas}, "ingresos": sorted(ingresos.items(), key=lambda x: -x[1]),
        "por_cobrar": por_cobrar, "extras": extras, "mano_obra": mano_obra,
        "manos": manos, "formas_mo": formas_mo, "mo_por_medio": dict(mo_por_medio), "mo_venta": dict(mo_venta), "pagos_mec": pagos_mec,
        "total_ingresos": sum(ingresos.values()) + sum(m.valor for m in extras),
        "compras": compras, "total_compras": sum(c.total for c in compras), "saldo_compras": sum(c.saldo for c in compras),
        "pagos": pagos, "total_pagos": sum(p.valor for p in pagos),
        "gastos": gastos, "nominas": nominas,
        "total_gastos": sum(g.valor for g in gastos) + sum(n.costo_empresa for n in nominas),
    }


def texto_dia(d, negocio):
    """El resumen del día en texto, para pegar en WhatsApp."""
    p = lambda v: "$" + f"{round(v):,}".replace(",", ".")
    c = lambda q: f"{q:g}"
    lineas = [f"*{negocio} – Resumen del {d['dia'].strftime('%d/%m/%Y')}*", "",
              f"*Ventas: {p(d['r']['ventas_netas'])}* ({d['r']['num_ventas']})"]
    for v in d["ventas"]:
        lineas.append(f"_{v.folio} · {d['formas'][v.id]}_")
        for it in v.items:
            lineas.append(f"• {c(it.cantidad)} × {it.nombre}: {p(it.total)}")
        if v.descuento:
            lineas.append(f"• Descuento: −{p(v.descuento)} → total {p(v.total)}")
        for m in d["mo_venta"].get(v.id, []):
            lineas.append(f"• Mano de obra mecánico: {p(m.valor)} _{d['formas_mo'][m.id]}_ (no es venta)")
    lineas += ["", f"*Ingresos: {p(d['total_ingresos'])}*"]
    lineas += [f"• {m}: {p(v)}" for m, v in d["ingresos"]]
    lineas += [f"• {m.concepto}: {p(m.valor)}" for m in d["extras"]]
    if d["por_cobrar"]:
        lineas.append(f"• Por cobrar contraentrega: {p(d['por_cobrar'])}")
    if d["manos"] or d["pagos_mec"]:
        lineas += ["", f"*Mano de obra del mecánico: {p(d['mano_obra'])}* (es de él, no es venta)"]
        lineas += [f"• Cobrada por {m}: {p(x)}" for m, x in d["mo_por_medio"].items()]
        for x in d["pagos_mec"]:
            lineas.append(f"• Pagado al mecánico: {p(x.valor)} _Efectivo · {'caja mayor' if x.fuente == 'mayor' else 'caja del día'}_"
                          + (f" (comisión {p(x.comision)})" if x.comision else ""))
    lineas += ["", f"*Compras: {p(d['total_compras'])}*"]
    for x in d["compras"]:
        lineas.append(f"• {x.proveedor.nombre if x.proveedor else 'Sin proveedor'}: {p(x.total)} _{d['formas_compra'][x.id]}_")
    if d["pagos"]:
        lineas += ["", f"*Pagado a proveedores: {p(d['total_pagos'])}*"]
        lineas += [f"• {x.compra.proveedor.nombre if x.compra.proveedor else 'Sin proveedor'}: {p(x.valor)} _{d['formas_pago'][x.id]}_"
                   for x in d["pagos"]]
    lineas += ["", f"*Gastos: {p(d['total_gastos'])}*"]
    lineas += [f"• {g.descripcion}: {p(g.valor)} _{d['formas_gasto'][g.id]}_" for g in d["gastos"]]
    lineas += [f"• Nómina {n.empleado.nombre}: {p(n.costo_empresa)} _{d['formas_nomina'][n.id]}_" for n in d["nominas"]]
    for i, titulo in enumerate(("Ventas", "Compras", "Gastos")):
        lineas += ["", f"*TOTALES {titulo.upper()}: {p(d['suma_medio'][i])}*"]
        lineas += [f"• Total {m}: {p(f[i])}" for m, f in d["filas_medio"] if f[i] or (i == 0 and m in ("Efectivo", "BOLD", "Crédito"))]
    lineas += ["", f"*Ganancia del día: {p(d['r']['neta'])}*"]
    return "\n".join(lineas)


def movimientos(desde, hasta):
    """Todos los movimientos de un periodo en orden: plata (caja del día y caja mayor) e inventario."""
    from models import MovCajaMayor, Movimiento
    ini, fin = _rango(desde, hasta)
    plata = []
    for modelo, caja, entra in ((MovCaja, "Caja del día", "ingreso"), (MovCajaMayor, "Caja mayor", "entrada")):
        for m in modelo.query.filter(modelo.fecha >= ini, modelo.fecha < fin, modelo.anulado.is_(False)).all():
            plata.append({"fecha": m.fecha, "caja": caja, "medio": m.medio.nombre, "concepto": m.concepto,
                          "entrada": m.valor if m.tipo == entra else 0, "salida": 0 if m.tipo == entra else m.valor})
    plata.sort(key=lambda x: x["fecha"])
    kardex = Movimiento.query.filter(Movimiento.fecha >= ini, Movimiento.fecha < fin).order_by(
        Movimiento.fecha, Movimiento.id).all()
    return plata, kardex


def excel_movimientos(desde, hasta, cfg):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    plata, kardex = movimientos(desde, hasta)
    wb = Workbook()

    def hoja(ws, encabezados, filas, anchos):
        ws.append([f"{cfg.nombre} · {ws.title} del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y}"])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append(encabezados)
        for c in ws[2]:
            c.font = Font(bold=True)
        for f in filas:
            ws.append(f)
            for c in ws[ws.max_row]:
                if isinstance(c.value, datetime):
                    c.number_format = "dd/mm/yyyy hh:mm"
                elif isinstance(c.value, (int, float)):
                    c.number_format = "#,##0.##"
        for letra, ancho in zip("ABCDEFGH", anchos):
            ws.column_dimensions[letra].width = ancho
        ws.freeze_panes = "A3"

    wb.active.title = "Dinero"
    hoja(wb.active, ["Fecha", "Caja", "Medio", "Concepto", "Entrada", "Salida"],
         [[m["fecha"], m["caja"], m["medio"], m["concepto"], m["entrada"], m["salida"]] for m in plata],
         [17, 14, 16, 60, 13, 13])
    hoja(wb.create_sheet("Inventario"), ["Fecha", "Repuesto", "Movimiento", "Documento", "Cantidad", "Saldo", "Usuario"],
         [[k.fecha, k.producto.nombre, k.tipo_nombre, k.documento or "", k.cantidad, k.saldo,
           k.usuario.nombre if k.usuario else ""] for k in kardex],
         [17, 48, 22, 16, 11, 11, 22])
    # el texto que empieza por «=» no debe quedar como fórmula
    for ws in wb.worksheets:
        for fila in ws.iter_rows():
            for c in fila:
                if isinstance(c.value, str) and c.value.startswith("="):
                    c.data_type = "s"
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
