"""Lógica de negocio: inventario con costo promedio ponderado, caja, ventas, cartera,
compras, ajustes, devoluciones y pedidos de la tienda.

Cada función valida y mueve inventario y dinero. Si algo no cuadra lanza ErrorNegocio
con los mensajes para el usuario. El commit lo hace quien llama (todo o nada).
"""
import json
import re
import secrets
from datetime import timedelta

from models import (CATEGORIAS_CAJA_MENOR, CLASE_EGRESO, Gasto, RESULTADOS_VISITA, Visita, MOTIVOS_AJUSTE, Ajuste, AjusteItem, Cliente, Compra, CompraItem, Cotizacion,
                    Devolucion, MedioPago, Mensaje, MovCaja, ORIGENES_REVERSIBLES, Movimiento, PagoCompra, PagoVenta, Pedido,
                    PedidoItem, Producto, Turno, Venta, VentaItem, ahora, config, db, siguiente,
                    Categoria, Proveedor, asignar_codigo_interno, TIPOS_MOV)
from sqlalchemy import or_

TOL = 1e-6


class ErrorNegocio(Exception):
    def __init__(self, errores):
        self.errores = errores if isinstance(errores, list) else [errores]
        super().__init__("; ".join(self.errores))


def pesos(v):
    v = round(v or 0)
    return ("-$ " if v < 0 else "$ ") + f"{abs(v):,.0f}".replace(",", ".")


def cant(v):
    v = v or 0
    return f"{v:,.0f}".replace(",", ".") if abs(v - round(v)) < TOL else f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ================================================================ inventario
def promedio_ponderado(stock, costo_actual, cantidad, costo_unitario):
    """Costo promedio ponderado al recibir una entrada."""
    stock = max(stock or 0, 0)
    nuevo = stock + cantidad
    if stock <= TOL or nuevo <= TOL:
        return costo_unitario
    return (stock * (costo_actual or 0) + cantidad * costo_unitario) / nuevo


def quitar_de_promedio(stock, costo_prom, cantidad, costo_unit):
    """Inverso: saca una entrada del costo promedio (al anular una compra)."""
    restante = (stock or 0) - cantidad
    if restante <= TOL:
        return costo_prom
    return max(((stock or 0) * (costo_prom or 0) - cantidad * costo_unit) / restante, 0)


def bloquear(ids):
    """Trae los productos bloqueados para que dos cajas no descuenten el mismo stock a la vez."""
    ids = sorted(set(int(i) for i in ids))
    if not ids:
        return {}
    filas = Producto.query.filter(Producto.id.in_(ids)).order_by(Producto.id).with_for_update().all()
    return {p.id: p for p in filas}


def _kardex(p, tipo, cantidad, costo, doc, doc_tipo, doc_id, usuario_id, nota=None, fecha=None):
    db.session.add(Movimiento(fecha=fecha or ahora(), producto=p, tipo=tipo, cantidad=cantidad,
                              costo_unitario=costo, saldo=p.stock, costo_promedio=p.costo_promedio,
                              documento=doc, doc_tipo=doc_tipo, doc_id=doc_id, usuario_id=usuario_id,
                              nota=(nota or "")[:255] or None))


def corregir_costo(p, usuario, costo):
    """Corrige el costo de un repuesto mal cargado y el de las ventas que salieron con ese costo errado.
    No mueve existencias ni plata. Devuelve los folios de las ventas corregidas."""
    costo = round(costo or 0)
    if costo <= 0:
        raise ErrorNegocio("Escribe el costo de compra correcto (mayor a 0).")
    antes = p.costo_ref
    if abs(antes - costo) < 0.5:
        raise ErrorNegocio(f"«{p.nombre}» ya tiene ese costo.")
    if p.virtual:
        p.costo_virtual = costo
    else:
        p.costo_promedio = costo
    p.ultimo_costo = costo
    folios = []
    for it in VentaItem.query.filter_by(producto_id=p.id).all():
        if it.venta.anulada or (it.por_surtir or 0) > TOL or abs((it.costo_unitario or 0) - antes) > 0.5:
            continue
        it.costo_unitario = costo
        it.venta.costo = round(sum(i.costo_unitario * i.cantidad for i in it.venta.items), 2)
        if it.venta.folio not in folios:
            folios.append(it.venta.folio)
    _kardex(p, "corrige_costo", 0, costo, "Corrección de costo", "producto", p.id, usuario.id,
            nota=f"Antes {pesos(antes)}" + (f" · ventas {', '.join(folios)}" if folios else ""))
    return folios


def entrada(p, cantidad, costo_unit, tipo, doc, doc_tipo, doc_id, usuario_id, nota=None, fecha=None,
            actualizar_ultimo=False):
    """Suma al inventario y recalcula el costo promedio."""
    if cantidad <= 0:
        raise ErrorNegocio(f"La cantidad de «{p.nombre}» debe ser mayor a 0.")
    if costo_unit < 0:
        raise ErrorNegocio(f"El costo de «{p.nombre}» no puede ser negativo.")
    if p.virtual:
        p.virtual = False   # llegaron unidades reales: sale de la bodega virtual
    p.costo_promedio = round(promedio_ponderado(p.stock, p.costo_promedio, cantidad, costo_unit), 4)
    p.stock = (p.stock or 0) + cantidad
    if actualizar_ultimo:
        p.ultimo_costo = costo_unit
    _kardex(p, tipo, cantidad, costo_unit, doc, doc_tipo, doc_id, usuario_id, nota, fecha)


def salida(p, cantidad, tipo, doc, doc_tipo, doc_id, usuario_id, nota=None, permitir_negativo=False):
    """Resta del inventario al costo promedio vigente. Devuelve el costo unitario usado."""
    if cantidad <= 0:
        raise ErrorNegocio(f"La cantidad de «{p.nombre}» debe ser mayor a 0.")
    if not permitir_negativo and (p.stock or 0) + TOL < cantidad:
        raise ErrorNegocio(f"No hay suficiente «{p.nombre}» ({p.codigo}): hay {cant(p.stock)} y se piden {cant(cantidad)}.")
    costo = p.costo_promedio or 0
    p.stock = (p.stock or 0) - cantidad
    _kardex(p, tipo, -cantidad, costo, doc, doc_tipo, doc_id, usuario_id, nota)
    if tipo == "venta" and p.volver_virtual and not p.virtual and abs(p.stock or 0) <= TOL:
        # se vendió la última unidad: vuelve a la bodega virtual para seguir vendiéndolo sin tenerlo
        p.virtual = True
        p.stock = 0
        p.costo_virtual = round(p.ultimo_costo or p.costo_promedio or p.costo_virtual or 0)
    return costo


def reservado_por_producto(excluir_pedido=None):
    """Unidades apartadas por pedidos web pendientes y vigentes."""
    cfg = config()
    limite = ahora() - timedelta(hours=cfg.reserva_horas or 48)
    q = (db.session.query(PedidoItem.producto_id, db.func.sum(PedidoItem.cantidad))
         .join(Pedido).filter(Pedido.estado == "pendiente",
                              or_(Pedido.fecha >= limite, Pedido.pagado_wompi > 0)))  # pagado en línea: no vence
    if excluir_pedido:
        q = q.filter(Pedido.id != excluir_pedido)
    return {pid: float(c or 0) for pid, c in q.group_by(PedidoItem.producto_id).all()}


# ====================================================================== caja
def turno_abierto():
    return Turno.query.filter_by(estado="abierto").order_by(Turno.id.desc()).first()


def efectivo():
    from flask import g, has_app_context
    if has_app_context() and g.get("ref_efectivo") is not None:      # ya se buscó en esta misma petición
        m = db.session.get(MedioPago, g.ref_efectivo[0])
        if m is not None and m.tipo == "efectivo":
            return m
    m = MedioPago.query.filter_by(tipo="efectivo").order_by(MedioPago.id).first()
    if m is not None and has_app_context():
        g.ref_efectivo = (m.id, m)
    if m is None:
        m = MedioPago(nombre="Efectivo", tipo="efectivo", orden=0)
        db.session.add(m)
        db.session.flush()
    return m


def abrir_turno(usuario, base, nota="", uid=None):
    if uid:
        ya = Turno.query.filter_by(uid=uid).first()
        if ya is not None:
            return ya
    if turno_abierto():
        raise ErrorNegocio("Ya hay una caja abierta. Ciérrala antes de abrir otra.")
    if base < 0:
        raise ErrorNegocio("La base no puede ser negativa.")
    t = Turno(numero=siguiente("sig_turno"), usuario_id=usuario.id, base=round(base),
              nota_apertura=(nota or "").strip()[:255] or None, uid=uid)
    db.session.add(t)
    db.session.flush()
    return t


def resumen_turno(t):
    """Totales del turno por medio de pago y efectivo que debería haber."""
    movs = t.movimientos.filter_by(anulado=False).all()
    medios = {}
    for m in movs:
        d = medios.setdefault(m.medio_id, {"medio": m.medio, "ingresos": 0.0, "egresos": 0.0})
        d["ingresos" if m.tipo == "ingreso" else "egresos"] += m.valor
    for d in medios.values():
        d["neto"] = d["ingresos"] - d["egresos"]
    ef = efectivo()
    d_ef = medios.get(ef.id, {"ingresos": 0.0, "egresos": 0.0, "neto": 0.0})
    esperado = (t.base or 0) + d_ef["neto"]
    por_origen = {}
    for m in movs:
        k = (m.origen, m.tipo)
        por_origen[k] = por_origen.get(k, 0) + m.valor
    ventas = Venta.query.filter(Venta.turno_id == t.id, Venta.estado != "anulada").all()
    salidas = {}
    for m in movs:
        if m.tipo == "egreso":
            salidas[m.clase] = salidas.get(m.clase, 0) + m.valor
    orden = list(dict.fromkeys(CLASE_EGRESO.values()))
    return {
        "salidas_clase": sorted(salidas.items(), key=lambda kv: orden.index(kv[0]) if kv[0] in orden else 99),
        "medios": sorted(medios.values(), key=lambda d: (not d["medio"].es_efectivo, d["medio"].orden)),
        "efectivo_esperado": round(esperado),
        "ingresos": sum(d["ingresos"] for d in medios.values()),
        "egresos": sum(d["egresos"] for d in medios.values()),
        "por_origen": por_origen,
        "num_ventas": len(ventas),
        "ventas_total": sum(v.total for v in ventas),
        "ventas_credito": sum(max(v.total - v.pagado, 0) for v in ventas if v.credito),
        "movs": movs,
    }


def mov_caja(tipo, valor, medio, concepto, origen, ref_id, usuario_id, turno=None, exigir=True):
    """Registra dinero que entra o sale de la caja abierta."""
    turno = turno or turno_abierto()
    if turno is None:
        if exigir:
            raise ErrorNegocio("No hay caja abierta. Abre la caja para registrar movimientos de dinero.")
        return None
    valor = round(valor)
    if valor <= 0:
        raise ErrorNegocio("El valor debe ser mayor a 0.")
    if tipo == "egreso" and medio.es_efectivo:
        disp = resumen_turno(turno)["efectivo_esperado"]
        if valor > disp + 0.5:
            raise ErrorNegocio(f"En la caja solo debería haber {pesos(disp)} en efectivo; no alcanza para sacar {pesos(valor)}.")
    m = MovCaja(turno_id=turno.id, tipo=tipo, valor=valor, medio=medio, concepto=concepto[:200],
                origen=origen, ref_id=ref_id, usuario_id=usuario_id)
    db.session.add(m)
    db.session.flush()
    if tipo == "ingreso" and not medio.es_efectivo and origen in ("venta", "abono", "mano_obra", "manual") and config().bancos_directo is not False:
        directo_a_caja_mayor(m, turno, usuario_id)
    return m


def directo_a_caja_mayor(m, turno, usuario_id):
    """Lo que entra por bancos (BOLD, Nequi, transferencia…) no se queda en el cajón: pasa de una vez a la caja mayor."""
    from models import MovCajaMayor
    mc = mov_caja("egreso", m.valor, m.medio, f"Directo a caja mayor · {m.concepto}"[:200], "caja_mayor", None, usuario_id, turno=turno)
    mm = MovCajaMayor(tipo="entrada", valor=m.valor, medio=m.medio, origen="traslado", categoria="directo", ref_id=m.id,
                      mov_caja_id=mc.id, turno_id=turno.id, usuario_id=usuario_id,
                      concepto=f"{m.concepto} (recibido por {m.medio.nombre})"[:200])
    db.session.add(mm)
    db.session.flush()
    mc.ref_id = mm.id
    return mm


def anular_mov_caja(mov_id, usuario_id, concepto):
    """Revierte un movimiento: si su turno sigue abierto lo marca anulado; si ya cerró,
    registra el movimiento contrario en la caja abierta."""
    if not mov_id:
        return
    m = db.session.get(MovCaja, mov_id)
    if m is None or m.anulado:
        return
    if m.tipo == "ingreso":   # si ya había pasado directo a la caja mayor, primero se devuelve de allá
        from models import MovCajaMayor, Usuario
        mm = MovCajaMayor.query.filter_by(origen="traslado", categoria="directo", ref_id=m.id, anulado=False).first()
        if mm is not None:
            anular_caja_mayor(db.session.get(Usuario, usuario_id), mm)
    if m.turno and m.turno.abierto:
        m.anulado = True
        return
    contrario = "egreso" if m.tipo == "ingreso" else "ingreso"
    mov_caja(contrario, m.valor, m.medio, concepto, "reverso", m.ref_id, usuario_id)


def egreso_caja(usuario, clase, valor, medio, concepto, proveedor=None, compra=None, categoria=None,
                beneficiario=""):
    """Salida de dinero discriminada: pago a proveedor, caja menor u otra salida."""
    concepto = (concepto or "").strip()
    if clase == "proveedor":
        if compra is not None:
            if compra.anulada or compra.saldo <= 0.5:
                raise ErrorNegocio("Esa compra ya no tiene saldo pendiente.")
            m = pagar_compra(compra, usuario, valor, medio, True)
            if concepto:
                m.concepto = (m.concepto + " · " + concepto)[:200]
            return m
        if proveedor is None:
            raise ErrorNegocio("Elige el proveedor al que le pagas.")
        if len(concepto) < 3:
            raise ErrorNegocio("Escribe el concepto del pago (ej. anticipo pedido de llantas).")
        m = mov_caja("egreso", valor, medio, f"Pago a {proveedor.nombre}: {concepto}", "proveedor", None, usuario.id)
        m.proveedor_id = proveedor.id
        return m
    if clase == "caja_menor":
        if categoria not in CATEGORIAS_CAJA_MENOR:
            raise ErrorNegocio("Elige en qué se gastó la caja menor.")
        if len(concepto) < 3:
            raise ErrorNegocio("Escribe el detalle del gasto de caja menor.")
        g = Gasto(categoria=f"Caja menor · {categoria}"[:60], descripcion=concepto[:200], valor=round(valor),
                  medio=medio, usuario_id=usuario.id)
        db.session.add(g)
        db.session.flush()
        m = mov_caja("egreso", valor, medio, f"Caja menor · {categoria}: {concepto}", "caja_menor", g.id, usuario.id)
        m.categoria = categoria
        m.beneficiario = (beneficiario or "").strip()[:120] or None
        m.vale = siguiente("sig_vale")
        g.mov_caja_id = m.id
        return m
    if clase == "otro":
        if len(concepto) < 3:
            raise ErrorNegocio("Escribe el concepto (ej. consignación al banco, retiro del dueño).")
        return mov_caja("egreso", valor, medio, concepto, "manual", None, usuario.id)
    raise ErrorNegocio("Elige el tipo de salida: pago a proveedor, caja menor u otra.")


def reversar_mov_caja(m, usuario, motivo):
    """Revierte una entrada/salida manual, un pago a proveedor sin compra o un gasto de caja menor.

    - Si su caja sigue abierta, el movimiento se anula (deja de contar en el cuadre).
    - Si su caja ya cerró, se registra el movimiento contrario en la caja abierta, para no
      alterar un cierre ya cuadrado.
    Si lo hace alguien que no es administrador, queda un aviso sin leer en la bandeja del admin.
    """
    motivo = (motivo or "").strip()
    if m.revertido:
        raise ErrorNegocio("Ese movimiento ya fue revertido.")
    if m.origen == "reverso":
        raise ErrorNegocio("Ese movimiento ya es un reverso; no se puede revertir de nuevo.")
    if m.origen not in ORIGENES_REVERSIBLES:
        raise ErrorNegocio("Aquí se revierten entradas y salidas manuales, pagos a proveedor sin compra y caja menor. "
                           "El dinero de ventas, abonos, compras, devoluciones y gastos se revierte anulando ese documento.")
    if len(motivo) < 5:
        raise ErrorNegocio("Escribe el motivo de la reversión (mínimo 5 letras).")
    if m.tipo == "ingreso":   # si había pasado directo a la caja mayor (BOLD…), primero se devuelve de allá
        from models import MovCajaMayor
        mm = MovCajaMayor.query.filter_by(origen="traslado", categoria="directo", ref_id=m.id, anulado=False).first()
        if mm is not None:
            anular_caja_mayor(usuario, mm)
    abierta = bool(m.turno and m.turno.abierto)
    if abierta:
        m.anulado = True
    else:
        contrario = "egreso" if m.tipo == "ingreso" else "ingreso"
        r = mov_caja(contrario, m.valor, m.medio, f"Reverso: {m.concepto}"[:200], "reverso", m.id, usuario.id)
        m.reverso_id = r.id
    m.revertido_por_id = usuario.id
    m.revertido_fecha = ahora()
    m.revertido_motivo = motivo[:200]
    if m.origen == "caja_menor" and m.ref_id:
        g = db.session.get(Gasto, m.ref_id)
        if g:
            g.anulado = True
    signo = "+" if m.tipo == "ingreso" else "−"
    caja = f"caja #{m.turno.numero}" if m.turno else "caja"
    db.session.add(Mensaje(
        tipo="reverso_caja",
        titulo=f"{usuario.nombre} revirtió {signo}{pesos(m.valor)} en {caja}",
        texto=(f"Movimiento: {m.concepto} · {m.medio.nombre} · {m.fecha.strftime('%d/%m/%Y %I:%M %p')}\n"
               f"Motivo: {motivo}\n"
               + ("Se anuló dentro de la caja abierta." if abierta
                  else "La caja ya estaba cerrada: se registró el movimiento contrario en la caja abierta."))[:600],
        url=f"/caja/turno/{m.turno_id}" if m.turno_id else "/caja",
        autor_id=usuario.id,
        leido=usuario.es_admin,  # lo que hace el propio admin queda como historial, ya leído
        leido_por_id=usuario.id if usuario.es_admin else None,
    ))
    return m


def cerrar_turno(t, usuario, contado, denominaciones, nota=""):
    if not t.abierto:
        raise ErrorNegocio("Esta caja ya estaba cerrada.")
    if contado < 0:
        raise ErrorNegocio("El efectivo contado no puede ser negativo.")
    r = resumen_turno(t)
    t.efectivo_esperado = r["efectivo_esperado"]
    t.efectivo_contado = round(contado)
    t.diferencia = round(contado - r["efectivo_esperado"])
    t.denominaciones = json.dumps(denominaciones or {})
    t.resumen = json.dumps([{"medio": d["medio"].nombre, "tipo": d["medio"].tipo, "ingresos": d["ingresos"],
                             "egresos": d["egresos"], "neto": d["neto"]} for d in r["medios"]])
    t.nota_cierre = (nota or "").strip()[:300] or None
    if abs(t.diferencia) > 0 and not t.nota_cierre:
        raise ErrorNegocio("Hay diferencia en el efectivo: escribe una observación explicando el sobrante o faltante.")
    traslado_automatico(t, usuario)
    t.cierre = ahora()
    t.cerrado_por_id = usuario.id
    t.estado = "cerrado"
    return t


def traslado_automatico(t, usuario):
    """Al cerrar: el efectivo contado que pase de la base y todo lo de los otros medios pasa solo a la caja mayor."""
    from models import MovCajaMayor
    cfg = config()
    if cfg.caja_mayor_auto is False:
        return []
    base = cfg.caja_base_meta or 0
    ef = efectivo()
    valores = {ef.id: max(round((t.efectivo_contado or 0) - base), 0)}
    for d in resumen_turno(t)["medios"]:
        if d["medio"].id != ef.id and round(d["neto"]) > 0:
            valores[d["medio"].id] = round(d["neto"])
    hechos = []
    for mid, valor in valores.items():
        if valor <= 0:
            continue
        medio = db.session.get(MedioPago, mid)
        mc = mov_caja("egreso", valor, medio, "Traslado automático a caja mayor (cierre)", "caja_mayor", None, usuario.id, turno=t)
        mm = MovCajaMayor(tipo="entrada", valor=valor, medio=medio, origen="traslado", mov_caja_id=mc.id, turno_id=t.id,
                          concepto=f"Traslado automático al cerrar la caja #{t.numero}", usuario_id=usuario.id)
        db.session.add(mm)
        db.session.flush()
        mc.ref_id = mm.id
        hechos.append(mm)
    if hechos:
        r = resumen_turno(t)   # el cuadre guardado ya muestra lo que salió a la caja mayor
        t.resumen = json.dumps([{"medio": d["medio"].nombre, "tipo": d["medio"].tipo, "ingresos": d["ingresos"],
                                 "egresos": d["egresos"], "neto": d["neto"]} for d in r["medios"]])
    return hechos


# ----------------------------------------------- reapertura de caja para ajustes (solo administrador)
def _log_turno(t, usuario, texto):
    linea = f"{ahora().strftime('%d/%m/%Y %I:%M %p')} · {usuario.nombre}: {texto}"
    t.ajustes_log = ((t.ajustes_log + "\n") if t.ajustes_log else "") + linea[:300]


def reabrir_turno_ajuste(t, usuario, motivo):
    """Reabre una caja cerrada SOLO para ajustes de medios distintos al efectivo (transferencias, Nequi,
    tarjeta…). El efectivo contado, la base y el cuadre de efectivo no se pueden modificar."""
    if t.estado != "cerrado":
        raise ErrorNegocio("Solo se puede reabrir una caja cerrada.")
    motivo = (motivo or "").strip()
    if len(motivo) < 5:
        raise ErrorNegocio("Escribe el motivo de la reapertura (ej. transferencia registrada como Nequi y era Bancolombia).")
    t.estado = "ajuste"
    t.reabierto_por_id = usuario.id
    t.reabierto_en = ahora()
    t.motivo_reapertura = motivo[:300]
    _log_turno(t, usuario, f"reabrió la caja para ajustes · {motivo}")


def reabrir_turno_error(t, usuario, motivo):
    """Caja cerrada por error: el administrador la vuelve a abrir tal cual estaba (sigue recibiendo ventas y
    movimientos) y se borra el cierre (conteo, diferencia). Solo la última caja y si no hay otra abierta."""
    if t.estado != "cerrado":
        raise ErrorNegocio("Solo se puede reabrir una caja cerrada.")
    if turno_abierto() is not None:
        raise ErrorNegocio("Ya hay una caja abierta. Ciérrala primero si quieres reabrir esta.")
    ultima = Turno.query.order_by(Turno.id.desc()).first()
    if ultima is None or ultima.id != t.id:
        raise ErrorNegocio("Solo se puede reabrir la última caja. Después de esta ya se abrió otra; "
                           "si necesitas corregir algo, usa «Reabrir para ajustes».")
    motivo = (motivo or "").strip()
    if len(motivo) < 5:
        raise ErrorNegocio("Escribe por qué se reabre (ej. se cerró por error a mitad del día).")
    _log_turno(t, usuario, f"reabrió la caja (cierre por error) · cierre anulado: contado {pesos(t.efectivo_contado or 0)}, "
                           f"diferencia {pesos(t.diferencia or 0)}, cerrada por {t.cerrado_por.nombre if t.cerrado_por else '—'} "
                           f"el {t.cierre.strftime('%d/%m/%Y %I:%M %p') if t.cierre else '—'} · {motivo}")
    # el conteo del cierre anulado queda guardado para no tener que volver a contar billete por billete
    try:
        cant = {str(int(k)): int(v) for k, v in json.loads(t.denominaciones or "{}").items() if int(v or 0) > 0}
    except (ValueError, TypeError):
        cant = {}
    if cant:
        t.conteo_guardado = json.dumps({"cantidades": cant, "sin_control": {}, "nota": t.nota_cierre or "",
                                        "por": f"{t.cerrado_por.nombre if t.cerrado_por else ''} (conteo del cierre anulado)".strip(),
                                        "hora": (t.cierre or ahora()).strftime("%d/%m/%Y %I:%M %p").lower()})
    t.estado = "abierto"
    t.cierre = None
    t.cerrado_por_id = None
    t.efectivo_esperado = t.efectivo_contado = t.diferencia = None
    t.denominaciones = t.resumen = None
    t.nota_cierre = None
    db.session.flush()
    # el traslado automático del cierre se devuelve a la caja diaria
    from models import MovCajaMayor
    for mm in MovCajaMayor.query.filter(MovCajaMayor.turno_id == t.id, MovCajaMayor.anulado.is_(False),
                                        MovCajaMayor.concepto.like("Traslado automático%")).all():
        anular_caja_mayor(usuario, mm)


def _exigir_ajuste(t):
    if not t.en_ajuste:
        raise ErrorNegocio("Esta caja no está reabierta para ajustes.")


def ajuste_turno(t, usuario, tipo, valor, medio, motivo):
    """Entrada o salida de ajuste en una caja reabierta. En efectivo cambia lo que «debía haber» y la
    diferencia; lo contado al cierre no se toca."""
    _exigir_ajuste(t)
    if tipo not in ("ingreso", "egreso"):
        raise ErrorNegocio("Elige si el ajuste mete o saca dinero.")
    if medio is None:
        raise ErrorNegocio("Elige el medio.")
    motivo = (motivo or "").strip()
    if len(motivo) < 5:
        raise ErrorNegocio("Escribe el motivo del ajuste.")
    m = mov_caja(tipo, valor, medio, f"Ajuste (caja reabierta): {motivo}"[:200], "ajuste", None, usuario.id, turno=t)
    cambio = ""
    if medio.es_efectivo:
        t.efectivo_esperado = round((t.efectivo_esperado or 0) + (m.valor if tipo == "ingreso" else -m.valor))
        t.diferencia = round((t.efectivo_contado or 0) - t.efectivo_esperado)
        cambio = f" · la diferencia queda en {pesos(t.diferencia)}"
    _log_turno(t, usuario, f"{'entrada' if tipo == 'ingreso' else 'salida'} de ajuste {pesos(round(valor))} en {medio.nombre} · {motivo}{cambio}")
    return m


def corregir_contado(t, usuario, contado, motivo):
    """El efectivo de una caja reabierta se contó mal: se corrige lo contado, la diferencia y lo que debió pasar
    a la caja mayor (todo lo contado por encima de la base)."""
    from models import MovCajaMayor
    _exigir_ajuste(t)
    contado = round(contado)
    motivo = (motivo or "").strip()
    if contado < 0:
        raise ErrorNegocio("El efectivo contado no puede ser negativo.")
    if len(motivo) < 5:
        raise ErrorNegocio("Escribe por qué se corrige el contado.")
    antes = round(t.efectivo_contado or 0)
    if contado == antes:
        raise ErrorNegocio(f"El contado ya es {pesos(antes)}.")
    cfg = config()
    if cfg.caja_mayor_auto is not False:
        ef = efectivo()
        traslados = MovCaja.query.filter_by(turno_id=t.id, anulado=False, tipo="egreso", medio_id=ef.id,
                                            concepto="Traslado automático a caja mayor (cierre)").all()
        cambio = max(contado - round(cfg.caja_base_meta or 0), 0) - round(sum(m.valor for m in traslados))
        mc = traslados[0] if traslados else None
        mm = db.session.get(MovCajaMayor, mc.ref_id) if mc and mc.ref_id else None
        if mm is not None and mm.anulado:
            mm = None
        if cambio < 0:    # se había pasado de más a la caja mayor: se le quita
            if mm is None or mc.valor < -cambio - 0.5:
                raise ErrorNegocio("No se encontró el traslado a la caja mayor de esta caja para corregirlo.")
            saldo = saldos_caja_mayor().get(ef.id, {}).get("saldo", 0)
            if -cambio > saldo + 0.5:
                raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en efectivo; no se pueden quitar {pesos(-cambio)}.")
            mc.valor += cambio
            mm.valor += cambio
            if round(mc.valor) <= 0:
                mc.anulado = True
                mm.anulado = True
        elif cambio > 0:
            if mm is not None:
                if cambio > resumen_turno(t)["efectivo_esperado"] + 0.5:
                    raise ErrorNegocio("Lo contado supera lo que debía haber en la caja. Registra primero la entrada que falta.")
                mc.valor += cambio
                mm.valor += cambio
            else:
                mc = mov_caja("egreso", cambio, ef, "Traslado automático a caja mayor (cierre)", "caja_mayor", None,
                              usuario.id, turno=t)
                mm = MovCajaMayor(tipo="entrada", valor=cambio, medio=ef, origen="traslado", mov_caja_id=mc.id,
                                  turno_id=t.id, fecha=t.cierre or ahora(),
                                  concepto=f"Traslado automático al cerrar la caja #{t.numero}", usuario_id=usuario.id)
                db.session.add(mm)
                db.session.flush()
                mc.ref_id = mm.id
    t.efectivo_contado = contado
    t.diferencia = round(contado - (t.efectivo_esperado or 0))
    t.denominaciones = None   # el conteo por billetes ya no corresponde
    _log_turno(t, usuario, f"corrigió el contado: {pesos(antes)} → {pesos(contado)} · diferencia {pesos(t.diferencia)} · {motivo}")
    db.session.flush()


def cambiar_medio_mov(m, usuario, medio, forzar=False):
    """Cambia el medio de un movimiento de una caja reabierta (ej. Nequi → Bancolombia). No se permite
    pasar de efectivo a otro medio ni al revés, porque cambiaría el efectivo ya contado."""
    t = m.turno
    _exigir_ajuste(t)
    if m.anulado:
        raise ErrorNegocio("Ese movimiento está anulado.")
    if medio is None:
        raise ErrorNegocio("Elige el nuevo medio.")
    if not forzar and (m.medio.es_efectivo or medio.es_efectivo):
        raise ErrorNegocio("No se puede cambiar de o hacia efectivo en una caja reabierta: el efectivo ya fue contado.")
    if m.medio_id == medio.id:
        raise ErrorNegocio(f"Ese movimiento ya está en {medio.nombre}.")
    antes = m.medio.nombre
    m.medio = medio
    # si ya había pasado directo a la caja mayor (BOLD, contraentrega…), allá también cambia el medio
    from models import MovCajaMayor
    for mm in MovCajaMayor.query.filter_by(origen="traslado", categoria="directo", ref_id=m.id, anulado=False).all():
        mm.medio = medio
        mm.concepto = (mm.concepto or "").replace(f"(recibido por {antes})", f"(recibido por {medio.nombre})")[:200]
        mc = db.session.get(MovCaja, mm.mov_caja_id) if mm.mov_caja_id else None
        if mc is not None and not mc.anulado:   # la salida «Directo a caja mayor» de la caja diaria va en el mismo medio
            mc.medio = medio
    for pg in PagoVenta.query.filter_by(mov_caja_id=m.id).all():
        pg.medio = medio
    for pg in PagoCompra.query.filter_by(mov_caja_id=m.id).all():
        pg.medio = medio
    _log_turno(t, usuario, f"cambió el medio de «{m.concepto[:60]}» ({pesos(m.valor)}): {antes} → {medio.nombre}")
    return antes


def cambiar_medio_pago_venta(pg, usuario, medio):
    """Corrige el medio de un pago de venta (ej. se marcó Efectivo y fue BOLD). Con la caja del pago abierta se puede
    cambiar entre cualquier medio (el efectivo aún no se ha contado) y se mueve también lo que pasó directo a la caja
    mayor. Con la caja reabierta para ajustes aplica la regla de siempre: solo entre medios distintos al efectivo."""
    from models import MovCajaMayor
    if pg.anulado or pg.venta.anulada:
        raise ErrorNegocio("Ese pago (o la venta) está anulado.")
    if medio is None:
        raise ErrorNegocio("Elige el nuevo medio de pago.")
    if pg.medio_id == medio.id:
        raise ErrorNegocio(f"Ese pago ya está en {medio.nombre}.")
    m = db.session.get(MovCaja, pg.mov_caja_id) if pg.mov_caja_id else None
    if m is None or m.anulado:
        raise ErrorNegocio("Este pago no tiene un movimiento de caja que se pueda corregir.")
    t = m.turno
    if t.en_ajuste:
        return cambiar_medio_mov(m, usuario, medio)
    if not t.abierto:
        # caja ya cerrada: se reabre sola para el ajuste, se cambia el medio y se vuelve a cerrar con el resumen al día
        t.estado = "ajuste"
        _log_turno(t, usuario, f"reabrió la caja para cambiar el medio de un pago de {pg.venta.folio}")
        antes_nombre = cambiar_medio_mov(m, usuario, medio, forzar=True)
        db.session.flush()
        recerrar_turno(t, usuario)
        return antes_nombre
    antes = m.medio
    if antes.es_efectivo:
        if (pg.recibido or 0) > (pg.valor or 0) + 0.5:
            raise ErrorNegocio("Ese pago en efectivo tuvo devuelta; no se puede pasar a otro medio. Reversa la venta o el abono y regístralo de nuevo.")
        disp = resumen_turno(t)["efectivo_esperado"]
        if m.valor > disp + 0.5:
            raise ErrorNegocio(f"En el cajón solo debería haber {pesos(disp)} en efectivo; no se pueden quitar {pesos(m.valor)}.")
    # lo que había pasado directo a la caja mayor (bancos) se devuelve primero
    mm = MovCajaMayor.query.filter_by(origen="traslado", categoria="directo", ref_id=m.id, anulado=False).first()
    if mm is not None:
        anular_caja_mayor(usuario, mm)
    m.medio = medio
    pg.medio = medio
    if not medio.es_efectivo:
        pg.recibido = None
    db.session.flush()
    if not medio.es_efectivo and m.origen in ("venta", "abono") and config().bancos_directo is not False:
        directo_a_caja_mayor(m, t, usuario.id)
    _log_turno(t, usuario, f"cambió el medio del pago de {pg.venta.folio} ({pesos(m.valor)}): {antes.nombre} → {medio.nombre}")
    return antes.nombre


def recerrar_turno(t, usuario):
    """Vuelve a cerrar una caja reabierta: recalcula el resumen por medio; el efectivo queda como estaba."""
    _exigir_ajuste(t)
    r = resumen_turno(t)
    ef = efectivo()
    trasl_ef = sum(m.valor for m in MovCaja.query.filter_by(turno_id=t.id, anulado=False, tipo="egreso", medio_id=ef.id,
                                                             concepto="Traslado automático a caja mayor (cierre)").all())
    if round(r["efectivo_esperado"] + trasl_ef) != round(t.efectivo_esperado or 0):
        raise ErrorNegocio("El efectivo de esta caja cambió; revisa los movimientos antes de volver a cerrarla.")
    _resincronizar_traslado(t, usuario)
    r = resumen_turno(t)
    t.resumen = json.dumps([{"medio": d["medio"].nombre, "tipo": d["medio"].tipo, "ingresos": d["ingresos"],
                             "egresos": d["egresos"], "neto": d["neto"]} for d in r["medios"]])
    t.estado = "cerrado"
    _log_turno(t, usuario, "volvió a cerrar la caja")


def _resincronizar_traslado(t, usuario):
    """Al volver a cerrar una caja reabierta: lo que quedó en medios distintos al efectivo (por un cambio de
    medio o un ajuste) se corrige en el traslado automático a la caja mayor, para que la caja mayor quede con
    los mismos medios que la caja diaria (ej. una venta registrada como Nequi que entró por BOLD)."""
    from models import MovCajaMayor
    if config().caja_mayor_auto is False:
        return
    ef = efectivo()
    pendientes = [(d["medio"], round(d["neto"])) for d in resumen_turno(t)["medios"]
                  if d["medio"].id != ef.id and round(d["neto"]) != 0]
    # primero los que devuelven plata de la caja mayor, luego los que la agregan
    for medio, neto in sorted(pendientes, key=lambda x: x[1]):
        mc = MovCaja.query.filter_by(turno_id=t.id, anulado=False, tipo="egreso", medio_id=medio.id,
                                     concepto="Traslado automático a caja mayor (cierre)").first()
        mm = db.session.get(MovCajaMayor, mc.ref_id) if mc and mc.ref_id else None
        if mm is not None and mm.anulado:
            mm = None
        if neto < 0:   # se trasladó de más en este medio: se le quita a la caja mayor
            quitar = -neto
            if mc is None or mm is None or mc.valor < quitar - 0.5:
                raise ErrorNegocio(f"En {medio.nombre} la caja quedó en {pesos(neto)} y no hay un traslado de esta caja para corregir.")
            saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
            if quitar > saldo + 0.5:
                raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; no se pueden quitar {pesos(quitar)}. "
                                   "Revisa si esa plata ya se usó.")
            mc.valor -= quitar
            mm.valor -= quitar
            if round(mc.valor) <= 0:
                mc.anulado = True
                mm.anulado = True
            _log_turno(t, usuario, f"traslado a caja mayor en {medio.nombre} corregido: −{pesos(quitar)}")
        else:          # quedó plata en este medio: se pasa a la caja mayor
            if mc is not None and mm is not None:
                mc.valor += neto
                mm.valor += neto
            else:
                mc = mov_caja("egreso", neto, medio, "Traslado automático a caja mayor (cierre)", "caja_mayor", None,
                              usuario.id, turno=t)
                mm = MovCajaMayor(tipo="entrada", valor=neto, medio=medio, origen="traslado", mov_caja_id=mc.id, turno_id=t.id,
                                  fecha=t.cierre or ahora(),
                                  concepto=f"Traslado automático al cerrar la caja #{t.numero}", usuario_id=usuario.id)
                db.session.add(mm)
                db.session.flush()
                mc.ref_id = mm.id
            _log_turno(t, usuario, f"traslado a caja mayor en {medio.nombre} corregido: +{pesos(neto)}")
    db.session.flush()


# =================================================================== ventas
CLIENTE_VARIOS = "VARIOS"


def es_cliente_varios(nombre):
    """Cliente genérico de mostrador: «VARIOS», vacío, «mostrador»… A ese solo se le vende de contado."""
    t = " ".join((nombre or "").strip().upper().replace(".", "").split())
    return t in ("", "VARIOS", "CLIENTE VARIOS", "CLIENTES VARIOS", "MOSTRADOR", "CLIENTE DE MOSTRADOR", "CLIENTE MOSTRADOR",
                 "CONSUMIDOR FINAL", "CLIENTE GENERAL", "GENERAL", "VARIO")


def registrar_venta(usuario, items, pagos, cliente=None, cliente_nombre="", cliente_doc="", cliente_tel="",
                    lista="detal", descuento=0.0, credito=False, nota="", pedido=None, cotizacion=None, moto="",
                    sin_conexion=False, mano_obra=0):
    """items: [{producto_id, cantidad, precio}] · pagos: [{medio_id, valor, referencia}]
    sin_conexion: venta que se cobró en el POS sin internet y llega después: se registra tal como se cobró
    (aunque el stock quede en negativo o el precio quede bajo el costo; eso se avisa al administrador)."""
    cfg = config()
    errores = []
    turno = turno_abierto()
    if turno is None:
        raise ErrorNegocio("La caja está cerrada. Ábrela para poder vender.")
    limpios = []
    pids_arrastre = set()
    fiados = set()   # (producto, precio) que el cliente se lleva a crédito
    for it in items or []:
        try:
            pid, q, pr = int(it["producto_id"]), float(it["cantidad"]), float(it["precio"])
        except (KeyError, TypeError, ValueError):
            errores.append("Hay una línea del carrito con datos inválidos.")
            continue
        if q <= 0:
            errores.append("Todas las cantidades deben ser mayores a 0.")
        if pr < 0:
            errores.append("Ningún precio puede ser negativo.")
        limpios.append((pid, q, round(pr)))
        if it.get("credito"):
            fiados.add((pid, round(pr)))
        if it.get("arrastre"):
            pids_arrastre.add(pid)
    if not limpios:
        errores.append("El carrito está vacío.")
    if errores:
        raise ErrorNegocio(sorted(set(errores)))
    prods = bloquear([pid for pid, _, _ in limpios])
    # junta líneas repetidas del mismo producto y precio
    agrupado = {}
    for pid, q, pr in limpios:
        if pid not in prods or not prods[pid].activo:
            raise ErrorNegocio("Uno de los productos ya no existe o está inactivo.")
        if pr <= 0:
            raise ErrorNegocio(f"«{prods[pid].nombre}» no tiene precio: escríbelo en la línea antes de cobrar "
                               "(o ponle precio en Repuestos).")
        agrupado[(pid, pr)] = agrupado.get((pid, pr), 0) + q
    bruto = sum(q * pr for (pid, pr), q in agrupado.items())
    descuento = round(max(descuento or 0, 0))
    if descuento > bruto:
        raise ErrorNegocio("El descuento no puede ser mayor que el total.")
    total = round(bruto - descuento)
    if not usuario.puede("admin") and not sin_conexion:
        for (pid, pr), q in agrupado.items():
            p = prods[pid]
            factor = (1 - descuento / bruto) if bruto else 1
            if p.costo_ref and pr * factor + 0.5 < p.costo_ref:
                errores.append(f"«{p.nombre}» quedaría por debajo del costo. Solo un administrador puede vender así.")
        if errores:
            raise ErrorNegocio(errores)

    # pagos
    medios = {m.id: m for m in MedioPago.query.all()}
    pagos_ok = []
    usados_wompi = []
    for pg in pagos or []:
        try:
            val = round(float(pg.get("valor") or 0))
        except (TypeError, ValueError, AttributeError):
            val = 0
        if val <= 0:
            continue   # líneas de pago vacías o en 0 (ej. un medio que se tocó y no se usó) no cuentan
        try:
            mid = int(pg["medio_id"])
        except (KeyError, TypeError, ValueError):
            raise ErrorNegocio("Hay un pago sin medio elegido: quítalo con la ✕ o elige el medio.")
        if mid not in medios:
            raise ErrorNegocio("Medio de pago desconocido.")
        ref = (pg.get("referencia") or "").strip()[:80] or None
        if medios[mid].wompi:
            cobro = _cobro_wompi_para_venta(pg.get("wompi_cobro"), val, pedido, usados_wompi)
            usados_wompi.append(cobro)
            ref = f"Wompi {cobro.tx_id or cobro.referencia}"[:80]
        pagos_ok.append((medios[mid], val, ref))
    recibido = sum(v for _, v, _ in pagos_ok)
    no_efectivo = sum(v for m, v, _ in pagos_ok if not m.es_efectivo)
    efectivo_rec = recibido - no_efectivo
    try:
        mo = max(round(float(mano_obra or 0)), 0)   # mano de obra del mecánico: se cobra junto, pero no es venta
    except (TypeError, ValueError):
        mo = 0
    cobrar = total + mo
    if no_efectivo > cobrar + 0.5:
        raise ErrorNegocio("Lo pagado por transferencia o tarjeta supera el total; el cambio solo se da en efectivo.")
    cambio = max(recibido - cobrar, 0)
    if cambio > efectivo_rec + 0.5:
        raise ErrorNegocio("El cambio no puede ser mayor que el efectivo recibido.")
    if mo and min(recibido, cobrar) + 0.5 < mo:
        raise ErrorNegocio(f"La mano de obra del mecánico ({pesos(mo)}) se cobra de contado: recibe al menos ese valor.")
    pagado = min(recibido, cobrar) - mo
    if pagado + 0.5 < total:
        if not credito:
            raise ErrorNegocio(f"Falta por pagar {pesos(total - pagado)}. Completa el pago o marca la venta a crédito.")
        if cliente is None or es_cliente_varios(cliente.nombre):
            raise ErrorNegocio("A «VARIOS» solo se le vende de contado (efectivo o BOLD). Para vender a crédito elige o crea el cliente registrado.")
        if cliente.cupo:
            deuda = saldo_cliente(cliente)
            if deuda + (total - pagado) > cliente.cupo + 0.5:
                raise ErrorNegocio(f"{cliente.nombre} superaría su cupo de {pesos(cliente.cupo)} (debe {pesos(deuda)}).")
    else:
        credito = False

    v = Venta(numero=siguiente("sig_venta"), token=secrets.token_urlsafe(16), cliente=cliente,
              cliente_nombre=((cliente.nombre if cliente else cliente_nombre) or "").strip()[:140] or CLIENTE_VARIOS,
              cliente_doc=(((cliente.documento if cliente else "") or cliente_doc) or "").strip()[:30] or None,
              cliente_tel=(((cliente.telefono if cliente else "") or cliente_tel) or "").strip()[:40] or None,
              lista=lista if lista in ("detal", "mayor", "taller") else "detal", bruto=bruto, descuento=descuento,
              total=total, credito=credito, estado="credito" if credito else "pagada",
              origen=("preventa" if pedido.es_preventa else "tienda") if pedido else "pos",
              pedido_id=pedido.id if pedido else None,
              nota=(nota or "").strip()[:300] or None, turno_id=turno.id, usuario_id=usuario.id,
              vendedor_id=(pedido.vendedor_id if pedido and pedido.vendedor_id else usuario.id))
    v.arrastre = any(pid in pids_arrastre and prods[pid].virtual for (pid, _), _ in agrupado.items())
    arrastre_virtual = {pid for (pid, _), _ in agrupado.items() if pid in pids_arrastre and prods[pid].virtual}
    if credito and cliente:
        v.vence = ahora().date() + timedelta(days=cliente.plazo_dias or 30)
    db.session.add(v)
    db.session.flush()
    doc = v.folio
    costo_total = iva_total = 0.0
    lineas = list(agrupado.items())
    acumulado_desc = 0
    for i, ((pid, pr), q) in enumerate(lineas):
        p = prods[pid]
        linea_total = q * pr
        if i == len(lineas) - 1:
            desc_linea = descuento - acumulado_desc
        else:
            desc_linea = round(descuento * linea_total / bruto) if bruto else 0
            acumulado_desc += desc_linea
        neto = linea_total - desc_linea
        iva_pct = p.iva_pct if cfg.cobra_iva else 0
        iva_total += neto - neto / (1 + (iva_pct or 0) / 100)
        if getattr(p, "servicio", False):
            # servicio (mano de obra): no toca inventario ni queda por surtir; su costo es el costo virtual (0 si no tiene)
            costo = p.costo_virtual or 0
            pend = 0
        elif p.virtual and pid in pids_arrastre:
            # venta de arrastre: se compra afuera para entregarla de una vez; no pasa por "por surtir"
            # ni por el inventario, y la ganancia sale del costo que se pagó afuera
            costo = p.costo_virtual or 0
            pend = 0
        elif p.virtual:
            # bodega virtual: no hay unidades físicas; queda "por surtir" con el costo virtual
            costo = p.costo_virtual or 0
            pend = q
        else:
            costo = salida(p, q, "venta", doc, "venta", v.id, usuario.id, permitir_negativo=cfg.permitir_sin_stock or sin_conexion)
            pend = 0
        costo_total += costo * q
        db.session.add(VentaItem(venta_id=v.id, producto=p, codigo=p.codigo, nombre=p.nombre, cantidad=q,
                                 precio=pr, total=linea_total, neto=neto, iva_pct=iva_pct or 0,
                                 costo_unitario=costo, por_surtir=pend, costo_estimado=costo if pend else 0,
                                 arrastre=pid in arrastre_virtual, credito=credito and (pid, pr) in fiados))
    v.costo = round(costo_total, 2)
    v.iva = round(iva_total)
    # registra el dinero: el efectivo entra neto del cambio; primero se cubre la mano de obra del mecánico
    resto_cambio = cambio
    aplicado = 0
    mo_movs, mo_aplicado = [], 0
    for m, val, ref in sorted(pagos_ok, key=lambda x: not x[0].es_efectivo):
        entra = val
        if m.es_efectivo and resto_cambio:
            quita = min(resto_cambio, val)
            entra -= quita
            resto_cambio -= quita
        parte_mo = min(entra, mo - mo_aplicado)
        if parte_mo > 0:
            mm = mov_caja("ingreso", parte_mo, m, f"Mano de obra mecánico · Venta {doc}" + (f" · {v.cliente_nombre}" if v.cliente_nombre else ""),
                          "mano_obra", v.id, usuario.id, turno)
            mo_movs.append(str(mm.id))
            mo_aplicado += parte_mo
            entra -= parte_mo
        entra = min(entra, total - aplicado)
        if entra <= 0:
            continue
        aplicado += entra
        mov = mov_caja("ingreso", entra, m, f"Venta {doc}" + (f" · {v.cliente_nombre}" if v.cliente_nombre else ""),
                       "venta", v.id, usuario.id, turno)
        db.session.add(PagoVenta(venta_id=v.id, tipo="contado", medio=m, valor=entra,
                                 recibido=val if m.es_efectivo else None, referencia=ref, turno_id=turno.id,
                                 mov_caja_id=mov.id, usuario_id=usuario.id))
    v.pagado = aplicado
    v.cambio = cambio
    if mo:
        from models import ManoObra
        v.mano_obra = mo
        db.session.add(ManoObra(venta_id=v.id, valor=mo, movs=",".join(mo_movs), turno_id=turno.id, usuario_id=usuario.id))
    for cobro in usados_wompi:
        cobro.venta_id = v.id
    if pedido:
        pedido.estado = "confirmado"
        pedido.venta_id = v.id
    if cotizacion:
        cotizacion.estado = "vendida"
        cotizacion.venta_id = v.id
    import crm
    crm.tras_venta(v, moto, usuario)
    return v



def fijar_mano_obra(v, usuario, valor, medio):
    """Pone, cambia o quita la mano de obra del mecánico de una venta. Se cobra aparte del total de la venta:
    la plata entra a la caja abierta (BOLD pasa directo a la caja mayor) y queda «por pagar al mecánico».
    Lo que había antes se reversa."""
    from models import ManoObra
    if v.anulada:
        raise ErrorNegocio("La venta está anulada.")
    try:
        valor = max(round(float(valor or 0)), 0)
    except (TypeError, ValueError):
        raise ErrorNegocio("Escribe un valor válido.")
    manos = ManoObra.query.filter_by(venta_id=v.id, anulado=False).all()
    if any(m.pagado for m in manos):
        raise ErrorNegocio("La mano de obra de esta venta ya se le pagó al mecánico: anula primero ese pago en «Mano de obra mecánico».")
    turno = turno_abierto()
    if valor and turno is None:
        raise ErrorNegocio("Abre la caja del día para registrar la mano de obra.")
    if valor and medio is None:
        raise ErrorNegocio("Elige cómo pagó el cliente la mano de obra.")
    for m in manos:
        for mid in (m.movs or "").split(","):
            if mid.strip():
                anular_mov_caja(int(mid), usuario.id, f"Cambio de mano de obra · Venta {v.folio}")
        m.anulado = True
    v.mano_obra = 0
    if valor:
        mm = mov_caja("ingreso", valor, medio, f"Mano de obra mecánico · Venta {v.folio}" + (f" · {v.cliente_nombre}" if v.cliente_nombre else ""),
                      "mano_obra", v.id, usuario.id, turno)
        db.session.add(ManoObra(venta_id=v.id, valor=valor, movs=str(mm.id), turno_id=turno.id, usuario_id=usuario.id))
        v.mano_obra = valor
    return valor


def compras_de_venta(v):
    """Compras vigentes que se registraron afuera para una venta de arrastre."""
    base = f"Venta de arrastre {v.folio}"
    return (Compra.query.filter(Compra.anulada.is_(False), or_(Compra.nota == base, Compra.nota.like(base + " · %")))
            .order_by(Compra.id).all())


def editar_venta(v, usuario, cliente=None, cliente_nombre="", cliente_doc="", cliente_tel="", moto="", nota="",
                 items=None, pagos=None, descuento=None, anular_compras=False):
    """Edita una venta ya registrada (administrador y cajero). Cambia cliente, nota, repuestos (cantidades y
    precios: el inventario se ajusta solo con la diferencia y queda «Edición de venta» en el kardex) y los pagos
    (medio y valor: lo que cambia se reversa y se registra de nuevo en la caja abierta). Si lo pagado no alcanza,
    el saldo queda a crédito del cliente. Devuelve la lista de cambios para el aviso al administrador.
    Repuestos de arrastre: se pueden quitar o cambiar por otro. La compra se conserva (el repuesto queda en el
    inventario), salvo que pidan anularla con «anular_compras» porque en realidad no se compró."""
    from models import ManoObra
    if v.anulada:
        raise ErrorNegocio("La venta está anulada: no se puede editar.")
    cfg = config()
    cambios = []
    doc = v.folio
    # ---- encabezado
    nombre_n = ((cliente.nombre if cliente else cliente_nombre) or "").strip()[:140] or CLIENTE_VARIOS
    doc_n = (((cliente.documento if cliente else "") or cliente_doc) or "").strip()[:30] or None
    tel_n = ((cliente_tel or (cliente.telefono if cliente else "")) or "").strip()[:40] or None
    if (cliente.id if cliente else None) != v.cliente_id or nombre_n != v.cliente_nombre:
        cambios.append(f"Cliente: {v.cliente_nombre or 'mostrador'} → {nombre_n or 'mostrador'}")
    v.cliente, v.cliente_nombre, v.cliente_doc, v.cliente_tel = cliente, nombre_n, doc_n, tel_n
    if (moto or "").strip()[:80] != (v.moto or ""):
        v.moto = (moto or "").strip()[:80] or None
    if (nota or "").strip()[:300] != (v.nota or ""):
        cambios.append("Nota cambiada")
        v.nota = (nota or "").strip()[:300] or None
    # ---- repuestos
    if items is not None:
        bloqueo = None
        if v.devuelto:
            bloqueo = "tiene devoluciones del cliente"
        elif v.fe_cufe:
            bloqueo = "ya tiene factura electrónica"
        elif v.desc_extra:
            bloqueo = "tiene un descuento dado después de la venta"
        elif any(it.por_surtir or (it.producto and it.producto.servicio and it.producto.origen != "sin_control")
                 for it in v.items):
            bloqueo = "tiene repuestos por surtir o servicios"
        nuevos, errores = {}, []
        for it in items:
            try:
                pid, q, pr = int(it["producto_id"]), float(it["cantidad"]), round(float(it["precio"]))
            except (KeyError, TypeError, ValueError):
                errores.append("Hay una línea de repuestos con datos inválidos.")
                continue
            if q <= 0:
                errores.append("Las cantidades deben ser mayores a 0.")
            if pr <= 0:
                errores.append("Todos los repuestos deben tener precio.")
            nuevos[(pid, pr)] = nuevos.get((pid, pr), 0) + q
        if not nuevos:
            errores.append("La venta debe tener al menos un repuesto. Si no sirve, anúlala.")
        if errores:
            raise ErrorNegocio(sorted(set(errores)))
        viejos = {}
        for it in v.items:
            viejos[(it.producto_id, round(it.precio))] = viejos.get((it.producto_id, round(it.precio)), 0) + it.cantidad
        desc_antes = round(v.descuento or 0)
        desc_nuevo = desc_antes if descuento is None else max(round(descuento), 0)
        if desc_nuevo != desc_antes and desc_nuevo > sum(q * pr for (_, pr), q in nuevos.items()):
            raise ErrorNegocio("El descuento no puede ser mayor que el valor de los repuestos.")
        if nuevos != viejos or desc_nuevo != desc_antes:
            if bloqueo:
                raise ErrorNegocio(f"Los repuestos de esta venta no se pueden editar porque {bloqueo}. "
                                   "Puedes cambiar el cliente, la nota y los pagos.")
            q_old, c_old = {}, {}
            for it in v.items:
                q_old[it.producto_id] = q_old.get(it.producto_id, 0) + it.cantidad
                c_old[it.producto_id] = c_old.get(it.producto_id, 0) + it.cantidad * (it.costo_unitario or 0)
            q_new = {}
            for (pid, pr), q in nuevos.items():
                q_new[pid] = q_new.get(pid, 0) + q
            prods = bloquear(list(set(q_old) | set(q_new)))
            arrastre = {it.producto_id for it in v.items if it.arrastre}
            fiados = {it.producto_id for it in v.items if it.credito}
            for pid in arrastre:
                if pid in q_new and abs(q_new[pid] - q_old[pid]) > TOL:
                    raise ErrorNegocio(f"«{prods[pid].nombre}» es de arrastre: la cantidad es la que se compró para esta venta. "
                                       "Puedes cambiarle el precio, o quitarlo y poner otro repuesto.")
            sueltos = arrastre - set(q_new)   # arrastres que salen de la venta
            # solo vuelve lo que de verdad salió en el kardex (ventas viejas de arrastre no pasaban por el inventario)
            salio = {pid: -sum(m.cantidad for m in Movimiento.query.filter_by(producto_id=pid, doc_tipo="venta", doc_id=v.id))
                     for pid in sueltos}
            bruto = sum(q * pr for (pid, pr), q in nuevos.items())
            descuento = min(desc_nuevo, bruto)
            if descuento != desc_antes:
                cambios.append(f"Descuento: {pesos(desc_antes)} → {pesos(descuento)}")
            for (pid, pr), q in nuevos.items():
                p = prods.get(pid)
                if p is None or (pid not in q_old and not p.activo):
                    raise ErrorNegocio("Uno de los repuestos ya no existe o está inactivo.")
                if pid not in q_old and (p.virtual or p.servicio) and p.origen != "sin_control":
                    raise ErrorNegocio(f"«{p.nombre}» es de arrastre, por surtir o un servicio: véndelo en una venta nueva.")
                factor = (1 - descuento / bruto) if bruto else 1
                if not usuario.puede("admin") and p.costo_ref and pr * factor + 0.5 < p.costo_ref:
                    raise ErrorNegocio(f"«{p.nombre}» quedaría por debajo del costo. Solo un administrador puede venderlo así.")
            costo_u = {}
            for pid in set(q_old) | set(q_new):
                p = prods[pid]
                qo, qn = q_old.get(pid, 0), q_new.get(pid, 0)
                cu_old = (c_old.get(pid, 0) / qo) if qo else 0
                d = qn - qo
                if p.servicio:      # «vender sin control» / servicios: no tocan inventario
                    costo_u[pid] = cu_old
                    if abs(d) > TOL:
                        cambios.append(f"{p.nombre}: {cant(qo)} → {cant(qn)}")
                    continue
                if d > TOL:
                    cu = salida(p, d, "edita_venta", doc, "venta", v.id, usuario.id, nota="Edición de venta (sale más)",
                                permitir_negativo=cfg.permitir_sin_stock)
                    costo_u[pid] = (qo * cu_old + d * cu) / qn
                elif d < -TOL and pid in sueltos and salio[pid] <= TOL:
                    costo_u[pid] = cu_old
                elif d < -TOL:
                    entrada(p, -d, cu_old, "edita_venta", doc, "venta", v.id, usuario.id, nota="Edición de venta (vuelve al inventario)")
                    costo_u[pid] = cu_old
                else:
                    costo_u[pid] = cu_old
                if abs(d) > TOL:
                    cambios.append(f"{p.nombre}: {cant(qo)} → {cant(qn)}")
            if sueltos and anular_compras:
                _anular_compras_sueltas(v, usuario, sueltos, prods, cambios)
            for (pid, pr), q in nuevos.items():
                if pid in q_old and (pid, pr) not in viejos:
                    cambios.append(f"{prods[pid].nombre}: precio → {pesos(pr)}")
            for it in list(v.items):
                v.items.remove(it)
                db.session.delete(it)
            db.session.flush()
            costo_total = iva_total = acumulado = 0.0
            lineas = list(nuevos.items())
            for i, ((pid, pr), q) in enumerate(lineas):
                p = prods[pid]
                lt = q * pr
                dl = descuento - acumulado if i == len(lineas) - 1 else (round(descuento * lt / bruto) if bruto else 0)
                acumulado += 0 if i == len(lineas) - 1 else dl
                neto = lt - dl
                iva_pct = p.iva_pct if cfg.cobra_iva else 0
                iva_total += neto - neto / (1 + (iva_pct or 0) / 100)
                costo_total += costo_u[pid] * q
                v.items.append(VentaItem(producto=p, codigo=p.codigo, nombre=p.nombre, cantidad=q, precio=pr, total=lt,
                                         neto=neto, iva_pct=iva_pct or 0, costo_unitario=costo_u[pid],
                                         arrastre=pid in arrastre, credito=pid in fiados))
            v.arrastre = any(it.arrastre for it in v.items)
            if round(v.total) != round(bruto - descuento):
                cambios.append(f"Total: {pesos(v.total)} → {pesos(bruto - descuento)}")
            v.bruto, v.descuento, v.total = bruto, descuento, round(bruto - descuento)
            v.costo, v.iva = round(costo_total, 2), round(iva_total)
    # ---- pagos
    if pagos is not None:
        medios = {m.id: m for m in MedioPago.query.all()}
        actuales = {pg.id: pg for pg in v.pagos if not pg.anulado}
        quedan, nuevos_p = set(), []
        for x in pagos:
            try:
                val = round(float(x.get("valor") or 0))
                mid = int(x.get("medio_id") or 0)
            except (TypeError, ValueError):
                raise ErrorNegocio("Hay un pago con datos inválidos.")
            pid = int(x["id"]) if str(x.get("id") or "").isdigit() else None
            pg = actuales.get(pid)
            if val <= 0:
                continue
            if mid not in medios:
                raise ErrorNegocio("Hay un pago sin medio elegido.")
            if pg is not None and pg.medio_id == mid and round(pg.valor) == val:
                quedan.add(pg.id)
                continue
            if medios[mid].wompi:
                raise ErrorNegocio("Los pagos con Wompi no se pueden registrar a mano.")
            nuevos_p.append((medios[mid], val, (x.get("referencia") or "").strip()[:80] or None, pg))
        quitar = [pg for i, pg in actuales.items() if i not in quedan]
        if quitar or nuevos_p:
            t = turno_abierto()
            if t is None:
                raise ErrorNegocio("Para cambiar los pagos abre la caja del día.")
            for pg in quitar:
                if pg.medio and pg.medio.wompi:
                    raise ErrorNegocio("Un pago con Wompi no se puede quitar desde aquí.")
            for pg in quitar:
                anular_mov_caja(pg.mov_caja_id, usuario.id, f"Edición de venta {doc}: pago de {pesos(pg.valor)} ({pg.medio.nombre}) reversado")
                pg.anulado = True
                cambios.append(f"Pago quitado: {pg.medio.nombre} {pesos(pg.valor)}")
            for m, val, ref, antes in nuevos_p:
                tipo_p = antes.tipo if antes else "contado"
                mov = mov_caja("ingreso", val, m, f"{'Abono' if tipo_p == 'abono' else 'Venta'} {doc} (edición)"
                               + (f" · {v.cliente_nombre}" if v.cliente_nombre else ""), "abono" if tipo_p == "abono" else "venta",
                               v.id, usuario.id, t)
                v.pagos.append(PagoVenta(tipo=tipo_p, medio=m, valor=val, referencia=ref, turno_id=t.id,
                                         mov_caja_id=mov.id, usuario_id=usuario.id))
                cambios.append(f"Pago: {m.nombre} {pesos(val)}")
            db.session.flush()
        v.pagado = round(sum(pg.valor for pg in v.pagos if not pg.anulado))
    if (v.pagado or 0) > (v.total or 0) + 0.5:
        raise ErrorNegocio(f"Lo pagado ({pesos(v.pagado)}) supera el total de la venta ({pesos(v.total)}). "
                           "Baja o quita un pago.")
    if (v.total or 0) - (v.pagado or 0) > 0.5:
        if v.cliente is None or es_cliente_varios(v.cliente.nombre):
            raise ErrorNegocio(f"Quedan {pesos(v.total - v.pagado)} sin pagar: a «VARIOS» solo se le vende de contado. "
                               "Completa los pagos o elige el cliente registrado para dejarlo a crédito.")
        if not v.credito:
            v.credito = True
            v.vence = v.vence or (v.fecha.date() if v.fecha else ahora().date()) + timedelta(days=v.cliente.plazo_dias or 30)
            cambios.append(f"Quedó a crédito: {pesos(v.total - v.pagado)}")
        v.estado = "credito"
    else:
        v.estado = "pagada"
    return cambios


def _anular_compras_sueltas(v, usuario, sueltos, prods, cambios):
    """Anula las compras de los arrastres que salieron de la venta: la plata vuelve y el repuesto queda como estaba,
    en la bodega virtual. Una compra que también trae repuestos que siguen vendidos no se toca."""
    for c in compras_de_venta(v):
        pids = {it.producto_id for it in c.items}
        if not pids & sueltos:
            continue
        folio = f"C-{c.numero:05d}"
        if not pids <= sueltos:
            raise ErrorNegocio(f"La compra {folio} también trae repuestos que siguen en esta venta: no se puede anular completa. "
                               "Consérvala y corrígela desde Compras.")
        anular_compra(c, usuario)
        for pid in pids:
            p = prods[pid]
            if p.volver_virtual and not p.virtual and abs(p.stock or 0) <= TOL:
                p.virtual, p.stock = True, 0
        v.nota = (v.nota or "").replace(f"Compra {folio}", f"Compra {folio} (anulada)")[:300] or None
        cambios.append(f"Compra {folio} anulada: {pesos(c.total)}")


def _cobro_wompi_para_venta(cobro_id, valor, pedido, usados):
    """Un pago con el medio Wompi solo vale si hay un cobro aprobado por ese valor que no se haya usado."""
    from models import CobroWompi
    try:
        cobro = db.session.get(CobroWompi, int(cobro_id)) if cobro_id else None
    except (TypeError, ValueError):
        cobro = None
    if cobro is None:
        raise ErrorNegocio("El pago con Wompi se cobra con el botón «Mostrar QR para pagar»; "
                           "si lo cobraste en el datáfono o la app de Wompi, usa el medio Tarjeta / datáfono.")
    if not cobro.aprobado:
        raise ErrorNegocio("El cobro de Wompi todavía no está aprobado.")
    if cobro.venta_id or cobro in usados:
        raise ErrorNegocio("Ese cobro de Wompi ya se usó en otra venta.")
    if cobro.tipo == "pedido" and (pedido is None or cobro.pedido_id != pedido.id):
        raise ErrorNegocio("Ese pago en línea es de otro pedido.")
    if abs((cobro.monto or 0) - valor) > 0.5:
        raise ErrorNegocio(f"El pago con Wompi debe ser exactamente {pesos(cobro.monto)}, lo que el cliente pagó.")
    return cobro


def wompi_cobro_aprobado_de_pedido(pedido):
    """Cobro en línea aprobado y sin usar de un pedido (para precargar el pago en la caja)."""
    from models import CobroWompi
    return (CobroWompi.query.filter_by(pedido_id=pedido.id, estado="APPROVED", venta_id=None)
            .order_by(CobroWompi.id.desc()).first())


def wompi_procesar(tx):
    """Aplica el estado de una transacción de Wompi a su cobro. Devuelve el cobro (o None si no es nuestro).
    Es idempotente: el aviso de eventos y el regreso del cliente pueden llegar los dos."""
    from models import CobroWompi, Mensaje
    if not isinstance(tx, dict) or not tx.get("reference"):
        return None
    cobro = CobroWompi.query.filter_by(referencia=str(tx["reference"])).with_for_update().first()
    if cobro is None:
        return None
    estado = str(tx.get("status") or "").upper()
    mensaje = str(tx.get("status_message") or "")[:200] or None
    # el monto y la moneda deben ser los del cobro: si no, alguien alteró el pago
    if tx.get("currency", "COP") != "COP" or int(tx.get("amount_in_cents") or 0) != int(round(cobro.monto)) * 100:
        print(f"wompi: monto distinto en {cobro.referencia}: {tx.get('amount_in_cents')}", flush=True)
        estado = "ERROR"
        mensaje = f"El monto pagado ({int(tx.get('amount_in_cents') or 0) // 100}) no es el del cobro"
    if cobro.aprobado and estado != "VOIDED":   # aprobado ya no cambia (salvo anulación en Wompi)
        return cobro
    cobro.tx_id = str(tx.get("id") or cobro.tx_id or "")[:60] or None
    cobro.metodo = str(tx.get("payment_method_type") or cobro.metodo or "")[:40] or None
    anterior, cobro.estado = cobro.estado, (estado if estado in ("PENDING", "APPROVED", "DECLINED", "VOIDED", "ERROR")
                                            else cobro.estado)
    cobro.actualizado = ahora()
    cobro.mensaje = mensaje if cobro.estado != "APPROVED" else None
    if cobro.estado == "APPROVED" and anterior != "APPROVED":
        import wompi as wp
        metodo = wp.METODOS.get(cobro.metodo or "", cobro.metodo or "")
        if cobro.tipo == "pedido" and cobro.pedido:
            ped = cobro.pedido
            ped.pagado_wompi = cobro.monto
            ped.wompi_tx = cobro.tx_id
            db.session.add(Mensaje(tipo="cambio", para="todos",
                                   titulo=f"Pedidos · {ped.folio} pagado en línea por {pesos(cobro.monto)}"[:160],
                                   texto=(f"{ped.nombre} pagó con Wompi ({metodo}). Transacción {cobro.tx_id}.\n"
                                          "Alista el pedido y confírmalo en la caja para descontar el inventario.")[:600],
                                   url=f"/pedidos/{ped.id}"))
    if cobro.estado == "VOIDED" and cobro.tipo == "pedido" and cobro.pedido and cobro.pedido.wompi_tx == cobro.tx_id:
        cobro.pedido.pagado_wompi = 0
    return cobro


def crear_item_arrastre(usuario, d):
    """Venta de arrastre: el cajero registra un repuesto que no se tiene y que un cliente pide.
    Queda guardado en la bodega virtual (stock 0, costo virtual = lo que cuesta comprarlo afuera) para
    venderlo ya; cuando se registre la compra, la venta se surte y la ganancia pasa al costo real."""
    cfg = config()
    nombre = (d.get("nombre") or "").strip()[:200]
    costo = round(float(d.get("costo") or 0))
    precio = round(float(d.get("precio") or 0))
    ref = (d.get("referencia") or "").strip()[:60]
    errores = []
    if len(nombre) < 3:
        errores.append("Escribe el nombre del repuesto (ej. Kit arrastre Boxer CT 100).")
    if costo <= 0:
        errores.append("Escribe cuánto cuesta comprarlo afuera (costo).")
    if precio <= 0:
        errores.append("Escribe el precio de venta.")
    elif costo > 0 and precio < costo and not usuario.puede("admin"):
        errores.append("El precio quedaría por debajo del costo. Solo un administrador puede vender así.")
    if ref:
        # solo se bloquea si es el mismo repuesto (mismo código) o el mismo nombre con esa referencia;
        # una referencia repetida en otro repuesto distinto (ej. una marca escrita como referencia) no impide vender
        ya = Producto.query.filter(or_(Producto.codigo.ilike(ref), Producto.referencia.ilike(ref)),
                                   Producto.nombre.ilike(nombre)).first()
        if ya:
            errores.append(f"Ya existe ese repuesto con la referencia «{ref}»: {ya.codigo_interno or ya.codigo} · {ya.nombre}. "
                           "Búscalo en el punto de venta, o deja la referencia en blanco si es otro repuesto.")
    if errores:
        raise ErrorNegocio(errores)
    cat_id = int(d.get("categoria_id") or 0) or None
    if cat_id and not db.session.get(Categoria, cat_id):
        cat_id = None
    codigo_libre = ref and not Producto.query.filter(Producto.codigo.ilike(ref)).first()
    p = Producto(nombre=nombre, codigo=ref if codigo_libre else "ARR-TMP-" + secrets.token_hex(4), referencia=ref or None,
                 marca=(d.get("marca") or "").strip()[:80] or None,
                 compatibilidad=(d.get("compatibilidad") or "").strip()[:400] or None,
                 categoria_id=cat_id, stock=0, costo_promedio=0, ultimo_costo=0,
                 virtual=True, costo_virtual=costo, precio_detal=precio,
                 en_tienda=bool(d.get("en_tienda")), origen="arrastre", volver_virtual=True,
                 donde_comprar=(d.get("donde_comprar") or "").strip()[:120] or None)
    # precios mayor y taller con los márgenes de Configuración (nunca por encima del detal)
    for campo, pct_ in (("precio_mayor", cfg.margen_mayor), ("precio_taller", cfg.margen_taller)):
        base = costo * (1 + (pct_ or 0) / 100)
        paso = 100 if base < 20000 else 500
        setattr(p, campo, min(int(-(-round(base) // paso) * paso), precio))
    db.session.add(p)
    db.session.flush()
    asignar_codigo_interno(p)
    if not codigo_libre:
        p.codigo = f"ARR-{p.codigo_interno or p.id}"
        if Producto.query.filter(Producto.codigo == p.codigo, Producto.id != p.id).first():
            p.codigo = f"ARR-{p.id}"
    p.actualizar_busqueda()
    return p


def compras_de_arrastre(venta, usuario, items):
    """Después de cobrar una venta de arrastre registra la compra afuera de cada repuesto (pagada con
    efectivo de la caja o a crédito con el proveedor) y la salida inmediata hacia el cliente, así queda
    trazado en compras, caja, cuentas por pagar y kardex. El repuesto vuelve a la bodega virtual.
    items: [{producto_id, arrastre, compra: {costo, pago: caja|credito, proveedor}}]"""
    lineas = {it.producto_id: it for it in venta.items if it.arrastre}
    if not lineas:
        return []
    datos = {}
    for d in items or []:
        try:
            pid = int(d.get("producto_id"))
        except (TypeError, ValueError):
            continue
        if pid in lineas and d.get("compra"):
            datos[pid] = d["compra"]
    errores, grupos = [], {}
    for pid, it in lineas.items():
        cpr = datos.get(pid) or {}
        try:
            costo = round(float(cpr.get("costo") or 0))
        except (TypeError, ValueError):
            costo = 0
        # pago: "credito" (cuenta por pagar) o el medio con que se paga: id del medio (Efectivo, Nequi,
        # Bancolombia, Llave…) o "caja" (= efectivo, ventas antiguas)
        pago = str(cpr.get("pago") or "")
        if pago == "caja":
            pago = str(efectivo().id)
        mixtos = []
        if pago == "mixto":
            # pago mixto de la compra afuera: varios medios y lo que falte queda a crédito con el proveedor
            for pm in cpr.get("pagos") or []:
                try:
                    m, val = db.session.get(MedioPago, int(pm.get("medio_id"))), round(float(pm.get("valor") or 0))
                except (TypeError, ValueError):
                    m, val = None, 0
                if m and m.activo and val > 0:
                    mixtos.append({"medio": m, "valor": val, "desde_caja": True})
            total_linea = costo * it.cantidad
            suma = sum(x["valor"] for x in mixtos)
            if not mixtos:
                errores.append(f"«{it.nombre}»: escribe los valores del pago mixto.")
            elif suma > total_linea + 1:
                errores.append(f"«{it.nombre}»: los pagos ({pesos(suma)}) superan lo que cuesta la compra ({pesos(total_linea)}).")
            elif suma + 1 < total_linea and not (cpr.get("proveedor") or "").strip():
                errores.append(f"«{it.nombre}»: lo que falta del pago queda a crédito; escribe a qué proveedor.")
            prov = (cpr.get("proveedor") or "").strip()[:140]
            grupos[("mixto", it.producto_id)] = {"prov": prov, "pago": "mixto", "mixtos": mixtos, "lineas": [(it, costo)]}
            if costo <= 0:
                errores.append(f"«{it.nombre}»: escribe cuánto cuesta comprarlo afuera.")
            continue
        if pago != "credito":
            m = db.session.get(MedioPago, int(pago)) if pago.isdigit() else None
            pago = str(m.id) if m and m.activo else None
        prov = (cpr.get("proveedor") or "").strip()[:140]
        if costo <= 0:
            errores.append(f"«{it.nombre}»: escribe cuánto cuesta comprarlo afuera.")
        if not pago:
            errores.append(f"«{it.nombre}»: elige cómo se paga la compra afuera (efectivo, Nequi, transferencia… o a crédito).")
        if pago == "credito" and not prov:
            errores.append(f"«{it.nombre}»: para comprar a crédito escribe a qué proveedor.")
        grupos.setdefault((prov.lower(), pago), {"prov": prov, "pago": pago, "lineas": []})["lineas"].append((it, costo))
    if errores:
        raise ErrorNegocio(errores)
    compras = []
    for g in grupos.values():
        proveedor = None
        if g["prov"]:
            proveedor = Proveedor.query.filter(Proveedor.nombre.ilike(g["prov"])).first()
            if proveedor is None:
                proveedor = Proveedor(nombre=g["prov"], notas="Creado en una venta de arrastre")
                db.session.add(proveedor)
                db.session.flush()
        if g["pago"] == "mixto":
            pago = {"pagos": g["mixtos"], "resto_credito": True}
        elif g["pago"] == "credito":
            pago = {"modo": "credito"}
        else:
            pago = {"modo": "contado", "medio": db.session.get(MedioPago, int(g["pago"])), "desde_caja": True}
        c = registrar_compra(usuario, proveedor,
                             [{"producto_id": it.producto_id, "cantidad": it.cantidad, "costo": costo} for it, costo in g["lineas"]],
                             nota=f"Venta de arrastre {venta.folio}" + (f" · {venta.cliente_nombre}" if venta.cliente_nombre else ""),
                             pago=pago, plazo_dias=30)
        for it, costo in g["lineas"]:
            p = db.session.get(Producto, it.producto_id)
            if g["prov"]:
                p.donde_comprar = g["prov"]
            if not (p.precio_detal or 0) > 0:
                # repuesto que se grabó sin precio: queda con el precio y el costo de esta venta
                p.precio_detal = round(it.precio)
                p.costo_virtual = costo
            it.costo_unitario = salida(p, it.cantidad, "venta", venta.folio, "venta", venta.id, usuario.id,
                                       nota="Venta de arrastre: entregado al cliente")
        compras.append(c)
    venta.costo = round(sum(i.costo_unitario * i.cantidad for i in venta.items), 2)
    venta.nota = ((venta.nota + " · ") if venta.nota else "") + "Compra " + ", ".join(f"C-{c.numero:05d}" for c in compras)
    venta.nota = venta.nota[:300]
    return compras


def saldo_cliente(cliente):
    return sum(v.saldo for v in Venta.query.filter(Venta.cliente_id == cliente.id, Venta.estado == "credito").all())


def registrar_abono(venta, usuario, valor, medio, referencia=""):
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    valor = round(valor)
    if valor <= 0:
        raise ErrorNegocio("El abono debe ser mayor a 0.")
    if valor > venta.saldo + 0.5:
        raise ErrorNegocio(f"El abono supera el saldo ({pesos(venta.saldo)}).")
    turno = turno_abierto()
    mov = mov_caja("ingreso", valor, medio, f"Abono {venta.folio} · {venta.cliente_nombre or ''}", "abono",
                   venta.id, usuario.id, turno)
    db.session.add(PagoVenta(venta_id=venta.id, tipo="abono", medio=medio, valor=valor,
                             referencia=(referencia or "").strip()[:80] or None, turno_id=turno.id,
                             mov_caja_id=mov.id, usuario_id=usuario.id))
    venta.pagado = (venta.pagado or 0) + valor
    if venta.saldo <= 0:
        venta.estado = "pagada"
    return mov


def pasar_a_credito(venta, usuario, cliente, motivo):
    """Corrige una venta que era a crédito pero se registró como pagada (efectivo, Nequi…):
    el dinero sale de la caja y el total queda en la cartera del cliente."""
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    contado = [p for p in venta.pagos if p.tipo == "contado" and not p.anulado]
    if not contado:
        raise ErrorNegocio("Esta venta no tiene pagos de contado para pasar a crédito.")
    motivo = (motivo or "").strip()
    if len(motivo) < 3:
        raise ErrorNegocio("Escribe el motivo del cambio.")
    cliente = cliente or venta.cliente
    if cliente is not None and es_cliente_varios(cliente.nombre):
        raise ErrorNegocio("A «VARIOS» no se le puede dejar a crédito: elige el cliente registrado.")
    if cliente is None:
        raise ErrorNegocio("Para dejarla a crédito elige el cliente.")
    cerradas = [p for p in contado if not (db.session.get(Turno, p.turno_id) or Turno()).abierto]
    if cerradas and not turno_abierto():
        raise ErrorNegocio("La venta se cobró en una caja ya cerrada: abre la caja para registrar la corrección.")
    quitar = sum(p.valor or 0 for p in contado)
    if cliente.cupo:
        deuda = saldo_cliente(cliente) - (venta.saldo if venta.cliente_id == cliente.id and venta.estado == "credito" else 0)
        if deuda + quitar + (venta.saldo or 0) > cliente.cupo + 0.5:
            raise ErrorNegocio(f"{cliente.nombre} superaría su cupo de {pesos(cliente.cupo)} (debe {pesos(deuda)}).")
    for p in contado:
        anular_mov_caja(p.mov_caja_id, usuario.id, f"Venta {venta.folio} pasa a crédito: {motivo}"[:200])
        p.anulado = True
        p.referencia = (f"{p.referencia or ''} · PASÓ A CRÉDITO").strip(" ·")[:80]
    venta.pagado = max((venta.pagado or 0) - quitar, 0)
    if venta.cliente_id != cliente.id:
        venta.cliente = cliente
        venta.cliente_nombre = cliente.nombre[:140]
        venta.cliente_doc = (cliente.documento or venta.cliente_doc or "")[:30] or None
        venta.cliente_tel = (cliente.telefono or venta.cliente_tel or "")[:40] or None
    venta.credito = True
    venta.estado = "credito" if venta.saldo > 0.5 else "pagada"
    venta.vence = ahora().date() + timedelta(days=cliente.plazo_dias or 30)
    venta.nota = (f"{venta.nota or ''} · Pasó a crédito: {motivo}").strip(" ·")[:300]
    return quitar


def reversar_abono(pago, usuario, motivo):
    """Deshace un abono mal registrado: el dinero sale de la caja y el saldo vuelve a la cartera del cliente."""
    venta = pago.venta
    if pago.tipo != "abono":
        raise ErrorNegocio("Solo se pueden reversar abonos. Para el pago de contado usa anular venta.")
    if pago.anulado:
        raise ErrorNegocio("Ese abono ya estaba reversado.")
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    motivo = (motivo or "").strip()
    if len(motivo) < 3:
        raise ErrorNegocio("Escribe el motivo del reverso.")
    from models import MovCajaMayor
    directo = MovCajaMayor.query.filter_by(origen="abono", ref_id=pago.id, anulado=False).first() if not pago.mov_caja_id else None
    if directo is not None:   # abono que entró directo a la caja mayor (sin caja abierta): se anula allá
        saldo = saldos_caja_mayor().get(directo.medio_id, {}).get("saldo", 0)
        if directo.valor > saldo + 0.5:
            raise ErrorNegocio(f"No se puede reversar: en la caja mayor ya solo hay {pesos(saldo)} en {directo.medio.nombre}.")
        directo.anulado = True
    else:
        turno_pago = db.session.get(Turno, pago.turno_id) if pago.turno_id else None
        if not (turno_pago and turno_pago.abierto) and not turno_abierto():
            raise ErrorNegocio("El abono se recibió en una caja ya cerrada: abre la caja para registrar el reverso.")
        anular_mov_caja(pago.mov_caja_id, usuario.id, f"Reverso abono {venta.folio}: {motivo}"[:200])
    pago.anulado = True
    pago.referencia = (f"{pago.referencia or ''} · REVERSADO: {motivo}").strip(" ·")[:80]
    venta.pagado = max((venta.pagado or 0) - (pago.valor or 0), 0)
    if venta.saldo > 0.5 and venta.estado == "pagada":
        venta.estado = "credito"
    return pago


def editar_abono(pago, usuario, valor, medio, referencia="", motivo=""):
    """Corrige un abono de cliente (valor, medio o referencia). Cualquier usuario puede hacerlo.

    - Solo cambia la referencia: se corrige en el mismo abono.
    - Solo cambia el medio: se usa el cambio de medio de siempre (el abono se queda en su caja).
    - Cambia el valor: el abono anterior se reversa y se registra el corregido (en la caja abierta o,
      si no hay caja y no es efectivo, directo a la caja mayor). Se conserva la fecha del abono y su comprobante.
    Devuelve (pago_final, texto_antes)."""
    from models import Adjunto
    venta = pago.venta
    if pago.tipo != "abono":
        raise ErrorNegocio("Solo se editan abonos aquí. El pago de contado se corrige editando la venta.")
    if pago.anulado:
        raise ErrorNegocio("Ese abono ya estaba reversado.")
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    if medio is None:
        raise ErrorNegocio("Elige el medio de pago.")
    valor = round(valor or 0)
    if valor <= 0:
        raise ErrorNegocio("El abono debe ser mayor a 0. Si no hubo abono, usa «Reversar».")
    referencia = (referencia or "").strip()[:80]
    antes = f"{pesos(pago.valor)} en {pago.medio.nombre if pago.medio else ''}" + (f" · ref. {pago.referencia}" if pago.referencia else "")
    cambia_valor = abs(valor - (pago.valor or 0)) > 0.5
    cambia_medio = medio.id != pago.medio_id
    cambia_ref = referencia != (pago.referencia or "")
    if not (cambia_valor or cambia_medio or cambia_ref):
        raise ErrorNegocio("No cambiaste nada del abono.")
    if not cambia_valor:
        if cambia_medio:
            cambiar_medio_pago_venta(pago, usuario, medio)
        pago.referencia = referencia or None
        return pago, antes
    maximo = (venta.saldo or 0) + (pago.valor or 0)
    if valor > maximo + 0.5:
        raise ErrorNegocio(f"El abono supera lo que debe el cliente ({pesos(maximo)}).")
    fecha = pago.fecha
    motivo = (motivo or "").strip()
    reversar_abono(pago, usuario, ("EDITADO" + (f": {motivo}" if motivo else ""))[:60])
    db.session.flush()
    if turno_abierto():
        registrar_abono(venta, usuario, valor, medio, referencia)
        db.session.flush()
        nuevo = (PagoVenta.query.filter_by(venta_id=venta.id, tipo="abono", anulado=False)
                 .order_by(PagoVenta.id.desc()).first())
    else:
        nuevo = abono_directo_caja_mayor(venta, usuario, valor, medio, referencia)
        db.session.flush()
    nuevo.fecha = fecha
    Adjunto.query.filter_by(entidad="abono", ref_id=pago.id).update({"ref_id": nuevo.id})
    return nuevo, antes


def anular_venta(venta, usuario, motivo):
    if venta.anulada:
        raise ErrorNegocio("Esta venta ya estaba anulada.")
    if not (motivo or "").strip():
        raise ErrorNegocio("Escribe el motivo de la anulación.")
    if venta.devuelto:
        raise ErrorNegocio("La venta ya tiene devoluciones; usa devolución para el resto de productos.")
    pendientes = [p for p in venta.pagos if not p.anulado]
    cerradas = [p for p in pendientes if not (db.session.get(Turno, p.turno_id) or Turno()).abierto]
    if cerradas and not turno_abierto():
        raise ErrorNegocio("La venta se cobró en una caja ya cerrada: abre la caja para registrar el reembolso.")
    prods = bloquear([it.producto_id for it in venta.items])
    for it in venta.items:
        q = it.cantidad - (it.devuelto or 0) - (it.por_surtir or 0)   # lo por surtir nunca salió de bodega
        it.por_surtir = 0
        if q > TOL and not prods[it.producto_id].servicio:
            entrada(prods[it.producto_id], q, it.costo_unitario, "anula_venta", venta.folio, "venta", venta.id,
                    usuario.id, nota=motivo)
    from models import ManoObra
    manos = ManoObra.query.filter_by(venta_id=venta.id, anulado=False).all()
    if any(mo.pagado for mo in manos):
        raise ErrorNegocio("La mano de obra de esta venta ya se le pagó al mecánico: anula primero ese pago en «Mano de obra mecánico».")
    for mo in manos:
        for mid in (mo.movs or "").split(","):
            if mid.strip():
                anular_mov_caja(int(mid), usuario.id, f"Reembolso mano de obra por anulación {venta.folio}")
        mo.anulado = True
    for p in pendientes:
        anular_mov_caja(p.mov_caja_id, usuario.id, f"Reembolso por anulación {venta.folio}")
        p.anulado = True
    reemb = {}
    for p in pendientes:
        nom = p.medio.nombre if p.medio else "Pago"
        reemb[nom] = reemb.get(nom, 0) + (p.valor or 0)
    venta.estado = "anulada"
    import crm
    crm.anular_recordatorios(venta)
    venta.anulada_fecha = ahora()
    venta.anulada_motivo = motivo.strip()[:255]
    venta.anulada_por_id = usuario.id
    venta.anulada_numero = siguiente("sig_anulacion")
    venta.anulada_reembolso = ";".join(f"{k.replace(';', ',').replace('|', '/')}|{v:.0f}" for k, v in reemb.items() if v)[:255]
    if venta.pedido_id:
        ped = db.session.get(Pedido, venta.pedido_id)
        if ped:
            ped.estado = "cancelado"
            ped.gestion_nota = f"Venta {venta.folio} anulada: {motivo.strip()[:200]}"
    # aviso para todos los usuarios (el que anuló no lo recibe)
    cliente = venta.cliente_nombre or (venta.cliente.nombre if getattr(venta, "cliente", None) else "") or "Consumidor final"
    db.session.add(Mensaje(
        tipo="anulacion_venta", para="todos",
        titulo=f"{usuario.nombre} anuló la venta {venta.folio} por {pesos(venta.total)} ({venta.folio_anulacion})",
        texto=(f"Cliente: {cliente}\nVendida el {venta.fecha.strftime('%d/%m/%Y %I:%M %p')}\n"
               f"Motivo: {motivo.strip()}\nLos repuestos volvieron al inventario y el dinero salió de la caja.")[:600],
        url=f"/ventas/{venta.id}", autor_id=usuario.id,
    ))


def sacar_reembolso(venta, valor, medio, usuario, desde="caja"):
    """Saca el dinero que se le devuelve al cliente: de la caja del día o de la caja mayor.
    Con «bancos directo», lo que se devuelve por bancos sale de la caja mayor (allá está esa plata)."""
    if desde != "mayor" and not medio.es_efectivo and config().bancos_directo is not False:
        desde = "mayor"
    if desde == "mayor":
        from models import MovCajaMayor
        saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
        if valor > saldo + 0.5:
            raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; no alcanza para devolver {pesos(valor)}.")
        db.session.add(MovCajaMayor(tipo="salida", valor=round(valor), medio=medio, usuario_id=usuario.id, origen="dev_venta",
                                    ref_id=venta.id, numero=siguiente("sig_egreso_mayor"),
                                    beneficiario=(venta.cliente_nombre or "")[:140] or None,
                                    concepto=f"Devolución {venta.folio} (reembolso al cliente)"[:200]))
        db.session.flush()
    else:
        mov_caja("egreso", valor, medio, f"Devolución {venta.folio}", "devolucion", venta.id, usuario.id)


def pagos_por_medio(venta):
    """{medio: valor} de lo que el cliente pagó (contado y abonos vigentes), de mayor a menor."""
    tot = {}
    for p in venta.pagos:
        if not p.anulado and p.medio:
            tot[p.medio] = tot.get(p.medio, 0) + (p.valor or 0)
    return dict(sorted(tot.items(), key=lambda kv: -kv[1]))


def devuelto_por_medio(venta):
    """{medio_id: valor} ya reembolsado al cliente en devoluciones."""
    tot = {}
    for d in venta.devoluciones:
        for m, v, _ in d.reembolsos:
            if m:
                tot[m.id] = tot.get(m.id, 0) + v
    return tot


def efectivo_devolvible(venta):
    """Efectivo que el cliente pagó en esta venta menos el efectivo que ya se le devolvió."""
    dev = devuelto_por_medio(venta)
    return max(round(sum(v - dev.get(m.id, 0) for m, v in pagos_por_medio(venta).items() if m.es_efectivo)), 0)


def plan_reembolso_como_pago(venta, valor):
    """Reparte un reembolso entre los medios con que pagó el cliente: primero el efectivo (sale del cajón),
    luego los demás (salen de la caja mayor, donde quedó esa plata). [(medio, valor, desde)]"""
    dev = devuelto_por_medio(venta)
    disp = [(m, max(round(v - dev.get(m.id, 0)), 0)) for m, v in pagos_por_medio(venta).items()]
    disp.sort(key=lambda x: not x[0].es_efectivo)
    plan, falta = [], round(valor)
    for m, d in disp:
        if falta <= 0:
            break
        parte = min(d, falta)
        if parte > 0:
            plan.append((m, parte, "caja" if m.es_efectivo else "mayor"))
            falta -= parte
    if falta > 0.5:
        raise ErrorNegocio(f"No alcanza lo que pagó el cliente para devolverle {pesos(valor)} como pagó.")
    return plan


def _revisar_reembolso_efectivo(venta, valor, medio, desde, confirmado):
    """Evita sacar del cajón más efectivo del que el cliente pagó en efectivo sin que alguien lo confirme:
    si el cliente pagó por Nequi, BOLD o transferencia, lo normal es devolverle por ese mismo medio."""
    if not medio.es_efectivo or desde == "mayor" or confirmado:
        return
    disp = efectivo_devolvible(venta)
    if valor > disp + 0.5:
        otros = ", ".join(f"{m.nombre} {pesos(v)}" for m, v in pagos_por_medio(venta).items() if not m.es_efectivo)
        raise ErrorNegocio(f"El cliente pagó en efectivo solo {pesos(disp)}" + (f" (el resto fue {otros})" if otros else "")
                           + f" y quieres devolverle {pesos(valor)} en efectivo del cajón. Si se le devolvió por otro medio, "
                           "elige ese medio. Si de verdad le entregas efectivo del cajón, marca la casilla de confirmación.")


def devolver(venta, usuario, cantidades, medio, motivo, modo="saldo", desde="caja", confirmar_efectivo=False):
    """Devolución parcial: cantidades = {venta_item_id: cantidad}.
    modo="saldo": primero se descuenta de lo que debe y el resto se devuelve en dinero.
    modo="dinero": se le devuelve todo en dinero (hasta lo que pagó) y lo que debía sigue igual.
    modo="auto": según lo que devuelve: lo que se llevó a crédito baja la deuda y lo que pagó se le
    devuelve en dinero."""
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    if not (motivo or "").strip():
        raise ErrorNegocio("Escribe el motivo de la devolución (ej. no le sirvió a la moto).")
    items = {it.id: it for it in venta.items}
    lineas = []
    for iid, q in cantidades.items():
        it = items.get(int(iid))
        if it is None or q <= 0:
            continue
        disp = it.cantidad - (it.devuelto or 0)
        if q > disp + TOL:
            raise ErrorNegocio(f"De «{it.nombre}» solo quedan {cant(disp)} por devolver.")
        lineas.append((it, q))
    if not lineas:
        raise ErrorNegocio("Indica cuántas unidades devuelve el cliente.")
    prods = bloquear([it.producto_id for it, _ in lineas])
    valor = iva = costo = 0.0
    valor_credito = 0.0
    detalle = []
    for it, q in lineas:
        v_l = it.neto_unitario * q
        valor += v_l
        if it.credito:
            valor_credito += v_l
        iva += v_l - v_l / (1 + (it.iva_pct or 0) / 100)
        costo += it.costo_unitario * q
        pend = min(q, it.por_surtir or 0)   # primero se cancela lo que aún no se había surtido
        it.por_surtir = (it.por_surtir or 0) - pend
        if q - pend > TOL and not prods[it.producto_id].servicio:
            entrada(prods[it.producto_id], q - pend, it.costo_unitario, "devolucion", venta.folio, "venta", venta.id,
                    usuario.id, nota=motivo)
        it.devuelto = (it.devuelto or 0) + q
        detalle.append({"codigo": it.codigo, "nombre": it.nombre, "cantidad": q, "valor": round(v_l)})
    valor = round(valor)
    saldo_antes = venta.saldo
    venta.devuelto = (venta.devuelto or 0) + valor
    venta.iva_devuelto = (venta.iva_devuelto or 0) + round(iva)
    venta.costo_devuelto = (venta.costo_devuelto or 0) + costo
    # primero se descuenta de lo que debe; lo demás se le devuelve en dinero
    if modo == "dinero":
        reembolso = valor
    elif modo == "auto":
        valor_credito = round(valor_credito)
        reembolso = (valor - valor_credito) + max(valor_credito - saldo_antes, 0)
    else:
        reembolso = max(valor - saldo_antes, 0)
    if reembolso > (venta.pagado or 0):
        reembolso = venta.pagado or 0
    plan = None
    if reembolso and medio is None:   # «como pagó el cliente»
        plan = plan_reembolso_como_pago(venta, reembolso)
        medio = max(plan, key=lambda x: x[1])[0]
    elif reembolso:
        _revisar_reembolso_efectivo(venta, reembolso, medio, desde, confirmar_efectivo)
    dev = Devolucion(venta_id=venta.id, valor=valor, iva=round(iva), costo=costo, reembolso=reembolso,
                     medio=medio if reembolso else None, motivo=motivo.strip()[:255],
                     detalle=json.dumps(detalle), usuario_id=usuario.id)
    db.session.add(dev)
    db.session.flush()
    if plan:
        for m, parte, de in plan:
            sacar_reembolso(venta, parte, m, usuario, de)
        dev.partes = json.dumps([{"medio_id": m.id, "valor": parte, "mayor": de == "mayor"} for m, parte, de in plan])
        dev.desde_mayor = all(de == "mayor" for _, _, de in plan)
        venta.pagado = (venta.pagado or 0) - reembolso
    elif reembolso:
        sacar_reembolso(venta, reembolso, medio, usuario, desde)
        dev.desde_mayor = desde == "mayor" or (not medio.es_efectivo and config().bancos_directo is not False)
        venta.pagado = (venta.pagado or 0) - reembolso
    if venta.saldo <= 0 and venta.estado == "credito":
        venta.estado = "pagada"
    return dev


def devolucion_a_dinero(dev, usuario, medio, valor=None, desde="caja", confirmar_efectivo=False):
    """Corrige una devolución que se descontó de la deuda pero en realidad se le entregó el
    dinero al cliente: sale de la caja por ese medio y la deuda vuelve a subir."""
    venta = dev.venta
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    pendiente = round((dev.valor or 0) - (dev.reembolso or 0))
    if pendiente <= 0:
        raise ErrorNegocio("Esta devolución ya se pagó toda en dinero.")
    if dev.reembolso and dev.medio_id and medio.id != dev.medio_id:
        raise ErrorNegocio(f"Esta devolución ya tiene reembolso en {dev.medio.nombre}: usa ese mismo medio.")
    valor = round(valor or pendiente)
    if valor <= 0 or valor > pendiente:
        raise ErrorNegocio(f"El valor debe estar entre 1 y {pesos(pendiente)}.")
    if valor > (venta.pagado or 0):
        raise ErrorNegocio(f"El cliente solo ha pagado {pesos(venta.pagado or 0)}: no se le puede devolver más.")
    _revisar_reembolso_efectivo(venta, valor, medio, desde, confirmar_efectivo)
    sacar_reembolso(venta, valor, medio, usuario, desde)
    if desde == "mayor" or (not medio.es_efectivo and config().bancos_directo is not False):
        dev.desde_mayor = True
    venta.pagado = (venta.pagado or 0) - valor
    dev.reembolso = (dev.reembolso or 0) + valor
    dev.medio = medio
    if venta.saldo > 0 and venta.estado == "pagada" and venta.credito:
        venta.estado = "credito"
    return valor


# ================================================================== compras
def registrar_compra(usuario, proveedor, items, factura="", nota="", fecha=None, pago=None, plazo_dias=0,
                     actualizar_precios=False):
    """items: [{producto_id, cantidad, costo, credito?}] · pago: {modo: contado|credito, medio, desde_caja}
    o pago mixto: {pagos: [{medio, valor, desde_caja}]}: las líneas marcadas a crédito quedan por pagar
    y lo de contado se paga con esos medios (deben sumar exactamente lo de contado).
    actualizar_precios: sube el precio detal con la regla de ganancia de cada repuesto (nunca lo baja).
    Deja en c.precios_cambiados la lista [(producto, antes, después)]."""
    errores = []
    limpios = []
    for it in items or []:
        try:
            pid, q, c = int(it["producto_id"]), float(it["cantidad"]), float(it["costo"])
        except (KeyError, TypeError, ValueError):
            errores.append("Hay una línea con datos inválidos.")
            continue
        if q <= 0:
            errores.append("Las cantidades deben ser mayores a 0.")
        if c < 0:
            errores.append("Los costos no pueden ser negativos.")
        limpios.append((pid, q, c, bool(it.get("credito"))))
    if not limpios:
        errores.append("Agrega al menos un repuesto a la compra.")
    if errores:
        raise ErrorNegocio(sorted(set(errores)))
    prods = bloquear([l[0] for l in limpios])
    c = Compra(numero=siguiente("sig_compra"), fecha=fecha or ahora(), proveedor=proveedor,
               factura=(factura or "").strip()[:60] or None, nota=(nota or "").strip()[:300] or None,
               usuario_id=usuario.id)
    db.session.add(c)
    db.session.flush()
    doc = f"Compra C-{c.numero:05d}" + (f" · Fact. {c.factura}" if c.factura else "")
    total = 0.0
    cambiados = []
    a_credito = 0.0
    for pid, q, cu, cred in limpios:
        p = prods.get(pid)
        if p is None:
            raise ErrorNegocio("Uno de los productos no existe.")
        entrada(p, q, cu, "compra", doc[:60], "compra", c.id, usuario.id, fecha=c.fecha, actualizar_ultimo=True)
        c.items.append(CompraItem(producto=p, cantidad=q, costo_unitario=cu, credito=cred))
        total += q * cu
        a_credito += q * cu if cred else 0
        surtir_pendientes(p, usuario.id)
        if actualizar_precios:
            from models import config as _cfg
            nuevo = p.precio_por_regla(_cfg(), costo=cu)
            if nuevo and nuevo > (p.precio_detal or 0):
                cambiados.append((p, p.precio_detal or 0, nuevo))
                p.precio_detal = nuevo
    c.precios_cambiados = cambiados
    c.total = round(total)
    pago = pago or {}
    if "pagos" in pago:
        contado = max(c.total - round(a_credito), 0)
        lista = [p for p in pago["pagos"] if round(p.get("valor") or 0) > 0]
        suma = sum(round(p["valor"]) for p in lista)
        if pago.get("resto_credito") and suma <= contado + 1:
            pass   # lo que no cubran los pagos queda por pagar al proveedor
        elif abs(suma - contado) > 1:
            raise ErrorNegocio(f"Lo de contado es {pesos(contado)} y los pagos suman {pesos(suma)}. "
                               "Ajusta los valores o marca a crédito las líneas que quedan debiendo.")
        for p in lista:
            if p.get("medio") is None:
                raise ErrorNegocio("Elige el medio de cada pago.")
            pagar_compra(c, usuario, round(p["valor"]), p["medio"], bool(p.get("desde_caja")))
        if c.total - (c.pagado or 0) > 0.5:
            c.vence = (c.fecha.date() + timedelta(days=int(plazo_dias or 30)))
    elif pago.get("modo") == "credito":
        c.vence = (c.fecha.date() + timedelta(days=int(plazo_dias or 30)))
        for it in c.items:
            it.credito = True
    else:
        # contado: se paga solo lo que no esté marcado a crédito; lo marcado queda por pagar al proveedor
        contado = max(c.total - round(a_credito), 0)
        if contado > 0:
            pagar_compra(c, usuario, contado, pago.get("medio") or efectivo(), bool(pago.get("desde_caja")))
        if c.total - (c.pagado or 0) > 0.5:
            c.vence = (c.fecha.date() + timedelta(days=int(plazo_dias or 30)))
    return c


def costos_de_factura(c):
    """Si al editar la compra se perdieron los decimales de la factura (diferencias de unos pesos), devuelve las
    líneas con el costo exacto con que entró cada repuesto y el total original. None si no hay nada que recuperar."""
    if c.anulada or getattr(c, "devoluciones", None) or not c.items:
        return None
    orig = {}
    for m in Movimiento.query.filter_by(doc_tipo="compra", doc_id=c.id, tipo="compra").all():
        orig[m.producto_id] = orig.get(m.producto_id, 0) + m.cantidad * m.costo_unitario
    pids = [it.producto_id for it in c.items]
    if len(set(pids)) != len(pids) or set(pids) != set(orig):
        return None   # agregaron, quitaron o repitieron repuestos: el total cambió a propósito
    items = []
    for it in c.items:
        if abs(it.cantidad * it.costo_unitario - orig[it.producto_id]) > max(1, it.cantidad) * 0.5 + 0.5:
            return None   # le cambiaron el valor a propósito
        items.append({"producto_id": it.producto_id, "cantidad": it.cantidad, "costo": orig[it.producto_id] / it.cantidad})
    total = round(sum(orig.values()))
    return (items, total) if total != round(c.total or 0) else None


def pasar_a_unidades(p, por_juego, usuario):
    """Un repuesto que se compró por juego/caja y se vende suelto: 1 juego de 10 a $16.880 pasa a 10 unidades
    a $1.688. El valor de la compra, lo que se debe y el valor del inventario no cambian en un peso."""
    n = int(por_juego or 0)
    if n != (por_juego or 0) or not 2 <= n <= 1000:
        raise ErrorNegocio("Escribe cuántas unidades trae cada juego (un número entero de 2 en adelante).")
    p = bloquear([p.id])[p.id]
    if p.virtual or p.servicio or (p.stock or 0) <= TOL:
        raise ErrorNegocio("Este repuesto no tiene unidades físicas para convertir.")
    tipos = {t for (t,) in db.session.query(Movimiento.tipo).filter(Movimiento.producto_id == p.id).distinct()}
    otros = tipos - {"compra", "edita_compra", "inicial", "carga"}
    if otros:
        raise ErrorNegocio("Este repuesto ya tiene otros movimientos ("
                           + ", ".join(sorted(TIPOS_MOV.get(t, t).lower() for t in otros))
                           + "): convertirlo cambiaría ese historial.")
    if VentaItem.query.join(Venta).filter(VentaItem.producto_id == p.id, Venta.estado != "anulada").first():
        raise ErrorNegocio("Este repuesto ya tiene ventas: convertirlo cambiaría ese historial.")
    if PedidoItem.query.join(Pedido).filter(PedidoItem.producto_id == p.id, Pedido.estado == "pendiente").first():
        raise ErrorNegocio("Hay un pedido abierto con este repuesto: ciérralo antes de convertirlo.")
    antes = p.stock
    for it in CompraItem.query.filter_by(producto_id=p.id).all():
        c = it.compra
        if c is not None and c.anulada:
            continue
        it.cantidad = it.cantidad * n
        it.costo_unitario = (it.costo_unitario or 0) / n
        it.devuelto = (it.devuelto or 0) * n
        if c is not None and c.verif_datos:
            try:
                d = json.loads(c.verif_datos)
                if d.get(str(it.id)) is not None:
                    d[str(it.id)] = float(d[str(it.id)]) * n
                    c.verif_datos = json.dumps(d)
            except (ValueError, TypeError, AttributeError):
                pass
    p.stock = antes * n
    p.costo_promedio = (p.costo_promedio or 0) / n
    p.ultimo_costo = (p.ultimo_costo or 0) / n
    p.unidad = "unidad"
    p.descripcion = re.sub(r"\s*\((?:juego|kit|caja|paquete|par)\s*x\s*\d+\)", "", p.descripcion or "", flags=re.I) or None
    p.actualizar_busqueda()
    _kardex(p, "conversion", p.stock - antes, 0, "Juego a unidades", None, None, usuario.id,
            nota=f"{cant(antes)} juego(s) de {n} = {cant(p.stock)} unidades a {pesos(p.costo_promedio)}. El valor no cambia.")
    return p


def editar_compra(c, usuario, proveedor, items, factura="", nota="", fecha=None, vence=None):
    """Edita una compra ya registrada (solo administrador). Cambia encabezado y líneas: por cada repuesto
    aplica solo la diferencia contra lo que se había comprado, recalcula stock y costo promedio y deja
    una línea «Edición de compra» en el kardex. Los pagos hechos se conservan: si el total sube queda
    saldo por pagar; si baja, queda a favor."""
    if c.anulada:
        raise ErrorNegocio("La compra está anulada: no se puede editar.")
    if getattr(c, "devoluciones", None):
        raise ErrorNegocio("Esta compra tiene devoluciones al proveedor: no se puede editar.")
    errores, nuevos = [], {}
    # la pantalla muestra los costos sin decimales: si no lo cambiaron, se conserva el costo exacto de la factura
    exactos = {}
    for it in c.items:
        exactos.setdefault(it.producto_id, []).append(it.costo_unitario or 0)
    for it in items or []:
        try:
            pid, q, cu = int(it["producto_id"]), float(it["cantidad"]), float(it["costo"])
        except (KeyError, TypeError, ValueError):
            errores.append("Hay una línea con datos inválidos.")
            continue
        igual = [x for x in exactos.get(pid, []) if abs(x - cu) <= 0.5 and abs(cu - round(cu)) < 1e-9]
        if igual:
            cu = it["costo"] = min(igual, key=lambda x: abs(x - cu))
        if q <= 0:
            errores.append("Las cantidades deben ser mayores a 0.")
        if cu < 0:
            errores.append("Los costos no pueden ser negativos.")
        q0, v0 = nuevos.get(pid, (0.0, 0.0))
        nuevos[pid] = (q0 + q, v0 + q * cu)
    if not nuevos:
        errores.append("La compra debe tener al menos un repuesto. Si no sirve, anúlala.")
    if errores:
        raise ErrorNegocio(sorted(set(errores)))
    viejos = {}
    for it in c.items:
        q0, v0 = viejos.get(it.producto_id, (0.0, 0.0))
        viejos[it.producto_id] = (q0 + it.cantidad, v0 + it.cantidad * it.costo_unitario)
    prods = bloquear(list(set(viejos) | set(nuevos)))
    for pid in nuevos:
        if prods.get(pid) is None:
            raise ErrorNegocio("Uno de los productos no existe.")
    # que ningún repuesto quede con stock negativo (unidades de esta compra que ya se vendieron)
    for pid, p in prods.items():
        oq, nq = viejos.get(pid, (0, 0))[0], nuevos.get(pid, (0, 0))[0]
        if nq < oq and (p.stock or 0) - oq + nq < -TOL:
            raise ErrorNegocio(f"No se puede bajar «{p.nombre}» a {cant(nq)}: de esta compra ya salieron unidades "
                               f"(hay {cant(p.stock)} en stock y la compra tenía {cant(oq)}).")
    doc = f"Compra C-{c.numero:05d}"
    cambios = []
    for pid, p in prods.items():
        (oq, ov), (nq, nv) = viejos.get(pid, (0.0, 0.0)), nuevos.get(pid, (0.0, 0.0))
        if abs(oq - nq) <= TOL and abs(ov - nv) <= 0.5:
            continue
        stock, cp = (p.stock or 0), (p.costo_promedio or 0)
        base_q, base_v = stock - oq, stock * cp - ov          # inventario sin esta compra
        if base_q <= TOL or base_v < 0:
            base_q, base_v = max(base_q, 0), max(base_q, 0) * cp
        final = stock - oq + nq
        if final > TOL and (base_q + nq) > TOL:
            p.costo_promedio = round((base_v + nv) / (base_q + nq), 4)
        elif nq > TOL:
            p.costo_promedio = round(nv / nq, 4)
        p.stock = final
        if nq > TOL:
            p.ultimo_costo = round(nv / nq, 4)
            if p.virtual and final > TOL:
                p.virtual = False
        antes = f"{cant(oq)} a {pesos(ov / oq)}" if oq > TOL else "no estaba"
        ahora_txt = f"{cant(nq)} a {pesos(nv / nq)}" if nq > TOL else "se quitó"
        cu_mov = (nv / nq) if nq > TOL else (ov / oq if oq > TOL else 0)
        _kardex(p, "edita_compra", nq - oq, cu_mov, doc, "compra", c.id, usuario.id,
                nota=f"Edición de compra: antes {antes}, ahora {ahora_txt}")
        cambios.append(f"{p.nombre[:50]}: {antes} → {ahora_txt}")
        if nq > oq:
            surtir_pendientes(p, usuario.id)
    # líneas nuevas
    for it in list(c.items):
        c.items.remove(it)
        db.session.delete(it)
    for it in items:
        c.items.append(CompraItem(producto=prods[int(it["producto_id"])], cantidad=float(it["cantidad"]),
                                  costo_unitario=float(it["costo"])))
    total_antes = c.total or 0
    if abs(sum(v for _, v in nuevos.values()) - sum(v for _, v in viejos.values())) > 0.5:
        c.total = round(sum(v for _, v in nuevos.values()))   # si el valor no cambió, el total de la factura queda idéntico
    # encabezado
    if (c.proveedor_id or None) != (proveedor.id if proveedor else None):
        cambios.append(f"Proveedor: {c.proveedor.nombre if c.proveedor else '—'} → {proveedor.nombre if proveedor else '—'}")
    c.proveedor = proveedor
    factura = (factura or "").strip()[:60] or None
    if factura != c.factura:
        cambios.append(f"Factura: {c.factura or '—'} → {factura or '—'}")
    c.factura = factura
    c.nota = (nota or "").strip()[:300] or None
    if fecha and fecha.date() != c.fecha.date():
        cambios.append(f"Fecha: {c.fecha:%d/%m/%Y} → {fecha:%d/%m/%Y}")
        c.fecha = fecha
    if vence != c.vence:
        c.vence = vence
    if abs(total_antes - c.total) > 0.5:
        cambios.append(f"Total: {pesos(total_antes)} → {pesos(c.total)}")
    if c.saldo > 0.5 and not c.vence:
        c.vence = c.fecha.date() + timedelta(days=30)
    return cambios


def pendientes_por_surtir(producto_id=None):
    q = (VentaItem.query.join(Venta).filter(VentaItem.por_surtir > TOL, Venta.estado != "anulada")
         .order_by(Venta.fecha, VentaItem.id))
    if producto_id:
        q = q.filter(VentaItem.producto_id == producto_id)
    return q.all()


def surtir_pendientes(p, usuario_id):
    """Con las unidades que acaban de llegar, entrega las ventas de la bodega virtual que estaban pendientes
    (las más antiguas primero) y les cambia el costo virtual por el costo real."""
    surtidas = 0.0
    for it in pendientes_por_surtir(p.id):
        n = min(it.por_surtir, p.stock or 0)
        if n <= TOL:
            break
        v = it.venta
        real = salida(p, n, "venta", v.folio, "venta", v.id, usuario_id, nota="Surtido de venta de bodega virtual")
        ajuste = n * (real - (it.costo_estimado or 0))
        it.costo_unitario = (it.costo_unitario or 0) + (ajuste / it.cantidad if it.cantidad else 0)
        v.costo = round((v.costo or 0) + ajuste, 2)
        it.por_surtir -= n
        surtidas += n
    return surtidas


def pagar_compra(c, usuario, valor, medio, desde_caja):
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    valor = round(valor)
    if valor <= 0:
        raise ErrorNegocio("El pago debe ser mayor a 0.")
    if valor > c.saldo + 0.5:
        raise ErrorNegocio(f"El pago supera el saldo ({pesos(c.saldo)}).")
    if desde_caja and medio is not None and not medio.es_efectivo and config().bancos_directo is not False:
        # lo de bancos (BOLD, Nequi…) no se queda en la caja del día: pasa directo a la caja mayor, así que un pago
        # con ese medio sale de la caja mayor (si saliera de la caja del día la dejaría en negativo)
        return pagar_desde_caja_mayor(usuario, "proveedor", valor, medio, compra=c)
    mov = None
    if desde_caja:
        prov = c.proveedor.nombre if c.proveedor else "proveedor"
        quien = f" · a {c.socio.nombre} (socio, la había pagado él)" if c.socio else ""
        mov = mov_caja("egreso", valor, medio, f"Pago compra C-{c.numero:05d} · {prov}{quien}"[:200], "compra", c.id, usuario.id)
    c.pagos.append(PagoCompra(valor=valor, medio=medio, desde_caja=bool(mov), mov_caja_id=mov.id if mov else None,
                              usuario_id=usuario.id))
    c.pagado = (c.pagado or 0) + valor
    if mov:
        mov.proveedor_id = c.proveedor_id
    return mov


def sincronizar_items_pagados(c):
    """Reparte lo pagado de la compra entre sus líneas cuando no cuadra (compras viejas o pagos sin elegir ítems):
    primero las líneas de contado, luego las de crédito, en orden. Lo que ya estaba asignado a una línea se respeta."""
    asignado = sum(it.pagado or 0 for it in c.items)
    falta = round((c.pagado or 0) - asignado)
    if falta <= 0:
        return
    for it in sorted(c.items, key=lambda i: (bool(i.credito), i.id or 0)):
        if falta <= 0:
            break
        x = min(it.por_pagar, falta)
        if x > 0:
            it.pagado = (it.pagado or 0) + x
            falta -= x


def _asignar_a_items(c, valor, item_ids=None):
    """Marca como pagadas las líneas elegidas (o, sin elegir, en orden) hasta cubrir `valor`."""
    lineas = [it for it in c.items if item_ids is None or it.id in item_ids]
    for it in sorted(lineas, key=lambda i: (bool(i.credito), i.id or 0)):
        if valor <= 0:
            break
        x = min(it.por_pagar, valor)
        if x > 0:
            it.pagado = (it.pagado or 0) + x
            valor -= x
    if valor > 0.5 and item_ids is not None:   # sobra (la compra vale distinto a la suma de sus líneas): al resto
        _asignar_a_items(c, valor, None)


def valor_items_compra(c, item_ids):
    """Lo que falta por pagar de las líneas elegidas, sin pasar del saldo de la compra."""
    sincronizar_items_pagados(c)
    return min(round(sum(it.por_pagar for it in c.items if it.id in item_ids)), round(c.saldo))


def pagar_compras(usuario, selecciones, pagos, soporte=None):
    """Pago de varias compras a la vez, con uno o varios medios (ej. 350.000 por BOLD y 350.000 en efectivo).
    selecciones: [(compra, item_ids o None)] — None = todo el saldo; con ítems = solo lo que falta de esas líneas.
    pagos: [(medio, fuente, valor)] — fuente «mayor» (caja mayor), «caja» (caja del día) o «sin» (solo se registra).
    Los medios se reparten entre las compras en orden. Devuelve un resumen."""
    errores = []
    plan = []   # (compra, item_ids, valor)
    for c, ids in selecciones:
        if c.anulada or c.saldo <= 0.5:
            errores.append(f"La compra C-{c.numero:05d} ya no tiene saldo.")
            continue
        sincronizar_items_pagados(c)
        v = valor_items_compra(c, set(ids)) if ids else round(c.saldo)
        if v <= 0:
            errores.append(f"En la compra C-{c.numero:05d} los ítems elegidos ya están pagados.")
            continue
        plan.append((c, set(ids) if ids else None, v))
    if not plan and not errores:
        errores.append("Selecciona al menos una compra para pagar.")
    lineas = [(m, f, round(v or 0)) for m, f, v in pagos if round(v or 0) > 0]
    if not lineas:
        errores.append("Escribe cuánto pagas y con qué medio.")
    for m, f, v in lineas:
        if m is None:
            errores.append("Elige el medio de cada pago.")
        if f not in ("mayor", "caja", "sin"):
            errores.append("Elige de dónde sale cada pago (caja mayor, caja del día o solo registrar).")
    total = sum(v for _, _, v in plan)
    pagado = sum(v for _, _, v in lineas)
    if not errores and pagado != total:
        errores.append(f"Los pagos suman {pesos(pagado)} y lo seleccionado suma {pesos(total)}: deben ser iguales.")
    if errores:
        raise ErrorNegocio(errores)
    # se reparten los medios entre las compras, en orden
    pendientes = [[m, f, v] for m, f, v in lineas]
    detalle = []
    for c, ids, v in plan:
        falta = v
        while falta > 0:
            m, f, disp = pendientes[0]
            x = min(falta, disp)
            if f == "mayor":
                pagar_desde_caja_mayor(usuario, "proveedor", x, m, compra=c)
            else:
                pagar_compra(c, usuario, x, m, f == "caja")
            pg = c.pagos[-1]
            if soporte:
                pg.soporte, pg.soporte_mime, pg.soporte_nombre = soporte
            detalle.append(f"C-{c.numero:05d} {pesos(x)} {m.nombre}")
            falta -= x
            pendientes[0][2] -= x
            if pendientes[0][2] <= 0:
                pendientes.pop(0)
        _asignar_a_items(c, v, ids)
    return f"{len(plan)} compra(s) pagadas por {pesos(total)}: " + " · ".join(detalle)


def desarmar(usuario, producto, cantidad, partes, nota=""):
    """Divide `cantidad` unidades de `producto` en otras: partes = [(producto, cantidad, costo_total)].
    El costo de lo que sale (al costo promedio) se reparte entre las partes; deben sumar lo mismo."""
    from models import Desarme, DesarmeItem
    errores = []
    cantidad = float(cantidad or 0)
    if producto is None or not producto.activo:
        errores.append("El repuesto no existe o está inactivo.")
    if cantidad <= 0:
        errores.append("Escribe cuántas unidades vas a dividir.")
    elif producto is not None and (producto.stock or 0) + TOL < cantidad:
        errores.append(f"Solo hay {cant(producto.stock)} de «{producto.nombre}»: no puedes dividir {cant(cantidad)}.")
    partes = [(p, float(q or 0), round(float(c or 0))) for p, q, c in partes if p is not None or q or c]
    if len(partes) < 2:
        errores.append("Elige al menos dos repuestos en los que se divide.")
    for p, q, c in partes:
        if p is None:
            errores.append("Hay una parte sin repuesto: búscalo o créalo.")
        elif producto is not None and p.id == producto.id:
            errores.append("Una parte no puede ser el mismo repuesto que divides.")
        if q <= 0:
            errores.append(f"La cantidad de «{p.nombre if p else 'una parte'}» debe ser mayor a 0.")
        if c < 0:
            errores.append("Ningún costo puede ser negativo.")
    total = round(cantidad * (producto.costo_promedio or 0)) if producto is not None else 0
    if not errores and abs(sum(c for _, _, c in partes) - total) > 1:
        errores.append(f"Los costos de las partes suman {pesos(sum(c for _, _, c in partes))} y deben sumar {pesos(total)} "
                       f"(lo que vale lo que divides al costo promedio).")
    if errores:
        raise ErrorNegocio(errores)
    d = Desarme(numero=siguiente("sig_desarme"), producto=producto, cantidad=cantidad, costo_total=total,
                nota=(nota or "").strip()[:300] or None, usuario_id=usuario.id)
    db.session.add(d)
    db.session.flush()
    salida(producto, cantidad, "desarme_salida", d.folio, "desarme", d.id, usuario.id,
           f"Dividido en: " + ", ".join(p.nombre for p, _, _ in partes))
    for p, q, c in partes:
        d.partes.append(DesarmeItem(producto=p, cantidad=q, costo_total=c))
        entrada(p, q, c / q, "desarme_entrada", d.folio, "desarme", d.id, usuario.id, f"Sale de {producto.nombre}")
    return d


def anular_desarme(d, usuario):
    if d.anulado:
        raise ErrorNegocio("Ese desarme ya está anulado.")
    for it in d.partes:
        if (it.producto.stock or 0) + TOL < it.cantidad:
            raise ErrorNegocio(f"No se puede anular: de «{it.producto.nombre}» quedan {cant(it.producto.stock)} y el desarme metió {cant(it.cantidad)} (ya se vendieron).")
    for it in d.partes:
        salida(it.producto, it.cantidad, "anula_desarme", d.folio, "desarme", d.id, usuario.id, "Anulación del desarme")
    entrada(d.producto, d.cantidad, d.costo_total / d.cantidad if d.cantidad else 0, "anula_desarme", d.folio, "desarme", d.id,
            usuario.id, "Anulación del desarme")
    d.anulado = True


def cambiar_proveedor_compra(c, nuevo, usuario):
    """Cambia el proveedor de una compra (ej. una de arrastre donde se escribió mal dónde se compró): la compra, sus
    pagos en caja y caja mayor, y el «dónde se compra» de los repuestos de arrastre. No cambia valores ni stock."""
    from models import MovCajaMayor
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    if nuevo is None:
        raise ErrorNegocio("Elige o escribe el proveedor.")
    antes = c.proveedor.nombre if c.proveedor else ""
    if c.proveedor_id == nuevo.id:
        raise ErrorNegocio(f"La compra ya es de {nuevo.nombre}.")
    c.proveedor = nuevo
    for pg in c.pagos:
        if pg.mov_caja_id:
            m = db.session.get(MovCaja, pg.mov_caja_id)
            if m is not None:
                m.proveedor_id = nuevo.id
                if antes and m.concepto:
                    m.concepto = m.concepto.replace(antes, nuevo.nombre)[:200]
        if pg.mov_mayor_id:
            mm = db.session.get(MovCajaMayor, pg.mov_mayor_id)
            if mm is not None:
                if antes and mm.concepto:
                    mm.concepto = mm.concepto.replace(antes, nuevo.nombre)[:200]
                mm.beneficiario = nuevo.nombre[:140]
    for it in c.items:
        p = it.producto
        if p is not None and (p.virtual or (p.codigo or "").startswith("ARR-") or (antes and p.donde_comprar == antes)):
            p.donde_comprar = nuevo.nombre[:120]
    return f"Compra C-{c.numero:05d}: proveedor cambiado de {antes or 'sin proveedor'} a {nuevo.nombre}."


def aplicar_a_favor(origen, destino, usuario, valor=None):
    """Lo que se le pagó de más a un proveedor en una compra (saldo a favor) se pasa a otra compra suya con saldo:
    el pago se divide y la parte sobrante queda como pago de la otra compra (mismo medio, caja y fecha). No mueve plata."""
    if origen.anulada or destino.anulada:
        raise ErrorNegocio("Una de las compras está anulada.")
    if origen.id == destino.id:
        raise ErrorNegocio("Elige otra compra.")
    if (origen.proveedor_id or 0) != (destino.proveedor_id or 0) or origen.socio_id != destino.socio_id:
        raise ErrorNegocio("Las dos compras deben ser del mismo proveedor.")
    disp = round(origen.a_favor)
    valor = round(valor) if valor else min(disp, round(destino.saldo))
    if disp <= 0:
        raise ErrorNegocio(f"La compra C-{origen.numero:05d} no tiene saldo a favor.")
    if valor <= 0 or valor > disp or valor > round(destino.saldo) + 0.5:
        raise ErrorNegocio(f"Se pueden pasar hasta {pesos(min(disp, round(destino.saldo)))}.")
    falta = valor
    for pg in sorted(origen.pagos, key=lambda p: (p.fecha or ahora(), p.id or 0), reverse=True):
        if falta <= 0:
            break
        x = min(round(pg.valor or 0), falta)
        if x <= 0:
            continue
        destino.pagos.append(PagoCompra(fecha=pg.fecha, valor=x, medio=pg.medio, desde_caja=pg.desde_caja,
                                        mov_caja_id=pg.mov_caja_id, mov_mayor_id=pg.mov_mayor_id, usuario_id=usuario.id,
                                        concepto=pg.concepto))
        if x >= round(pg.valor or 0):
            origen.pagos.remove(pg)
            db.session.delete(pg)
        else:
            pg.valor = round(pg.valor) - x
        falta -= x
    origen.pagado = max((origen.pagado or 0) - valor, 0)
    destino.pagado = (destino.pagado or 0) + valor
    _asignar_a_items(destino, valor)
    return (f"{pesos(valor)} a favor de la compra C-{origen.numero:05d} aplicados a la C-{destino.numero:05d}"
            + (f" (queda debiendo {pesos(destino.saldo)})." if destino.saldo > 0.5 else " (queda pagada)."))


def compra_pagada_por_socio(c, socio, medio_txt):
    """La compra se pagó de contado al proveedor, pero con plata de un socio: el saldo queda como deuda con él."""
    if socio is None:
        raise ErrorNegocio("Elige el socio que pagó la compra.")
    c.socio_id, c.socio_medio, c.vence = socio.id, (medio_txt or "").strip()[:60] or None, None


def compra_pasar_a_socio(c, socio, medio_txt):
    """Compra ya registrada (a crédito) que en realidad le pagó un socio al proveedor: lo que falta por pagar
    deja de ser deuda con el proveedor y pasa a ser deuda del negocio con el socio. No mueve caja."""
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    if c.socio_id:
        raise ErrorNegocio(f"Esta compra ya figura como pagada por {c.socio.nombre}.")
    if c.saldo <= 0.5:
        raise ErrorNegocio("Esta compra no tiene saldo pendiente con el proveedor.")
    compra_pagada_por_socio(c, socio, medio_txt)


def compra_socio_a_aporte(c, usuario):
    """El socio decide no cobrar lo que se le debe de esta compra: el saldo pasa a Inversión inicial como lo que él puso."""
    from models import Inversion
    if c.anulada or not c.socio:
        raise ErrorNegocio("Esta compra no es una deuda con un socio.")
    valor = round(c.saldo)
    if valor <= 0:
        raise ErrorNegocio("A esta compra ya no le queda saldo con el socio.")
    prov = c.proveedor.nombre if c.proveedor else "proveedor"
    inv = Inversion(fecha=c.fecha.date(), concepto=f"Compra C-{c.numero:05d} · {prov}"[:200], categoria="Mercancía inicial",
                    tipo="inventario", valor=valor, socio_id=c.socio_id, proveedor=prov[:120], medio=c.socio_medio,
                    nota=(f"Factura {c.factura} · " if c.factura else "") + f"{c.socio.nombre} la pagó y la dejó como aporte",
                    usuario_id=usuario.id)
    db.session.add(inv)
    c.pagos.append(PagoCompra(valor=valor, medio=None, desde_caja=False, usuario_id=usuario.id,
                              concepto="El socio la dejó como aporte (Inversión inicial)"))
    c.pagado = (c.pagado or 0) + valor
    return inv


def cambiar_pago_compra(pg, usuario, medio=None):
    """Solo administrador: cambia el medio con que se pagó una compra (ej. Efectivo → Nequi), o con medio=None
    quita el pago y la compra queda a crédito (cuenta por pagar). Si el pago salió de la caja, se reversa
    ese movimiento y se registra la salida por el medio nuevo en la caja abierta."""
    c = pg.compra
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    antes = pg.medio.nombre if pg.medio else "sin medio"
    if medio is not None and pg.medio_id == medio.id:
        raise ErrorNegocio(f"Ese pago ya está registrado con {medio.nombre}.")
    if pg.desde_caja and pg.mov_caja_id:
        anular_mov_caja(pg.mov_caja_id, usuario.id, f"Cambio de medio de pago · compra C-{c.numero:05d}")
    if not pg.desde_caja and fuente_pago_compra(pg) == "mayor":
        # salió de la caja mayor: esa salida (y su 4x1000) se reversa para que la plata vuelva a la caja mayor
        from models import MovCajaMayor
        mm = db.session.get(MovCajaMayor, pg.mov_mayor_id) if pg.mov_mayor_id else None
        if mm is None:
            mm = MovCajaMayor.query.filter_by(origen="pago_compra", anulado=False, ref_id=c.id, medio_id=pg.medio_id) \
                .filter(db.func.round(MovCajaMayor.valor) == round(pg.valor or 0)).first()
        compartido = mm is not None and PagoCompra.query.filter(PagoCompra.mov_mayor_id == mm.id, PagoCompra.id != pg.id).count()
        if mm is not None and not mm.anulado and not compartido and round(mm.valor) == round(pg.valor or 0):
            anular_caja_mayor(usuario, mm)
        elif mm is not None and not mm.anulado:
            # la salida pagó varias compras juntas: se registra la devolución solo de esta parte
            db.session.add(MovCajaMayor(tipo="entrada", valor=round(pg.valor or 0), medio=pg.medio, origen="manual",
                                        concepto=f"Pago de la compra C-{c.numero:05d} reversado (cambio de medio)"[:200],
                                        usuario_id=usuario.id))
        valor_mayor = round(pg.valor or 0)
        if pg in c.pagos:   # anular la salida de la caja mayor ya quita el pago de la compra; si no, se quita aquí
            c.pagado = max((c.pagado or 0) - (pg.valor or 0), 0)
            c.pagos.remove(pg)
        if pg in db.session:
            db.session.delete(pg)
        db.session.flush()
        if medio is None:
            if not c.vence:
                c.vence = (c.fecha.date() if c.fecha else ahora().date()) + timedelta(days=30)
            return f"Pago de {pesos(valor_mayor)} ({antes}) quitado y devuelto a la caja mayor: la compra C-{c.numero:05d} queda a crédito."
        pagar_desde_caja_mayor(usuario, "proveedor", valor_mayor, medio, compra=c)
        return f"Pago de {pesos(valor_mayor)} de la compra C-{c.numero:05d}: {antes} → {medio.nombre} (caja mayor)."
    if medio is None:
        c.pagado = max((c.pagado or 0) - (pg.valor or 0), 0)
        if not c.vence:
            c.vence = (c.fecha.date() if c.fecha else ahora().date()) + timedelta(days=30)   # 30 días desde la fecha de la compra
        c.pagos.remove(pg)
        db.session.delete(pg)
        return f"Pago de {pesos(pg.valor)} ({antes}) quitado: la compra C-{c.numero:05d} queda a crédito."
    if pg.desde_caja:
        prov = c.proveedor.nombre if c.proveedor else "proveedor"
        mov = mov_caja("egreso", pg.valor, medio, f"Pago compra C-{c.numero:05d} · {prov} (cambio de medio)",
                       "compra", c.id, usuario.id)
        mov.proveedor_id = c.proveedor_id
        pg.mov_caja_id = mov.id
    pg.medio = medio
    return f"Pago de {pesos(pg.valor)} de la compra C-{c.numero:05d}: {antes} → {medio.nombre}."


def devolver_a_proveedor(c, usuario, cantidades, motivo, nota="", reembolso_medio=None):
    """Devuelve repuestos de una compra al proveedor. cantidades: {compra_item_id: cantidad}.
    El valor (al costo de esa compra) se descuenta de lo que se le debe; si ya estaba pagado y el proveedor
    devuelve el dinero, entra a la caja (reembolso_medio); si no, queda a favor."""
    from models import DevolucionCompra, DevolucionCompraItem, MOTIVOS_DEV_COMPRA
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    if motivo not in MOTIVOS_DEV_COMPRA:
        raise ErrorNegocio("Elige el motivo de la devolución.")
    items = {it.id: it for it in c.items}
    lineas = []
    for iid, q in (cantidades or {}).items():
        it = items.get(int(iid))
        q = float(q or 0)
        if not it or q <= 0:
            continue
        disponible = it.cantidad - (it.devuelto or 0)
        if q > disponible + TOL:
            raise ErrorNegocio(f"De «{it.producto.nombre}» solo se pueden devolver {cant(disponible)}.")
        lineas.append((it, q))
    if not lineas:
        raise ErrorNegocio("Escribe cuántas unidades devuelves de al menos un repuesto.")
    prods = bloquear([it.producto_id for it, _ in lineas])
    for it, q in lineas:
        p = prods[it.producto_id]
        if (p.stock or 0) + TOL < q:
            raise ErrorNegocio(f"De «{p.nombre}» solo hay {cant(p.stock)} en stock: no se pueden devolver {cant(q)}.")
    saldo_antes = c.saldo
    d = DevolucionCompra(numero=siguiente("sig_dev_compra"), compra=c, motivo=motivo,
                         nota=(nota or "").strip()[:300] or None, usuario_id=usuario.id)
    db.session.add(d)
    db.session.flush()
    total = 0.0
    for it, q in lineas:
        p = prods[it.producto_id]
        p.costo_promedio = round(quitar_de_promedio(p.stock, p.costo_promedio, q, it.costo_unitario), 4)
        p.stock -= q
        it.devuelto = (it.devuelto or 0) + q
        total += q * it.costo_unitario
        d.items.append(DevolucionCompraItem(compra_item_id=it.id, producto_id=p.id, cantidad=q,
                                            costo_unitario=it.costo_unitario))
        _kardex(p, "devolucion_compra", -q, it.costo_unitario, f"{d.folio} · compra C-{c.numero:05d}", "dev_compra",
                d.id, usuario.id, nota=motivo)
    total = round(total)
    d.total = total
    c.devuelto = (c.devuelto or 0) + total
    d.descontado = min(total, saldo_antes)
    excedente = total - d.descontado      # ya estaba pagado
    if excedente > 0 and reembolso_medio is not None:
        prov = c.proveedor.nombre if c.proveedor else "proveedor"
        mov = mov_caja("ingreso", excedente, reembolso_medio, f"Reembolso {d.folio} · {prov}", "dev_compra", d.id,
                       usuario.id)
        d.reembolso, d.reembolso_medio, d.mov_caja_id = excedente, reembolso_medio, mov.id
    return d


def anular_compra(c, usuario):
    if c.anulada:
        raise ErrorNegocio("Esta compra ya estaba anulada.")
    if getattr(c, "devoluciones", None):
        raise ErrorNegocio("Esta compra tiene devoluciones al proveedor: no se puede anular completa. "
                           "Devuelve el resto con «Devolver al proveedor» o haz un ajuste.")
    prods = bloquear([it.producto_id for it in c.items])
    for it in c.items:
        p = prods[it.producto_id]
        if (p.stock or 0) + TOL < it.cantidad:
            raise ErrorNegocio(f"No se puede anular: de «{p.nombre}» ya se vendieron unidades de esta compra "
                               f"(quedan {cant(p.stock)}). Haz un ajuste en su lugar.")
    for it in c.items:
        p = prods[it.producto_id]
        p.costo_promedio = round(quitar_de_promedio(p.stock, p.costo_promedio, it.cantidad, it.costo_unitario), 4)
        p.stock -= it.cantidad
        _kardex(p, "anula_compra", -it.cantidad, it.costo_unitario, f"Compra C-{c.numero:05d}", "compra", c.id,
                usuario.id)
    for pg in list(c.pagos):
        if pg.desde_caja:
            anular_mov_caja(pg.mov_caja_id, usuario.id, f"Reverso pago compra C-{c.numero:05d}")
    # salidas del cajón de esta compra que quedaron sin enlazar a su pago (en la caja abierta): también vuelven
    for m in MovCaja.query.filter(MovCaja.tipo == "egreso", MovCaja.origen.in_(("compra", "proveedor")),
                                  MovCaja.ref_id == c.id, MovCaja.anulado.is_(False)).all():
        if m.turno and m.turno.abierto:
            m.anulado = True
    # pagos que salieron de la caja mayor (BOLD, transferencias): la plata vuelve a la caja mayor
    from models import MovCajaMayor
    for mm in MovCajaMayor.query.filter_by(origen="pago_compra", ref_id=c.id, anulado=False).all():
        anular_caja_mayor(usuario, mm)
    c.anulada = True


# ================================================================== ajustes
def registrar_ajuste(usuario, motivo, items, nota=""):
    if motivo not in MOTIVOS_AJUSTE:
        raise ErrorNegocio("Elige el motivo del ajuste.")
    sentido = MOTIVOS_AJUSTE[motivo][1]
    limpios = []
    for it in items or []:
        try:
            pid, q = int(it["producto_id"]), float(it["cantidad"])
            cu = float(it.get("costo") or 0)
        except (KeyError, TypeError, ValueError):
            raise ErrorNegocio("Hay una línea con datos inválidos.")
        if q <= 0:
            raise ErrorNegocio("Las cantidades deben ser mayores a 0.")
        limpios.append((pid, q, cu))
    if not limpios:
        raise ErrorNegocio("Agrega al menos un repuesto.")
    prods = bloquear([pid for pid, _, _ in limpios])
    a = Ajuste(numero=siguiente("sig_ajuste"), motivo=motivo, nota=(nota or "").strip()[:300] or None,
               usuario_id=usuario.id)
    db.session.add(a)
    db.session.flush()
    doc = f"Ajuste A-{a.numero:05d}"
    for pid, q, cu in limpios:
        p = prods[pid]
        if sentido == "entrada":
            costo = cu if cu > 0 else (p.costo_promedio or p.ultimo_costo or p.costo_virtual or 0)
            entrada(p, q, costo, "inicial" if motivo == "inicial" else "ajuste_entrada", doc, "ajuste", a.id,
                    usuario.id, nota=MOTIVOS_AJUSTE[motivo][0])
            surtir_pendientes(p, usuario.id)
        else:
            costo = salida(p, q, "ajuste_salida", doc, "ajuste", a.id, usuario.id, nota=MOTIVOS_AJUSTE[motivo][0])
        a.items.append(AjusteItem(producto=p, cantidad=q, costo_unitario=costo))
    return a


def productos_contables():
    """Repuestos que se pueden contar en una toma física: reales y activos (sin bodega virtual ni servicios)."""
    return Producto.query.filter(Producto.activo.is_(True), Producto.virtual.is_(False),
                                 or_(Producto.servicio.is_(None), Producto.servicio.is_(False)),
                                 or_(Producto.origen.is_(None), Producto.origen != "sin_control"))


def crear_toma(usuario, categoria=None, agotados=False, ciega=False):
    """Abre una toma física con los repuestos reales (sin bodega virtual ni servicios). No mueve inventario.
    Con «ciega» quien cuenta no ve lo que dice el sistema: solo sabe qué repuestos debe volver a contar."""
    from models import TomaFisica, TomaItem
    q = productos_contables()
    if categoria is not None:
        q = q.filter(Producto.categoria_id == categoria.id)
    if not agotados:
        q = q.filter(Producto.stock > 0)
    ids = [i for (i,) in q.with_entities(Producto.id).all()]
    if not ids:
        raise ErrorNegocio("No hay repuestos con existencias para contar en esa selección.")
    t = TomaFisica(numero=siguiente("sig_toma"), usuario_id=usuario.id, ciega=bool(ciega),
                   alcance=((categoria.nombre if categoria else "Todo el inventario")
                            + (" · incluye agotados" if agotados else " · con existencias"))[:160])
    db.session.add(t)
    db.session.flush()
    db.session.add_all([TomaItem(toma_id=t.id, producto_id=i) for i in ids])
    return t


def _toma_abierta(tid):
    from models import TomaFisica
    t = TomaFisica.query.filter_by(id=tid).with_for_update().first()
    if t is None or t.estado != "abierta":
        raise ErrorNegocio("Esta toma física ya está cerrada.")
    return t


def _toma_propia(usuario, tid):
    t = _toma_abierta(tid)
    if not t.puede_contar(usuario):
        raise ErrorNegocio(f"Esta toma la inició {t.usuario.nombre if t.usuario else 'otro usuario'}: pídele que te habilite para contar.")
    return t


def invitar_a_toma(usuario, tid, usuarios):
    """Quien inició la toma (y solo esa persona) elige qué otros usuarios pueden contar en ella."""
    t = _toma_abierta(tid)
    if t.usuario_id != usuario.id:
        raise ErrorNegocio(f"Solo {t.usuario.nombre if t.usuario else 'quien inició la toma'} puede habilitar a otros usuarios.")
    t.invitados = ",".join(str(u.id) for u in usuarios if u.id != t.usuario_id) or None
    return t


def contar_toma(usuario, tid, item_id, texto):
    """Guarda lo contado de un repuesto con la existencia del sistema en ese momento (vacío = sin contar)."""
    from models import TomaItem
    _toma_propia(usuario, tid)
    it = TomaItem.query.filter_by(id=item_id, toma_id=tid).first()
    if it is None:
        raise ErrorNegocio("Ese repuesto no está en esta toma.")
    if it.ajustado:
        raise ErrorNegocio(f"«{it.producto.nombre}» ya se ajustó en esta toma. Para recontarlo, anula ese ajuste o haz otra toma.")
    texto = str(texto if texto is not None else "").strip().replace(",", ".")
    if not texto:
        it.fisico = it.sistema = it.contado_fecha = it.contado_por_id = None
        return it
    if not re.fullmatch(r"\d{1,6}(\.\d{1,3})?", texto):
        raise ErrorNegocio("Escribe solo la cantidad contada (ej. 5).")
    it.fisico, it.sistema = float(texto), it.producto.stock or 0
    it.contado_fecha, it.contado_por_id = ahora(), usuario.id
    return it


def motivo_toma(usuario, tid, item_id, texto):
    """Guarda el motivo de la novedad (por qué lo contado no cuadra con el sistema). No mueve inventario."""
    from models import TomaItem
    _toma_propia(usuario, tid)
    it = TomaItem.query.filter_by(id=item_id, toma_id=tid).first()
    if it is None:
        raise ErrorNegocio("Ese repuesto no está en esta toma.")
    it.motivo = " ".join(str(texto or "").split())[:255] or None
    return it


def categoria_de_toma(t):
    """Categoría que se está contando, o None si la toma es de todo el inventario."""
    return Categoria.query.filter_by(nombre=(t.alcance or "").rsplit(" · ", 1)[0]).first()


def agregar_a_toma(usuario, tid, producto, pasar_categoria=False):
    """Suma a la toma un repuesto que apareció en el estante y no estaba en la lista. Con «pasar_categoria» el
    repuesto queda además en la categoría que se está contando."""
    from models import TomaItem
    t = _toma_propia(usuario, tid)
    if producto.servicio:
        raise ErrorNegocio("Es un servicio: no maneja inventario.")
    if pasar_categoria:
        cat = categoria_de_toma(t)
        if cat is None:
            raise ErrorNegocio("Esta toma no es de una sola categoría.")
        producto.categoria = cat
    it = TomaItem.query.filter_by(toma_id=tid, producto_id=producto.id).first()
    if it is None:
        it = TomaItem(toma_id=tid, producto_id=producto.id)
        db.session.add(it)
        db.session.flush()
    return it


def nombre_en_toma(usuario, tid, item_id, nombre):
    """Corrige el nombre de un repuesto mientras se cuenta. Devuelve el producto y el nombre que tenía."""
    from models import TomaItem
    _toma_propia(usuario, tid)
    it = TomaItem.query.filter_by(id=item_id, toma_id=tid).first()
    if it is None:
        raise ErrorNegocio("Ese repuesto no está en esta toma.")
    nombre = " ".join(str(nombre or "").split())[:200]
    if len(nombre) < 2:
        raise ErrorNegocio("Escribe el nombre del repuesto.")
    antes, it.producto.nombre = it.producto.nombre, nombre
    return it.producto, antes


def ajustar_toma(usuario, tid, clase):
    """Ajuste de inventario por toma física: «egreso» saca los faltantes e «ingreso» entra los sobrantes, cada uno en
    su documento. Ajusta la diferencia (no pisa la existencia), así lo que se vendió o compró después de contar sigue
    bien. Lo que no se contó no cambia y lo ya ajustado no se repite."""
    t = _toma_abierta(tid)
    if clase not in ("egreso", "ingreso"):
        raise ErrorNegocio("Elige si es egreso por faltantes o ingreso por sobrantes.")
    signo = 1 if clase == "ingreso" else -1
    items = [i for i in t.items if i.fisico is not None and not i.ajustado and i.diferencia * signo > TOL]
    if not items:
        raise ErrorNegocio(f"No hay {'sobrantes' if clase == 'ingreso' else 'faltantes'} por ajustar.")
    a = registrar_ajuste(usuario, f"toma_{clase}", [{"producto_id": i.producto_id, "cantidad": abs(i.diferencia)} for i in items],
                         f"Toma física {t.folio}")
    db.session.flush()
    for i in items:
        i.ajuste_id = a.id
    return a


def terminar_toma(usuario, tid):
    """Cierra la toma. No mueve inventario: los ajustes se hacen antes."""
    t = _toma_abierta(tid)
    t.estado, t.cerrada_fecha, t.cerrada_por_id = "terminada", ahora(), usuario.id
    return t


def verificados_toma(producto_ids=None):
    """{producto: (folio, fecha, id de la toma)} según su último conteo, en una sola consulta. Queda verificado si lo
    contado cuadró o si la diferencia ya se ajustó; con una diferencia pendiente, no. Las tomas descartadas no cuentan."""
    from models import TomaFisica, TomaItem
    q = (db.session.query(TomaItem.producto_id, TomaItem.fisico, TomaItem.sistema, TomaItem.contado_fecha, TomaItem.ajuste_id,
                          Ajuste.anulado, TomaFisica.id, TomaFisica.numero, TomaFisica.fecha)
         .join(TomaFisica, TomaFisica.id == TomaItem.toma_id).outerjoin(Ajuste, Ajuste.id == TomaItem.ajuste_id)
         .filter(TomaItem.fisico.isnot(None), TomaFisica.estado != "descartada"))
    if producto_ids is not None:
        q = q.filter(TomaItem.producto_id.in_(list(producto_ids)))
    ultimo = {}
    for f in q:
        orden = (f.contado_fecha or f.fecha, f.id)
        if f.producto_id not in ultimo or orden > ultimo[f.producto_id][0]:
            ultimo[f.producto_id] = (orden, f)
    return {pid: (f"TF-{f.numero:04d}", f.contado_fecha or f.fecha, f.id) for pid, (_, f) in ultimo.items()
            if abs(f.fisico - (f.sistema or 0)) <= TOL or (f.ajuste_id and not f.anulado)}


def descartar_toma(usuario, tid):
    t = _toma_abierta(tid)
    if any(i.ajustado for i in t.items):
        raise ErrorNegocio("Esta toma ya tiene ajustes de inventario: termínala, o anula primero esos ajustes.")
    t.estado, t.cerrada_fecha, t.cerrada_por_id = "descartada", ahora(), usuario.id
    return t


def anular_ajuste(a, usuario):
    if a.anulado:
        raise ErrorNegocio("Este ajuste ya estaba anulado.")
    prods = bloquear([it.producto_id for it in a.items])
    doc = f"Ajuste A-{a.numero:05d}"
    for it in a.items:
        p = prods[it.producto_id]
        if a.sentido == "entrada":
            if (p.stock or 0) + TOL < it.cantidad:
                raise ErrorNegocio(f"No se puede anular: de «{p.nombre}» ya salieron unidades.")
            p.costo_promedio = round(quitar_de_promedio(p.stock, p.costo_promedio, it.cantidad, it.costo_unitario), 4)
            p.stock -= it.cantidad
            _kardex(p, "anula_ajuste", -it.cantidad, it.costo_unitario, doc, "ajuste", a.id, usuario.id)
        else:
            entrada(p, it.cantidad, it.costo_unitario, "anula_ajuste", doc, "ajuste", a.id, usuario.id)
    a.anulado = True


# ============================================================ tienda online
def crear_pedido(datos, items):
    """Pedido desde la tienda pública. Los precios los pone el servidor (precio detal)."""
    cfg = config()
    errores = []
    nombre = (datos.get("nombre") or "").strip()
    tel = "".join(ch for ch in (datos.get("telefono") or "") if ch.isdigit())
    entrega = datos.get("entrega") if datos.get("entrega") in ("recoger", "domicilio", "envio") else "recoger"
    if len(nombre) < 3:
        errores.append("Escribe tu nombre.")
    if not 10 <= len(tel) <= 13:
        errores.append("Escribe un número de WhatsApp válido (10 dígitos).")
    if entrega != "recoger" and len((datos.get("direccion") or "").strip()) < 5:
        errores.append("Escribe la dirección de entrega.")
    if not isinstance(items, list) or not items:
        errores.append("Tu carrito está vacío.")
    elif len(items) > 60:
        errores.append("Demasiados productos en un solo pedido; escríbenos por WhatsApp.")
    if errores:
        raise ErrorNegocio(errores)
    pedidos = {}
    lineas = {}          # (producto, variante) → cantidad: cada modelo de moto queda como línea aparte
    for it in items:
        try:
            pid, q = int(it["producto_id"]), int(it["cantidad"])
            nv = int(it.get("v") or 0)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ErrorNegocio("Hay un producto inválido en el carrito.")
        if 0 < q <= 500:
            pedidos[pid] = pedidos.get(pid, 0) + q
            lineas[(pid, nv)] = lineas.get((pid, nv), 0) + q
    prods = bloquear(list(pedidos))
    reservado = reservado_por_producto()
    p_items = []
    total = 0.0
    for pid, q in pedidos.items():
        p = prods.get(pid)
        if p is None or not p.activo or not p.en_tienda or not p.precio_detal or p.es_arrastre_codigo:
            raise ErrorNegocio("Uno de los productos ya no está disponible. Actualiza la página.")
        disp = p.disponible(reservado)
        if q > disp + TOL:
            errores.append(f"De «{p.nombre}» solo hay {cant(max(disp, 0))} disponibles.")
            continue
        cods = {n: c for n, _, c in p.variantes()}
        for (lp, nv), lq in lineas.items():
            if lp != pid:
                continue
            modelo = p.modelo_variante(nv)
            nombre_l = f"{p.nombre} · {modelo} (cód. {cods[nv]})" if modelo else p.nombre
            p_items.append(PedidoItem(producto=p, codigo=p.codigo, nombre=nombre_l[:200], cantidad=lq, precio=p.precio_detal))
        total += q * p.precio_detal
    if errores:
        raise ErrorNegocio(errores)
    if not p_items:
        raise ErrorNegocio("Tu carrito está vacío.")
    ped = Pedido(numero=siguiente("sig_pedido"), token=secrets.token_urlsafe(16), nombre=nombre[:140],
                 telefono=tel, documento=(datos.get("documento") or "").strip()[:30] or None,
                 email=(datos.get("email") or "").strip()[:120] or None, entrega=entrega,
                 direccion=(datos.get("direccion") or "").strip()[:200] or None,
                 ciudad=(datos.get("ciudad") or "").strip()[:80] or None,
                 medio_preferido=(datos.get("medio") or "").strip()[:60] or None,
                 nota=(datos.get("nota") or "").strip()[:400] or None, total=round(total), items=p_items)
    db.session.add(ped)
    db.session.flush()
    _ = cfg
    return ped


def pedido_vencido(ped):
    cfg = config()
    if ped.pagado_en_linea:   # ya pagó en línea: la reserva no vence
        return False
    return ped.estado == "pendiente" and ped.fecha < ahora() - timedelta(hours=cfg.reserva_horas or 48)


def guardar_cotizacion(usuario, items, cliente=None, cliente_nombre="", cliente_tel="", lista="detal",
                       descuento=0.0, nota="", vigencia=8):
    from models import CotizacionItem
    limpios = []
    for it in items or []:
        try:
            limpios.append((int(it["producto_id"]), float(it["cantidad"]), round(float(it["precio"]))))
        except (KeyError, TypeError, ValueError):
            raise ErrorNegocio("Hay una línea inválida.")
    if not limpios:
        raise ErrorNegocio("El carrito está vacío.")
    prods = {p.id: p for p in Producto.query.filter(Producto.id.in_([x[0] for x in limpios])).all()}
    c = Cotizacion(numero=siguiente("sig_cotizacion"), cliente=cliente,
                   cliente_nombre=((cliente.nombre if cliente else cliente_nombre) or "").strip()[:140] or None,
                   cliente_tel=((cliente.telefono if cliente else cliente_tel) or "").strip()[:40] or None,
                   lista=lista, descuento=round(max(descuento or 0, 0)), nota=(nota or "").strip()[:300] or None,
                   vigencia_dias=int(vigencia or 8), usuario_id=usuario.id)
    total = 0
    for pid, q, pr in limpios:
        p = prods.get(pid)
        if p is None or q <= 0:
            continue
        c.items.append(CotizacionItem(producto=p, nombre=p.nombre, codigo=p.codigo, cantidad=q, precio=pr))
        total += q * pr
    c.total = max(round(total - c.descuento), 0)
    db.session.add(c)
    db.session.flush()
    return c


__all__ = ["ErrorNegocio", "Cliente"]


# ================================================================ preventa
def registrar_visita(usuario, cliente, resultado, nota="", lat=None, lng=None, pedido=None):
    if resultado not in RESULTADOS_VISITA:
        raise ErrorNegocio("Elige el resultado de la visita.")
    v = Visita(usuario_id=usuario.id, cliente_id=cliente.id, ruta_id=cliente.ruta_id, resultado=resultado,
               nota=(nota or "").strip()[:300] or None, pedido_id=pedido.id if pedido else None,
               lat=lat, lng=lng)
    db.session.add(v)
    return v


def crear_pedido_preventa(usuario, cliente, items, nota="", lat=None, lng=None):
    """Pedido tomado en el local del cliente. El precio sale de la lista del cliente (no lo pone el preventista)."""
    if cliente is None or not cliente.activo:
        raise ErrorNegocio("Elige el cliente.")
    pedidos = {}
    for it in items or []:
        try:
            pid, q = int(it["producto_id"]), float(it["cantidad"])
        except (KeyError, TypeError, ValueError):
            raise ErrorNegocio("Hay una línea inválida en el pedido.")
        if q <= 0:
            raise ErrorNegocio("Las cantidades deben ser mayores a 0.")
        pedidos[pid] = pedidos.get(pid, 0) + q
    if not pedidos:
        raise ErrorNegocio("El pedido está vacío.")
    prods = bloquear(list(pedidos))
    reservado = reservado_por_producto()
    errores, p_items, total = [], [], 0.0
    for pid, q in pedidos.items():
        p = prods.get(pid)
        if p is None or not p.activo:
            raise ErrorNegocio("Uno de los repuestos ya no está disponible.")
        disp = p.disponible(reservado)
        if q > disp + TOL:
            errores.append(f"De «{p.nombre}» solo hay {cant(max(disp, 0))} disponibles.")
            continue
        precio = p.precio(cliente.lista)
        p_items.append(PedidoItem(producto=p, codigo=p.codigo, nombre=p.nombre, cantidad=q, precio=precio))
        total += q * precio
    if errores:
        raise ErrorNegocio(errores)
    ped = Pedido(numero=siguiente("sig_pedido"), token=secrets.token_urlsafe(16), origen="preventa",
                 cliente_id=cliente.id, vendedor_id=usuario.id, lista=cliente.lista, nombre=cliente.nombre[:140],
                 telefono="".join(ch for ch in (cliente.telefono or "") if ch.isdigit())[:20],
                 documento=cliente.documento, entrega="domicilio", direccion=cliente.direccion,
                 ciudad=cliente.barrio, nota=(nota or "").strip()[:400] or None, total=round(total), items=p_items)
    db.session.add(ped)
    db.session.flush()
    registrar_visita(usuario, cliente, "pedido", nota, lat, lng, ped)
    return ped


# ============================================================ caja mayor (tesorería)
def saldos_caja_mayor():
    """{medio_id: {"medio", "entradas", "salidas", "saldo"}} con lo que hay hoy en la caja mayor."""
    from models import MovCajaMayor
    out = {}
    for m in MovCajaMayor.query.filter_by(anulado=False).all():
        d = out.setdefault(m.medio_id, {"medio": m.medio, "entradas": 0.0, "salidas": 0.0})
        d["entradas" if m.tipo == "entrada" else "salidas"] += m.valor
    for d in out.values():
        d["saldo"] = d["entradas"] - d["salidas"]
    return out


def sugerido_traslado(turno, base_meta):
    """Por medio: lo que hay en la caja diaria y lo que se sugiere pasar a la caja mayor.
    Efectivo: lo que pase de la base que se deja (ej. 443.000 − 400.000 = 43.000). Otros medios: todo el neto del turno."""
    r = resumen_turno(turno)
    ef = efectivo()
    filas = [{"medio": ef, "disponible": r["efectivo_esperado"],
              "sugerido": max(round(r["efectivo_esperado"] - (base_meta or 0)), 0)}]
    for d in r["medios"]:
        if d["medio"].id == ef.id:
            continue
        filas.append({"medio": d["medio"], "disponible": round(d["neto"]), "sugerido": max(round(d["neto"]), 0)})
    for m in MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all():
        if all(f["medio"].id != m.id for f in filas):
            filas.append({"medio": m, "disponible": 0, "sugerido": 0})
    return filas


def trasladar_a_caja_mayor(usuario, valores, nota=""):
    """valores: {medio_id: valor}. Sale de la caja diaria (egreso «Traslado a caja mayor») y entra a la caja mayor."""
    from models import MovCajaMayor
    t = turno_abierto()
    if t is None:
        raise ErrorNegocio("No hay caja abierta.")
    hechos = []
    for mid, valor in valores.items():
        valor = round(valor or 0)
        if valor <= 0:
            continue
        medio = db.session.get(MedioPago, int(mid))
        if medio is None:
            continue
        concepto = "Traslado a caja mayor" + (f" · {nota.strip()}" if nota and nota.strip() else "")
        mc = mov_caja("egreso", valor, medio, concepto, "caja_mayor", None, usuario.id, turno=t)
        mm = MovCajaMayor(tipo="entrada", valor=valor, medio=medio, origen="traslado", mov_caja_id=mc.id, turno_id=t.id,
                          concepto=f"Traslado desde la caja #{t.numero}" + (f" · {nota.strip()}" if nota and nota.strip() else ""),
                          usuario_id=usuario.id)
        db.session.add(mm)
        db.session.flush()
        mc.ref_id = mm.id
        hechos.append(mm)
    if not hechos:
        raise ErrorNegocio("Escribe cuánto pasas a la caja mayor en al menos un medio de pago.")
    return hechos


def mov_caja_mayor(usuario, tipo, valor, medio, concepto, categoria=None, a_caja=False, beneficiario="", sin_gmf=False):
    """Entrada o salida manual de la caja mayor. a_caja=True: la salida vuelve a la caja diaria (ej. completar la base)."""
    from models import MovCajaMayor
    valor = round(valor or 0)
    errores = []
    if tipo not in ("entrada", "salida"):
        errores.append("Elige si es entrada o salida.")
    if medio is None:
        errores.append("Elige el medio de pago.")
    if valor <= 0:
        errores.append("El valor debe ser mayor a 0.")
    if not a_caja and len((concepto or "").strip()) < 3:
        errores.append("Escribe el concepto (ej. consignación al banco, pago a Tiger, retiro de socio).")
    if errores:
        raise ErrorNegocio(errores)
    if tipo == "salida":
        saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
        extra = 0 if (a_caja or sin_gmf) else gmf_de(medio, valor)
        if valor + extra > saldo + 0.5:
            raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; no alcanza para sacar {pesos(valor)}"
                               + (f" más el 4x1000 ({pesos(extra)})." if extra else "."))
    mm = MovCajaMayor(tipo=tipo, valor=valor, medio=medio, usuario_id=usuario.id, categoria=(categoria or None) and categoria[:60],
                      origen="devolucion" if a_caja else "manual",
                      concepto=((concepto or "").strip() or ("Devuelto a la caja diaria" if a_caja else ""))[:200])
    if tipo == "salida" and not a_caja:
        mm.numero = siguiente("sig_egreso_mayor")
        mm.beneficiario = (beneficiario or "").strip()[:140] or None
    db.session.add(mm)
    db.session.flush()
    if tipo == "salida" and not a_caja and not sin_gmf:
        cobrar_gmf(usuario, mm)
    if a_caja:
        t = turno_abierto()
        if t is None:
            raise ErrorNegocio("Para devolver plata a la caja diaria tiene que haber una caja abierta.")
        mc = mov_caja("ingreso", valor, medio, f"Desde la caja mayor · {mm.concepto}"[:200], "caja_mayor", mm.id, usuario.id, turno=t)
        mm.mov_caja_id, mm.turno_id = mc.id, t.id
    return mm


def anular_caja_mayor(usuario, mm):
    """Anula un movimiento de la caja mayor; si venía de la caja diaria (traslado o devolución) revierte también ese lado."""
    if mm.anulado:
        return
    if mm.tipo == "entrada":
        saldo = saldos_caja_mayor().get(mm.medio_id, {}).get("saldo", 0)
        if mm.valor > saldo + 0.5:
            raise ErrorNegocio(f"No se puede anular: en la caja mayor ya solo hay {pesos(saldo)} en {mm.medio.nombre}.")
    if mm.origen == "ajuste":
        raise ErrorNegocio("Ese movimiento es un documento de ajuste: anúlalo desde el ajuste.")
    if mm.origen == "dev_venta":
        raise ErrorNegocio("Ese movimiento es el reembolso de una devolución de venta: no se puede anular aquí.")
    if mm.origen == "abono":
        raise ErrorNegocio("Ese movimiento es el abono de un cliente: revérsalo desde la venta (Pagos y abonos).")
    if mm.mov_caja_id:
        anular_mov_caja(mm.mov_caja_id, usuario.id, f"Reverso caja mayor: {mm.concepto}"[:200])
    if mm.origen == "pago_compra" and mm.ref_id:
        c = db.session.get(Compra, mm.ref_id)
        pg = (next((p for p in c.pagos if p.mov_mayor_id == mm.id), None)
              or next((p for p in reversed(c.pagos) if not p.desde_caja and not p.mov_mayor_id and round(p.valor) == round(mm.valor)
                       and p.medio_id == mm.medio_id), None)) if c else None
        if pg is not None:
            c.pagos.remove(pg)
            c.pagado = max((c.pagado or 0) - mm.valor, 0)
    if mm.origen == "gasto" and mm.ref_id:
        g = db.session.get(Gasto, mm.ref_id)
        if g is not None:
            g.anulado = True
    _anular_gmf(mm)
    mm.anulado = True


def partes_gasto_mayor(mm):
    """Categoría y descripción de un gasto pagado desde la caja mayor («Gasto · Categoría: descripción»)."""
    txt = mm.concepto or ""
    if txt.startswith("Gasto · "):
        txt = txt[len("Gasto · "):]
    cat, _, desc = txt.partition(": ")
    return cat.strip(), desc.strip()


def editar_caja_mayor(usuario, mm, valor, medio, concepto="", categoria="", beneficiario=""):
    """Corrige un movimiento de la caja mayor (lo puede hacer cualquier usuario).

    - Entradas y salidas manuales, gastos pagados desde la caja mayor y devoluciones a la caja diaria.
    - Si solo cambian concepto, tipo o quién recibe: se corrige en el mismo movimiento.
    - Si cambian valor o medio: el anterior se anula (con su 4x1000) y se registra el corregido con la misma
      fecha y el mismo número de comprobante.
    Lo demás (ventas, abonos, compras, traslados, ajustes) se corrige en su propio documento."""
    from models import MovCajaMayor, CATEGORIAS_GASTO, Adjunto
    if mm.anulado:
        raise ErrorNegocio("Ese movimiento está anulado.")
    if mm.gmf_de_id:
        raise ErrorNegocio("Ese es el 4x1000 de otra salida: se corrige solo al editar esa salida.")
    donde = {"pago_compra": "Edita el pago desde la compra (Compras → la compra → pagos).",
             "abono": "Edita el abono desde la venta (Pagos y abonos).",
             "traslado": "Es plata que pasó desde la caja diaria: edita la venta o el abono si entró por bancos, "
                         "o anula el traslado y pasa el valor correcto.",
             "ajuste": "Es un documento de ajuste: anúlalo y haz uno nuevo.",
             "dev_venta": "Es el reembolso de una devolución: corrígelo desde la venta."}
    if mm.origen not in ("manual", "gasto", "devolucion"):
        raise ErrorNegocio(donde.get(mm.origen, "Este movimiento no se edita aquí."))
    if medio is None:
        raise ErrorNegocio("Elige el medio.")
    valor = round(valor or 0)
    if valor <= 0:
        raise ErrorNegocio("El valor debe ser mayor a 0. Si no hubo movimiento, usa «Anular».")
    concepto = (concepto or "").strip()
    beneficiario = (beneficiario or "").strip()
    cambia_plata = abs(valor - (mm.valor or 0)) > 0.5 or medio.id != mm.medio_id
    fecha, numero, tipo = mm.fecha, mm.numero, mm.tipo
    tuvo_gmf = MovCajaMayor.query.filter_by(gmf_de_id=mm.id, anulado=False).first() is not None

    if mm.origen == "gasto":
        categoria = (categoria or "").strip()
        if categoria not in CATEGORIAS_GASTO:
            raise ErrorNegocio("Elige la categoría del gasto.")
        if len(concepto) < 3:
            raise ErrorNegocio("Describe el gasto.")
        g = db.session.get(Gasto, mm.ref_id) if mm.ref_id else None
        if not cambia_plata:
            mm.concepto = f"Gasto · {categoria}: {concepto}"[:200]
            mm.beneficiario = beneficiario[:140] or None
            if g is not None:
                g.categoria = categoria
                g.descripcion = (concepto if "(pagado" in concepto else f"{concepto} (pagado desde la caja mayor)")[:200]
            return mm
        anular_caja_mayor(usuario, mm)
        db.session.flush()
        nuevo = pagar_desde_caja_mayor(usuario, "gasto", valor, medio, categoria=categoria, descripcion=concepto,
                                       beneficiario=beneficiario)
        if g is not None and nuevo.ref_id:
            Adjunto.query.filter_by(entidad="gasto", ref_id=g.id).update({"ref_id": nuevo.ref_id})
            ng = db.session.get(Gasto, nuevo.ref_id)
            if ng is not None:
                ng.fecha = g.fecha
    elif mm.origen == "devolucion":
        if not cambia_plata:
            mm.concepto = (concepto or mm.concepto)[:200]
            return mm
        anular_caja_mayor(usuario, mm)
        db.session.flush()
        nuevo = mov_caja_mayor(usuario, "salida", valor, medio, concepto or "Devuelto a la caja diaria", a_caja=True)
    else:   # manual
        if len(concepto) < 3:
            raise ErrorNegocio("Escribe el concepto.")
        cat = (categoria or "").strip()[:60] or None
        if not cambia_plata:
            mm.concepto = concepto[:200]
            mm.categoria = cat
            mm.beneficiario = beneficiario[:140] or None
            return mm
        anular_caja_mayor(usuario, mm)
        db.session.flush()
        nuevo = mov_caja_mayor(usuario, tipo, valor, medio, concepto, cat, beneficiario=beneficiario,
                               sin_gmf=(tipo == "salida" and not tuvo_gmf))
    nuevo.fecha = fecha
    if numero and nuevo.numero:
        nuevo.numero = numero
    return nuevo


# ============================================================ documento de ajuste de caja (AJC)
def crear_ajuste_caja(usuario, caja, tipo, valor, medio, motivo, detalle):
    """Ajuste de la caja diaria o de la caja mayor: entrada (ingreso) o salida (egreso) con su motivo."""
    from models import AjusteCaja, MovCajaMayor, MOTIVOS_AJUSTE_CAJA
    valor = round(valor or 0)
    detalle = (detalle or "").strip()
    errores = []
    if caja not in ("diaria", "mayor"):
        errores.append("Elige qué caja ajustas: la diaria o la caja mayor.")
    if tipo not in ("ingreso", "egreso"):
        errores.append("Elige si el ajuste es una entrada o una salida de dinero.")
    if medio is None:
        errores.append("Elige el medio de pago.")
    if valor <= 0:
        errores.append("El valor debe ser mayor a 0.")
    if motivo not in MOTIVOS_AJUSTE_CAJA:
        errores.append("Elige el motivo del ajuste.")
    if len(detalle) < 5:
        errores.append("Explica el ajuste en el detalle (ej. sobrante del cuadre del lunes, error al digitar un pago).")
    if errores:
        raise ErrorNegocio(errores)
    a = AjusteCaja(numero=siguiente("sig_ajuste_caja"), caja=caja, tipo=tipo, valor=valor, medio=medio,
                   motivo=motivo, detalle=detalle[:300], usuario_id=usuario.id)
    db.session.add(a)
    db.session.flush()
    texto = f"Ajuste {a.folio} · {motivo}: {detalle}"[:200]
    if caja == "diaria":
        t = turno_abierto()
        if t is None:
            raise ErrorNegocio("Para ajustar la caja diaria tiene que haber una caja abierta.")
        mc = mov_caja(tipo, valor, medio, texto, "ajuste", a.id, usuario.id, turno=t)
        a.mov_caja_id, a.turno_id = mc.id, t.id
    else:
        if tipo == "egreso":
            saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
            if valor > saldo + 0.5:
                raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; el ajuste no puede sacar {pesos(valor)}.")
        mm = MovCajaMayor(tipo="entrada" if tipo == "ingreso" else "salida", valor=valor, medio=medio, concepto=texto,
                          origen="ajuste", categoria="Ajuste", usuario_id=usuario.id)
        db.session.add(mm)
        db.session.flush()
        a.mov_mayor_id = mm.id
    return a


def anular_ajuste_caja(usuario, a, motivo):
    from models import MovCajaMayor
    if a.anulado:
        raise ErrorNegocio("Ese ajuste ya está anulado.")
    if len((motivo or "").strip()) < 3:
        raise ErrorNegocio("Escribe por qué anulas el ajuste.")
    if a.mov_caja_id:
        anular_mov_caja(a.mov_caja_id, usuario.id, f"Anulación {a.folio}: {motivo}"[:200])
    if a.mov_mayor_id:
        mm = db.session.get(MovCajaMayor, a.mov_mayor_id)
        if mm and not mm.anulado:
            if mm.tipo == "entrada":
                saldo = saldos_caja_mayor().get(mm.medio_id, {}).get("saldo", 0)
                if mm.valor > saldo + 0.5:
                    raise ErrorNegocio(f"No se puede anular: en la caja mayor ya solo hay {pesos(saldo)} en {mm.medio.nombre}.")
            mm.anulado = True
    a.anulado = True
    a.anulado_por_id = usuario.id
    a.anulado_fecha = ahora()
    a.motivo_anulacion = motivo.strip()[:200]


# ============================================================ pagos desde la caja mayor
def pagar_desde_caja_mayor(usuario, clase, valor, medio, compra=None, categoria=None, descripcion="", beneficiario=""):
    """Egreso por pago desde la caja mayor: a un proveedor (abona a una compra a crédito y baja la cuenta
    por pagar) o un gasto del negocio (queda en Gastos y en los reportes). No toca la caja diaria."""
    from models import MovCajaMayor, CATEGORIAS_GASTO
    valor = round(valor or 0)
    descripcion = (descripcion or "").strip()
    errores = []
    if medio is None:
        errores.append("Elige con qué medio se paga.")
    if valor <= 0:
        errores.append("El valor debe ser mayor a 0.")
    if clase == "proveedor" and compra is None:
        errores.append("Elige la compra que le pagas al proveedor.")
    if clase == "gasto":
        if categoria not in CATEGORIAS_GASTO:
            errores.append("Elige la categoría del gasto.")
        if len(descripcion) < 3:
            errores.append("Describe el gasto (ej. arriendo de diciembre, recibo de luz).")
    if clase not in ("proveedor", "gasto"):
        errores.append("Elige si pagas a un proveedor o un gasto.")
    if errores:
        raise ErrorNegocio(errores)
    saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
    extra = gmf_de(medio, valor)
    if valor + extra > saldo + 0.5:
        raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; no alcanza para pagar {pesos(valor)}"
                           + (f" más el 4x1000 ({pesos(extra)})." if extra else "."))
    if clase == "proveedor":
        pagar_compra(compra, usuario, valor, medio, False)
        prov = compra.proveedor.nombre if compra.proveedor else "proveedor"
        concepto = f"Pago compra C-{compra.numero:05d} · {prov}" + (f" · {descripcion}" if descripcion else "")
        mm = MovCajaMayor(tipo="salida", valor=valor, medio=medio, concepto=concepto[:200], origen="pago_compra",
                          categoria="Pago a proveedor", ref_id=compra.id, usuario_id=usuario.id, beneficiario=prov[:140])
    else:
        g = Gasto(categoria=categoria, descripcion=f"{descripcion} (pagado desde la caja mayor)"[:200], valor=valor,
                  medio_id=medio.id, usuario_id=usuario.id)
        db.session.add(g)
        db.session.flush()
        mm = MovCajaMayor(tipo="salida", valor=valor, medio=medio, concepto=f"Gasto · {categoria}: {descripcion}"[:200],
                          origen="gasto", categoria="Gasto del negocio", ref_id=g.id, usuario_id=usuario.id)
    if beneficiario:
        mm.beneficiario = beneficiario.strip()[:140]
    mm.numero = siguiente("sig_egreso_mayor")
    db.session.add(mm)
    db.session.flush()
    if clase == "proveedor" and compra.pagos:
        compra.pagos[-1].mov_mayor_id = mm.id
    cobrar_gmf(usuario, mm)
    return mm


def fuente_pago_compra(pg, mayor=None):
    """De dónde salió la plata de un pago de compra: «caja» (caja del día), «mayor», «otro» (aporte, socio…)
    o «ninguna» (se registró pero no se descontó de ninguna caja)."""
    from models import MovCajaMayor
    if pg.desde_caja:
        return "caja"
    if pg.concepto or pg.medio_id is None:
        return "otro"
    if pg.mov_mayor_id:
        return "mayor"
    if pg.medio is not None and pg.medio.es_efectivo and not pg.mov_mayor_id:
        # efectivo fuera de las cajas: compras iniciales pagadas por los socios (inversión inicial), no se marcan
        from models import MovCajaMayor as _M
        hay = (any(k[0] == pg.compra_id for k in mayor) if mayor is not None else
               _M.query.filter_by(origen="pago_compra", anulado=False, ref_id=pg.compra_id).first())
        if not hay:
            return "otro"
    if mayor is None:
        mayor = {(mm.ref_id, round(mm.valor), mm.medio_id) for mm in
                 MovCajaMayor.query.filter_by(origen="pago_compra", anulado=False, ref_id=pg.compra_id).all()}
    return "mayor" if (pg.compra_id, round(pg.valor or 0), pg.medio_id) in mayor else "ninguna"


def pago_compra_a_caja_mayor(pg, usuario):
    """Un pago a proveedor que se registró sin descontarlo de ninguna caja (ej. se pagó por BOLD desde la compra):
    se descuenta ahora de la caja mayor en su medio, con su 4x1000. No cambia lo que se le debe al proveedor."""
    from models import MovCajaMayor
    c = pg.compra
    if c.anulada:
        raise ErrorNegocio("La compra está anulada.")
    fuente = fuente_pago_compra(pg)
    if fuente not in ("ninguna", "caja"):
        raise ErrorNegocio("Ese pago ya salió de la caja mayor.")
    medio, valor = pg.medio, round(pg.valor or 0)
    movida = fuente == "caja"
    if movida:
        # la plata no salió del cajón sino de la caja mayor: el pago se reversa en la caja del día (la plata vuelve
        # a contar en el cajón) y se registra como salida de la caja mayor
        anular_mov_caja(pg.mov_caja_id, usuario.id, f"Pago compra C-{c.numero:05d} descontado de la caja mayor")
        pg.desde_caja, pg.mov_caja_id = False, None
        db.session.flush()
    saldo = saldos_caja_mayor().get(medio.id, {}).get("saldo", 0)
    extra = gmf_de(medio, valor)
    if valor + extra > saldo + 0.5:
        raise ErrorNegocio(f"En la caja mayor solo hay {pesos(saldo)} en {medio.nombre}; no alcanza para {pesos(valor)}"
                           + (f" más el 4x1000 ({pesos(extra)})." if extra else "."))
    prov = c.proveedor.nombre if c.proveedor else "proveedor"
    mm = MovCajaMayor(tipo="salida", valor=valor, medio=medio, origen="pago_compra", categoria="Pago a proveedor", ref_id=c.id,
                      concepto=f"Pago compra C-{c.numero:05d} · {prov} (del {pg.fecha:%d/%m/%Y})"[:200], usuario_id=usuario.id,
                      beneficiario=prov[:140])
    if pg.fecha:
        mm.fecha = pg.fecha
    mm.numero = siguiente("sig_egreso_mayor")
    db.session.add(mm)
    db.session.flush()
    pg.mov_mayor_id = mm.id
    cobrar_gmf(usuario, mm)
    return (f"Pago de {pesos(valor)} a {prov} (C-{c.numero:05d}) " + ("descontado de la caja mayor (vuelve a la caja del día)" if movida else "descontado de la caja mayor")
            + f" en {medio.nombre}" + (f" + 4x1000 {pesos(extra)}." if extra else "."))


def gmf_de(medio, valor):
    """4x1000 (u otra tasa por mil) que cobra el banco por sacar `valor` de ese medio."""
    tasa = (getattr(medio, "gmf", 0) or 0) if medio is not None else 0
    return round((valor or 0) * tasa / 1000) if tasa > 0 else 0


def cobrar_gmf(usuario, mm):
    """Registra el 4x1000 de una salida de la caja mayor como gasto «Comisiones bancarias», enlazado a ella."""
    from models import MovCajaMayor
    v = gmf_de(mm.medio, mm.valor)
    if v <= 0 or mm.id is None:
        return None
    ref = mm.folio or (mm.beneficiario or "")
    g = Gasto(categoria="Comisiones bancarias", valor=v, medio_id=mm.medio_id, usuario_id=usuario.id,
              descripcion=f"4x1000 de {pesos(mm.valor)} · {mm.concepto}"[:200])
    db.session.add(g)
    db.session.flush()
    x = MovCajaMayor(tipo="salida", valor=v, medio_id=mm.medio_id, origen="gasto", categoria="Gasto del negocio",
                     concepto=f"4x1000 ({mm.medio.nombre}) de {ref or 'la salida'} · {pesos(mm.valor)}"[:200],
                     ref_id=g.id, usuario_id=usuario.id, beneficiario=mm.medio.nombre[:140], gmf_de_id=mm.id)
    x.numero = siguiente("sig_egreso_mayor")
    db.session.add(x)
    db.session.flush()
    return x


def _anular_gmf(mm):
    from models import MovCajaMayor
    for x in MovCajaMayor.query.filter_by(gmf_de_id=mm.id, anulado=False).all():
        x.anulado = True
        g = db.session.get(Gasto, x.ref_id) if x.ref_id else None
        if g is not None:
            g.anulado = True


def anular_salida_mayor_de_gasto(gasto_id):
    """Cuando se anula un gasto pagado desde la caja mayor, la plata vuelve a la caja mayor."""
    from models import MovCajaMayor
    for mm in MovCajaMayor.query.filter_by(origen="gasto", ref_id=gasto_id, anulado=False).all():
        mm.anulado = True
        _anular_gmf(mm)


def unir_clientes(principal, duplicado):
    """Pasa todo lo del cliente duplicado (ventas, cartera, cotizaciones, pedidos, visitas, recordatorios…)
    al principal y archiva el duplicado."""
    if principal.id == duplicado.id:
        raise ErrorNegocio("Elige otro cliente: no se puede unir consigo mismo.")
    if not principal.activo:
        raise ErrorNegocio("El cliente principal está archivado.")
    movidos = 0
    for tabla in db.metadata.sorted_tables:
        for col in tabla.c:
            if any(fk.column.table.name == "ts_clientes" and fk.column.name == "id" for fk in col.foreign_keys):
                r = db.session.execute(tabla.update().where(col == duplicado.id).values({col.name: principal.id}))
                movidos += r.rowcount or 0
    for campo in ("documento", "telefono", "direccion", "email", "moto", "notas"):
        if hasattr(principal, campo) and not getattr(principal, campo) and getattr(duplicado, campo, None):
            valor = getattr(duplicado, campo)
            if campo == "documento" and Cliente.query.filter(Cliente.documento == valor, Cliente.id != duplicado.id).first():
                continue
            setattr(principal, campo, valor)
    if getattr(duplicado, "documento", None):
        duplicado.documento = None   # libera el documento (puede ser único)
    duplicado.activo = False
    duplicado.nombre = f"{duplicado.nombre} (unido a #{principal.id})"[:140]
    db.session.flush()
    db.session.expire_all()
    return movidos



def marcar_contraentrega(venta, datos, usuario=None):
    """Envío contraentrega: la venta queda a crédito (la transportadora cobra) y se arma la guía con los datos del cliente."""
    datos = datos or {}
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    ciudad = (datos.get("ciudad") or "").strip()[:80]
    direccion = (datos.get("direccion") or "").strip()[:200]
    errores = []
    if not (venta.cliente_nombre or "").strip():
        errores.append("Para la guía de envío falta el nombre del cliente.")
    if not (venta.cliente_tel or (venta.cliente.telefono if venta.cliente else "")):
        errores.append("Para la guía de envío falta el teléfono del cliente.")
    if not ciudad:
        errores.append("Escribe la ciudad de destino del envío.")
    if not direccion:
        errores.append("Escribe la dirección de entrega (o la oficina de la transportadora).")
    if errores:
        raise ErrorNegocio(errores)
    cfg = config()
    venta.contraentrega = True
    if not venta.guia_numero:
        venta.guia_numero = siguiente("sig_guia")
        venta.envio_fecha = ahora()
    venta.envio_ciudad, venta.envio_direccion = ciudad, direccion
    venta.envio_nota = (datos.get("nota") or "").strip()[:200] or None
    venta.envio_mas_envio = bool(datos.get("mas_envio", True))
    venta.guia_transportadora = ((datos.get("transportadora") or "").strip() or cfg.guia_transportadora or "INTERRAPIDISIMO")[:60].upper()
    if "guia_externa" in datos:
        venta.guia_externa = (datos.get("guia_externa") or "").strip()[:60] or None
    if not venta.cliente_tel and venta.cliente and venta.cliente.telefono:
        venta.cliente_tel = venta.cliente.telefono
    c = venta.cliente
    if c is not None:   # se guarda en el cliente para la próxima guía
        c.ciudad = ciudad
        if not c.direccion or datos.get("guardar_direccion", True):
            c.direccion = direccion
    return venta


def descuento_venta(venta, usuario, valor, motivo):
    """Descuento después de vender, solo en ventas a crédito (y contraentrega) que aún deben:
    baja el total y el saldo, y se reparte entre los repuestos para que reportes y devoluciones cuadren."""
    valor = round(valor or 0)
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    if venta.estado != "credito" or venta.saldo <= 0.5:
        raise ErrorNegocio("El descuento después de vender solo se aplica a ventas a crédito o contraentrega con saldo pendiente.")
    if venta.fe_numero:
        raise ErrorNegocio("La venta ya está facturada en la DIAN: el descuento debe hacerse con nota crédito.")
    if valor <= 0:
        raise ErrorNegocio("Escribe el valor del descuento.")
    if valor > venta.saldo + 0.5:
        raise ErrorNegocio(f"El descuento no puede ser mayor que lo que debe ({pesos(venta.saldo)}).")
    if len((motivo or "").strip()) < 3:
        raise ErrorNegocio("Escribe el motivo del descuento (ej. se le respetó el precio de $295.000).")
    lineas = [(it, max((it.neto or 0) - (it.neto_unitario * (it.devuelto or 0)), 0)) for it in venta.items]
    base = sum(x for _, x in lineas)
    if base <= 0:
        raise ErrorNegocio("La venta no tiene repuestos pendientes para aplicar el descuento.")
    repartido = 0
    vivas = [(it, x) for it, x in lineas if x > 0]
    for i, (it, x) in enumerate(vivas):
        parte = valor - repartido if i == len(vivas) - 1 else round(valor * x / base)
        repartido += parte
        it.neto = (it.neto or 0) - parte
        venta.iva = round((venta.iva or 0) - (parte - parte / (1 + (it.iva_pct or 0) / 100)))
    venta.descuento = (venta.descuento or 0) + valor
    venta.total = (venta.total or 0) - valor
    venta.desc_extra = (venta.desc_extra or 0) + valor
    nota = f"{ahora():%d/%m/%Y} {usuario.nombre}: -{pesos(valor)} · {motivo.strip()}"
    venta.desc_extra_motivo = ((venta.desc_extra_motivo + " | ") if venta.desc_extra_motivo else "") + nota
    venta.desc_extra_motivo = venta.desc_extra_motivo[-300:]
    if venta.saldo <= 0.5:
        venta.estado = "pagada"
    return valor


# ============================================================ gastos reportados por WhatsApp (pendientes de aprobar)
def nuevo_gasto_pendiente(usuario, d):
    """Registra un gasto reportado; no mueve plata. Si ya existe (mismo mensaje o mismo comprobante), lo ignora."""
    import hashlib
    from models import GastoPendiente
    texto = (d.get("texto") or "").strip()[:500]
    valor = round(float(d.get("valor") or 0))
    ref = (d.get("referencia") or "").strip()[:60] or None
    fecha = d.get("fecha_reporte")
    if valor <= 0 and not texto:
        raise ErrorNegocio("Escribe al menos el valor o el texto del gasto.")
    tipo = "ingreso" if d.get("tipo") == "ingreso" else "gasto"
    if ref and GastoPendiente.query.filter_by(referencia=ref).first():
        return None, "repetido"
    if tipo == "ingreso" and ref and PagoVenta.query.filter(PagoVenta.anulado.is_(False), PagoVenta.referencia.ilike(ref)).first():
        return None, "repetido"   # ese comprobante ya está registrado como pago de una venta
    base = f"{tipo if tipo != 'gasto' else ''}{fecha or ''}|{(d.get('reportado_por') or '').strip().lower()}|{texto.lower()}|{valor}|{ref or ''}"
    clave = hashlib.sha1(base.encode()).hexdigest()
    if GastoPendiente.query.filter_by(clave=clave).first():
        return None, "repetido"
    g = GastoPendiente(fecha_reporte=fecha, reportado_por=(d.get("reportado_por") or "").strip()[:80] or None, texto=texto,
                       valor=valor, beneficiario=(d.get("beneficiario") or "").strip()[:140] or None,
                       medio_txt=(d.get("medio_txt") or "").strip()[:60] or None, referencia=ref,
                       origen=(d.get("origen") or "whatsapp")[:20], clave=clave, creado_por_id=usuario.id, tipo=tipo)
    db.session.add(g)
    db.session.flush()
    return g, "nuevo"


def adjuntar(entidad, ref_id, datos, mime, nombre):
    from models import Adjunto
    a = Adjunto(entidad=entidad, ref_id=ref_id, datos=datos, mime=mime, nombre=(nombre or "comprobante")[:160])
    db.session.add(a)
    db.session.flush()
    return a


def _pasar_adjunto(gp, destino, obj):
    """Al aprobar, el comprobante del pendiente queda como soporte del registro que se creó."""
    from models import Adjunto, InversionSoporte
    todos = Adjunto.query.filter_by(entidad="pendiente", ref_id=gp.id).order_by(Adjunto.id).all()
    if not todos or obj is None:
        return
    for i, a in enumerate(todos):
        if destino == "pago_compra":
            if i == 0:
                obj.soporte, obj.soporte_mime, obj.soporte_nombre = a.datos, a.mime, a.nombre
        elif destino == "inversion":
            obj.soportes.append(InversionSoporte(nombre=a.nombre or "comprobante.jpg", mime=a.mime, datos=a.datos))
        else:   # gasto | abono
            adjuntar(destino, obj.id, a.datos, a.mime, a.nombre)


def posibles_duplicados_ingreso(gp, dias=3):
    """Pagos ya registrados que pueden ser el mismo que reportaron: mismo comprobante, o mismo valor por esos días."""
    from datetime import timedelta
    from models import GastoPendiente
    out = []
    ref = (gp.referencia or "").strip()
    cuando = gp.fecha_reporte or gp.creado
    q = PagoVenta.query.filter(PagoVenta.anulado.is_(False))
    if ref:
        for p in q.filter(PagoVenta.referencia.ilike(f"%{ref}%")).limit(5):
            out.append(("mismo comprobante", p))
    if gp.valor and cuando:
        for p in q.filter(PagoVenta.valor == gp.valor, PagoVenta.fecha >= cuando - timedelta(days=dias),
                          PagoVenta.fecha <= cuando + timedelta(days=dias)).limit(5):
            if all(p is not x for _, x in out):
                out.append(("mismo valor esos días", p))
    otros = GastoPendiente.query.filter(GastoPendiente.id != gp.id, GastoPendiente.tipo == "ingreso",
                                        GastoPendiente.estado != "rechazado", GastoPendiente.valor == gp.valor)
    for o in otros.limit(10):
        oc = o.fecha_reporte or o.creado
        if cuando and oc and abs((oc - cuando).total_seconds()) <= dias * 86400:
            out.append(("otro reporte igual", o))
    return out


def posibles_duplicados_gasto(gp, dias=3):
    """Lo que ya se registró a mano y puede ser el mismo gasto que reportaron (mismo valor esos días):
    gastos, salidas y pagos desde la caja mayor, pagos a proveedores, caja menor, inversión inicial y otros reportes."""
    from datetime import timedelta, datetime as _dt
    from models import GastoPendiente, MovCajaMayor, Inversion
    from flask import url_for
    out = []
    v = round(gp.valor or 0)
    cuando = gp.fecha_reporte or gp.creado
    if v <= 0 or not cuando:
        return out
    a, b = cuando - timedelta(days=dias), cuando + timedelta(days=dias)
    for g in Gasto.query.filter(Gasto.anulado.is_(False), Gasto.valor == v, Gasto.fecha >= a, Gasto.fecha <= b).limit(5):
        out.append(("gasto registrado", f"{g.categoria} · {g.descripcion[:80]} · {pesos(g.valor)} · {g.fecha:%d/%m %I:%M %p}", url_for("gastos")))
    for m in MovCajaMayor.query.filter(MovCajaMayor.anulado.is_(False), MovCajaMayor.tipo == "salida", MovCajaMayor.valor == v,
                                       MovCajaMayor.origen.in_(("manual", "pago_compra")), MovCajaMayor.fecha >= a,
                                       MovCajaMayor.fecha <= b).limit(5):
        out.append(("salida de la caja mayor", f"{m.folio + ' · ' if m.folio else ''}{m.concepto[:80]} · {m.medio.nombre} · {m.fecha:%d/%m %I:%M %p}", url_for("caja_mayor")))
    for p in PagoCompra.query.filter(PagoCompra.valor == v, PagoCompra.fecha >= a, PagoCompra.fecha <= b).limit(5):
        c = db.session.get(Compra, p.compra_id)
        if c is not None and not any(x[0] == "salida de la caja mayor" and f"C-{c.numero:05d}" in x[1] for x in out):
            out.append(("pago a proveedor", f"C-{c.numero:05d} · {c.proveedor.nombre if c.proveedor else ''} · {pesos(p.valor)} · {p.fecha:%d/%m}",
                        url_for("compra_detalle", cid=c.id)))
    for m in MovCaja.query.filter(MovCaja.anulado.is_(False), MovCaja.tipo == "egreso", MovCaja.valor == v,
                                  MovCaja.origen.notin_(("caja_mayor",)), MovCaja.fecha >= a, MovCaja.fecha <= b).limit(5):
        if not any(m.concepto[:30] in x[1] for x in out):
            out.append(("salida de la caja del día", f"{m.concepto[:80]} · {m.medio.nombre} · {m.fecha:%d/%m %I:%M %p}", url_for("caja")))
    for i in Inversion.query.filter(Inversion.anulado.is_(False), Inversion.valor == v, Inversion.fecha >= a.date(),
                                    Inversion.fecha <= b.date()).limit(5):
        out.append(("inversión inicial", f"{i.concepto[:80]} · {pesos(i.valor)} · {i.fecha:%d/%m}", url_for("inversion")))
    for o in GastoPendiente.query.filter(GastoPendiente.id != gp.id, GastoPendiente.tipo != "ingreso",
                                         GastoPendiente.estado != "rechazado", GastoPendiente.valor == v).limit(10):
        oc = o.fecha_reporte or o.creado
        if oc and abs((oc - cuando).total_seconds()) <= dias * 86400:
            out.append(("otro reporte igual", f"{o.reportado_por or '—'} · {(o.texto or '')[:70]} · {oc:%d/%m %I:%M %p} ({o.estado})", None))
    return out


def abono_directo_caja_mayor(venta, usuario, valor, medio, referencia=""):
    """Abono recibido por bancos (Nequi, BOLD, transferencia) cuando no hay caja abierta (domingo, festivo…):
    entra de una vez a la caja mayor, sin pasar por la caja diaria."""
    from models import MovCajaMayor
    if medio.es_efectivo:
        raise ErrorNegocio("Un abono en efectivo entra al cajón: abre la caja para registrarlo.")
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    valor = round(valor)
    if valor <= 0:
        raise ErrorNegocio("El abono debe ser mayor a 0.")
    if valor > venta.saldo + 0.5:
        raise ErrorNegocio(f"El abono supera el saldo ({pesos(venta.saldo)}).")
    pg = PagoVenta(venta_id=venta.id, tipo="abono", medio=medio, valor=valor,
                   referencia=(referencia or "").strip()[:80] or None, turno_id=None, usuario_id=usuario.id)
    db.session.add(pg)
    db.session.flush()
    db.session.add(MovCajaMayor(tipo="entrada", valor=valor, medio=medio, origen="abono", categoria="directo", ref_id=pg.id,
                                usuario_id=usuario.id,
                                concepto=f"Abono {venta.folio} · {venta.cliente_nombre or ''} (recibido por {medio.nombre}, sin caja abierta)"[:200]))
    venta.pagado = (venta.pagado or 0) + valor
    if venta.saldo <= 0:
        venta.estado = "pagada"
    return pg


def reportar_pago_por_verificar(venta, usuario, valor, medio, referencia="", pago=None):
    """La transportadora dice que pagó una contraentrega por BOLD/transferencia: queda en «Por aprobar» hasta que
    alguien verifique en la app del banco que la plata llegó. No mueve plata todavía."""
    from models import GastoPendiente
    if venta is None or venta.anulada:
        raise ErrorNegocio("La venta no existe o está anulada.")
    if medio is None:
        raise ErrorNegocio("Elige por dónde pagó la transportadora.")
    if medio.es_efectivo:
        raise ErrorNegocio("El efectivo no se verifica en el banco: regístralo directo.")
    valor = round(pago.valor if pago is not None else (valor or 0))
    if valor <= 0:
        raise ErrorNegocio("Escribe el valor que pagó la transportadora.")
    if pago is None and valor > (venta.saldo or 0) + 0.5:
        raise ErrorNegocio(f"El valor supera lo que debe ({pesos(venta.saldo)}).")
    ya = GastoPendiente.query.filter_by(estado="pendiente", tipo="ingreso", venta_id=venta.id).first()
    if ya is not None:
        raise ErrorNegocio(f"{venta.folio} ya tiene un pago de {pesos(ya.valor)} esperando verificación en «Por aprobar».")
    guia = venta.guia_folio if getattr(venta, "guia_folio", None) else ""
    gp = GastoPendiente(tipo="ingreso", origen="contraentrega", valor=valor, medio_txt=medio.nombre[:60], medio_id=medio.id,
                        referencia=(referencia or "").strip()[:60] or None, venta_id=venta.id, pago_id=pago.id if pago else None,
                        reportado_por=usuario.nombre[:80], creado_por_id=usuario.id, fecha_reporte=ahora(),
                        beneficiario=(venta.cliente_nombre or "")[:140] or None,
                        texto=(f"Contraentrega {venta.folio}" + (f" · guía {guia}" if guia else "")
                               + f": la transportadora pagó {pesos(valor)} por {medio.nombre}. Verifica en {medio.nombre} que llegó.")[:500])
    db.session.add(gp)
    return gp


def aprobar_ingreso_pendiente(gp, usuario, venta, valor, medio, referencia=""):
    """Convierte un pago de cliente reportado en un abono real a la venta a crédito que corresponde."""
    if gp.estado != "pendiente":
        raise ErrorNegocio("Ese pago ya fue revisado.")
    if gp.pago_id:   # contraentrega cobrada con el medio «Crédito contraentrega»: verificado, pasa al medio real
        pg = db.session.get(PagoVenta, gp.pago_id)
        if pg is None or pg.anulado:
            raise ErrorNegocio("Ese pago ya no existe o fue reversado. Rechaza este pendiente.")
        if medio is None:
            raise ErrorNegocio("Elige el medio por el que llegó la plata.")
        if "contraentrega" not in (pg.medio.nombre or "").lower():
            raise ErrorNegocio(f"Ese pago ya está en {pg.medio.nombre}. Rechaza este pendiente como repetido.")
        cambiar_medio_pago_venta(pg, usuario, medio)
        if referencia:
            pg.referencia = (referencia or "").strip()[:80]
        res = f"Contraentrega {pg.venta.folio} verificada: {pesos(pg.valor)} pasó de contraentrega a {medio.nombre} en la caja mayor"
        gp.estado, gp.revisado_por_id, gp.revisado_fecha, gp.resultado = "aprobado", usuario.id, ahora(), res[:300]
        return res
    errores = []
    valor = round(valor or 0)
    if venta is None:
        errores.append("Elige la venta (cartera) a la que se abona.")
    if medio is None:
        errores.append("Elige el medio por el que entró la plata.")
    if valor <= 0:
        errores.append("Escribe el valor.")
    ref = (referencia or gp.referencia or "").strip()[:80]
    if ref and PagoVenta.query.filter(PagoVenta.anulado.is_(False), PagoVenta.referencia.ilike(ref)).first():
        errores.append(f"El comprobante {ref} ya está registrado en otra venta: es un pago repetido. Recházalo como duplicado.")
    if errores:
        raise ErrorNegocio(*errores)
    if turno_abierto():
        registrar_abono(venta, usuario, valor, medio, ref)
        pg = PagoVenta.query.filter_by(venta_id=venta.id, tipo="abono").order_by(PagoVenta.id.desc()).first()
        donde = "en la caja del día" if medio.es_efectivo else "directo a la caja mayor"
    else:
        pg = abono_directo_caja_mayor(venta, usuario, valor, medio, ref)
        donde = "directo a la caja mayor (no había caja abierta)"
    _pasar_adjunto(gp, "abono", pg)
    res = f"Abono a {venta.folio} · {venta.cliente_nombre or 'cliente'} por {pesos(valor)} en {medio.nombre}, {donde}; saldo {pesos(venta.saldo)}"
    gp.estado, gp.revisado_por_id, gp.revisado_fecha, gp.resultado = "aprobado", usuario.id, ahora(), res[:300]
    return res


def aprobar_gasto_pendiente(gp, usuario, clase, valor, medio, fuente, categoria=None, descripcion="", compra=None,
                            categoria_inv=None, socio=None, conjunto=None):
    """Convierte el pendiente en un gasto real, en un pago a una compra de proveedor o en un aporte inicial
    (registro de la pestaña Inversión inicial, que no mueve ninguna caja).
    fuente: «caja» (caja del día), «mayor» (caja mayor) o «ninguna» (lo pagó alguien de su bolsillo / ya salió por fuera)."""
    from models import CATEGORIAS_GASTO, CATEGORIAS_INVERSION, Inversion, nombre_conjunto
    if clase == "inversion":
        fuente = "ninguna"
    if gp.estado != "pendiente":
        raise ErrorNegocio("Ese gasto ya fue revisado.")
    valor = round(valor or 0)
    descripcion = (descripcion or "").strip()
    errores = []
    if valor <= 0:
        errores.append("Escribe el valor.")
    if medio is None:
        errores.append("Elige el medio con que se pagó.")
    if fuente not in ("caja", "mayor", "ninguna"):
        errores.append("Elige de dónde salió la plata.")
    if clase == "gasto":
        if categoria not in CATEGORIAS_GASTO:
            errores.append("Elige la categoría del gasto.")
        if len(descripcion) < 3:
            errores.append("Escribe la descripción del gasto.")
    elif clase == "proveedor":
        if compra is None:
            errores.append("Elige la compra del proveedor a la que corresponde el pago.")
    elif clase == "inversion":
        if categoria_inv not in CATEGORIAS_INVERSION:
            errores.append("Elige la categoría de la inversión inicial.")
        if len(descripcion) < 3:
            errores.append("Escribe el concepto del aporte inicial.")
    else:
        errores.append("Elige si es un gasto, un pago a proveedor o un aporte inicial.")
    if errores:
        raise ErrorNegocio(errores)
    donde = {"caja": "de la caja del día", "mayor": "de la caja mayor", "ninguna": "sin salir de las cajas"}[fuente]
    if clase == "inversion":
        nota = " · ".join(x for x in ["Aprobado desde Gastos por aprobar", gp.reportado_por and f"reportó {gp.reportado_por}",
                                       gp.referencia and f"ref. {gp.referencia}"] if x)
        inv = Inversion(fecha=(gp.fecha_reporte or ahora()).date(), concepto=descripcion[:200], categoria=categoria_inv,
                        tipo=CATEGORIAS_INVERSION[categoria_inv], valor=valor, socio_id=socio.id if socio else None,
                        proveedor=(gp.beneficiario or "")[:120] or None, medio=medio.nombre[:60], nota=nota[:300],
                        usuario_id=usuario.id, conjunto=nombre_conjunto(conjunto))
        db.session.add(inv)
        db.session.flush()
        _pasar_adjunto(gp, "inversion", inv)
        quien = f"pagado por {socio.nombre}" if socio else "del fondo común"
        parte = f" · parte de «{inv.conjunto}»" if inv.conjunto else ""
        res = f"Aporte inicial «{descripcion}» por {pesos(valor)} en {medio.nombre}, {quien} (Inversión inicial · {categoria_inv}{parte})"
        gp.estado, gp.revisado_por_id, gp.revisado_fecha, gp.resultado = "aprobado", usuario.id, ahora(), res[:300]
        return res
    if clase == "gasto":
        if fuente == "mayor":
            mm = pagar_desde_caja_mayor(usuario, "gasto", valor, medio, categoria=categoria, descripcion=descripcion,
                                        beneficiario=gp.beneficiario or "")
            _pasar_adjunto(gp, "gasto", db.session.get(Gasto, mm.ref_id))
            res = f"Gasto «{descripcion}» por {pesos(valor)} en {medio.nombre} {donde} ({mm.folio})"
        else:
            g = Gasto(categoria=categoria, descripcion=descripcion[:200], valor=valor, medio=medio, usuario_id=usuario.id,
                      fecha=gp.fecha_reporte or ahora())
            db.session.add(g)
            db.session.flush()
            if fuente == "caja":
                g.mov_caja_id = mov_caja("egreso", valor, medio, f"Gasto: {descripcion[:150]}", "gasto", g.id, usuario.id).id
            _pasar_adjunto(gp, "gasto", g)
            res = f"Gasto «{descripcion}» por {pesos(valor)} en {medio.nombre} {donde}"
    else:
        if fuente == "mayor":
            pagar_desde_caja_mayor(usuario, "proveedor", valor, medio, compra=compra, descripcion=descripcion,
                                   beneficiario=gp.beneficiario or "")
        else:
            pagar_compra(compra, usuario, valor, medio, fuente == "caja")
        _pasar_adjunto(gp, "pago_compra", compra.pagos[-1] if compra.pagos else None)
        prov = compra.proveedor.nombre if compra.proveedor else "proveedor"
        res = f"Pago a {prov} · compra C-{compra.numero:05d} por {pesos(valor)} en {medio.nombre} {donde}"
    gp.estado, gp.revisado_por_id, gp.revisado_fecha, gp.resultado = "aprobado", usuario.id, ahora(), res[:300]
    return res


def contraentrega_no_recibida(venta, usuario, motivo, flete=None, pago="pendiente", medio=None):
    """El cliente no recibió el envío contraentrega: los repuestos vuelven al inventario, la deuda queda en cero
    y el flete (ida y devuelta, varía por ciudad y peso) lo asume Moto Speed como gasto.
    pago: «caja» o «mayor» (ya se pagó de ahí), «pendiente» (queda en Por aprobar hasta que se pague) o «sin_costo»."""
    from models import CAT_FLETE_DEV, GastoPendiente
    if not venta.contraentrega:
        raise ErrorNegocio("Esta venta no es contraentrega.")
    if venta.anulada:
        raise ErrorNegocio("La venta está anulada.")
    if venta.ce_rechazada:
        raise ErrorNegocio("Esta contraentrega ya se marcó como no recibida.")
    if (venta.pagado or 0) > 0.5:
        raise ErrorNegocio(f"El cliente ya pagó {pesos(venta.pagado)} de esta venta: usa una devolución normal.")
    motivo = (motivo or "").strip()
    errores = []
    if len(motivo) < 3:
        errores.append("Escribe por qué no la recibió (ej. no contestó, dijo que ya no la necesitaba).")
    flete = round(flete) if flete else 0
    if pago not in ("caja", "mayor", "pendiente", "sin_costo"):
        errores.append("Elige cómo se paga el flete.")
    if pago in ("caja", "mayor"):
        if flete <= 0:
            errores.append("Escribe cuánto cobró la transportadora por el flete.")
        if medio is None:
            errores.append("Elige el medio con que se pagó el flete.")
    if errores:
        raise ErrorNegocio(errores)
    cantidades = {it.id: it.cantidad - (it.devuelto or 0) for it in venta.items if it.cantidad - (it.devuelto or 0) > TOL}
    if cantidades:
        devolver(venta, usuario, cantidades, medio or efectivo(), f"Contraentrega no recibida: {motivo}", modo="saldo")
    transp = venta.guia_transportadora or config().guia_transportadora or "Transportadora"
    desc = f"Flete devolución contraentrega {venta.folio} · {venta.cliente_nombre or ''} · {venta.envio_ciudad or ''} ({transp})"[:200]
    res = f"{venta.folio}: mercancía de vuelta al inventario y deuda en $ 0."
    if pago == "mayor":
        mm = pagar_desde_caja_mayor(usuario, "gasto", flete, medio, categoria=CAT_FLETE_DEV, descripcion=desc, beneficiario=transp)
        res += f" Flete {pesos(flete)} pagado de la caja mayor ({mm.folio})."
    elif pago == "caja":
        g = Gasto(categoria=CAT_FLETE_DEV, descripcion=desc, valor=flete, medio=medio, usuario_id=usuario.id)
        db.session.add(g)
        db.session.flush()
        g.mov_caja_id = mov_caja("egreso", flete, medio, f"Gasto: {desc[:150]}", "gasto", g.id, usuario.id).id
        res += f" Flete {pesos(flete)} pagado de la caja del día."
    elif pago == "pendiente":
        gp, _ = nuevo_gasto_pendiente(usuario, {"tipo": "gasto", "valor": flete, "reportado_por": usuario.nombre,
                                                 "beneficiario": transp, "fecha_reporte": ahora(), "origen": "contraentrega",
                                                 "texto": desc + (" · falta el valor: complétalo al aprobar" if not flete else "")})
        res += (f" Flete {pesos(flete)}" if flete else " Flete") + " quedó en Por aprobar hasta que se pague."
    venta.ce_rechazada, venta.ce_rechazo_fecha, venta.ce_rechazo_motivo = True, ahora(), motivo[:200]
    venta.ce_flete = flete or None
    return res


def rechazar_gasto_pendiente(gp, usuario, motivo):
    if gp.estado != "pendiente":
        raise ErrorNegocio("Ese gasto ya fue revisado.")
    if len((motivo or "").strip()) < 3:
        raise ErrorNegocio("Escribe por qué se rechaza (ej. repetido, no es un gasto).")
    gp.estado, gp.revisado_por_id, gp.revisado_fecha = "rechazado", usuario.id, ahora()
    gp.resultado = f"Rechazado: {motivo.strip()}"[:300]


def pagar_mecanico(usuario, ids, fuente, nota="", comision=0):
    """Le paga al mecánico la mano de obra recaudada (siempre en efectivo): desde la caja del día o la caja mayor.
    La comisión por transacción (cobros por BOLD) se le descuenta del efectivo y queda en la cuenta «Comisiones
    mecánico»; no mueve BOLD ni es gasto."""
    from models import ManoObra, PagoMecanico
    manos = ManoObra.query.filter(ManoObra.id.in_(ids or [0]), ManoObra.pagado.is_(False), ManoObra.anulado.is_(False)).all()
    if not manos:
        raise ErrorNegocio("Elige al menos una mano de obra pendiente por pagar.")
    total = round(sum(m.valor for m in manos))
    comision = round(comision or 0)
    if comision < 0 or comision >= total:
        raise ErrorNegocio("La comisión debe ser menor que la mano de obra que vas a pagar.")
    recaudado, total = total, total - comision
    nombre = (config().mecanico_nombre or "mecánico").strip()
    pg = PagoMecanico(valor=total, comision=comision, fuente="mayor" if fuente == "mayor" else "caja", usuario_id=usuario.id,
                      nota=(nota or "").strip()[:200] or None)
    db.session.add(pg)
    db.session.flush()
    folios = ", ".join(sorted({m.venta.folio for m in manos if m.venta}))[:120]
    concepto = f"Pago mano de obra a {nombre} ({len(manos)} servicio(s): {folios})"
    if comision:
        concepto += f" · cobrado ${recaudado:,} − comisión ${comision:,}".replace(",", ".")
        concepto = concepto[:200]
    if pg.fuente == "caja":
        mc = mov_caja("egreso", total, efectivo(), concepto, "mecanico", pg.id, usuario.id)
        pg.mov_caja_id = mc.id
    else:
        mm = mov_caja_mayor(usuario, "salida", total, efectivo(), concepto, categoria="Pago al mecánico", beneficiario=nombre, sin_gmf=True)
        pg.mov_mayor_id = mm.id
    for m in manos:
        m.pagado, m.pago_id = True, pg.id
    return pg


def descartar_mano_obra(m, motivo):
    """Saca una mano de obra de «por pagar» sin mover plata (ya se pagó por otro lado o no se debe). La venta deja
    de mostrarla; lo que entró a la caja o a BOLD se queda. El registro no se borra: queda anulado."""
    if m.anulado or m.pagado:
        raise ErrorNegocio("Esa mano de obra ya no está por pagar.")
    if len((motivo or "").strip()) < 3:
        raise ErrorNegocio("Escribe por qué se elimina (ej. ya se pagó por caja menor).")
    m.anulado = True
    if m.venta:
        m.venta.mano_obra = max(round((m.venta.mano_obra or 0) - m.valor), 0)


def anular_pago_mecanico(usuario, pg):
    if pg.anulado:
        raise ErrorNegocio("Ese pago ya estaba anulado.")
    if pg.mov_caja_id:
        anular_mov_caja(pg.mov_caja_id, usuario.id, "Anulación pago al mecánico")
    if pg.mov_mayor_id:
        from models import MovCajaMayor
        mm = db.session.get(MovCajaMayor, pg.mov_mayor_id)
        if mm and not mm.anulado:
            anular_caja_mayor(usuario, mm)
    for m in pg.items:
        m.pagado, m.pago_id = False, None
    pg.anulado = True


# ---------------------------------------------------------------- cambiar la fecha de un documento
# Solo cambia la fecha (la que usan listas y reportes). La plata se queda en la caja donde entró o salió
# (turno_id no se toca) y el kardex conserva el momento real en que se movió el inventario.
def cambiar_fecha(tipo, obj_id, dia):
    """Cambia el día de un documento y de sus movimientos de plata, conservando la hora. Devuelve un texto."""
    from datetime import datetime, date
    from models import (MovCaja, MovCajaMayor, PagoVenta, PagoCompra, PagoMecanico, ManoObra, Gasto, Venta,
                        Cotizacion, Pedido)
    if not isinstance(dia, date) or dia.year < 2020:
        raise ErrorNegocio("Escribe una fecha válida.")
    if dia > ahora().date():
        raise ErrorNegocio("La fecha no puede ser posterior a hoy.")

    def poner(o, campo="fecha"):
        if o is not None and getattr(o, campo) is not None:
            setattr(o, campo, datetime.combine(dia, getattr(o, campo).time()))

    def caja(mc_id):
        mc = db.session.get(MovCaja, mc_id) if mc_id else None
        if mc is None:
            return
        poner(mc)
        # lo que entró por bancos pasó de una vez a la caja mayor: esas dos líneas van con la misma fecha
        for mm in MovCajaMayor.query.filter_by(categoria="directo", ref_id=mc.id).all():
            poner(mm)
            poner(db.session.get(MovCaja, mm.mov_caja_id) if mm.mov_caja_id else None)

    def mayor(mm):
        if mm is None:
            return
        poner(mm)
        if mm.mov_caja_id:
            poner(db.session.get(MovCaja, mm.mov_caja_id))
        for x in MovCajaMayor.query.filter_by(gmf_de_id=mm.id).all():   # el 4x1000 de esa salida
            poner(x)
            poner(db.session.get(Gasto, x.ref_id) if x.ref_id else None)

    def gasto(g):
        poner(g)
        caja(g.mov_caja_id)
        for mm in MovCajaMayor.query.filter_by(origen="gasto", ref_id=g.id).all():
            mayor(mm)

    def pago_compra(p):
        previo = p.fecha.date()
        caja(p.mov_caja_id)
        if p.mov_mayor_id:
            mayor(db.session.get(MovCajaMayor, p.mov_mayor_id))
        else:   # pagos antiguos sin enlace directo
            for mm in MovCajaMayor.query.filter_by(origen="pago_compra", ref_id=p.compra_id, medio_id=p.medio_id).all():
                if round(mm.valor) == round(p.valor) and mm.fecha.date() == previo:
                    mayor(mm)
                    break
        poner(p)

    def pago_venta(p):
        poner(p)
        caja(p.mov_caja_id)

    modelos = {"venta": Venta, "guia": Venta, "abono": PagoVenta, "gasto": Gasto, "egreso": MovCaja,
               "mayor": MovCajaMayor, "pago_compra": PagoCompra, "cotizacion": Cotizacion, "pedido": Pedido}
    if tipo not in modelos:
        raise ErrorNegocio("Ese documento no permite cambiar la fecha.")
    o = db.session.get(modelos[tipo], obj_id)
    if o is None:
        raise ErrorNegocio("Ese documento ya no existe.")
    if getattr(o, "anulado", False) or getattr(o, "anulada", False):
        raise ErrorNegocio("Está anulado: no se le cambia la fecha.")

    if tipo == "venta":
        previo = o.fecha.date()
        for p in o.pagos:   # lo que se cobró al vender; los abonos tienen su propia fecha
            if p.tipo == "contado" and not p.anulado and p.fecha.date() == previo:
                pago_venta(p)
        for mo in ManoObra.query.filter_by(venta_id=o.id, anulado=False).all():
            if mo.fecha.date() == previo:
                poner(mo)
                for x in (mo.movs or "").split(","):
                    if x.strip().isdigit():
                        caja(int(x))
        if o.vence:
            o.vence = o.vence + (dia - previo)
        if o.envio_fecha and o.envio_fecha.date() == previo:
            poner(o, "envio_fecha")
        poner(o)
        return f"venta {o.folio}"
    if tipo == "guia":
        if not o.contraentrega:
            raise ErrorNegocio("Esta venta no tiene guía de envío.")
        if o.envio_fecha is None:
            o.envio_fecha = o.fecha
        poner(o, "envio_fecha")
        return f"guía {o.guia_folio}"
    if tipo == "abono":
        pago_venta(o)
        return "pago de venta"
    if tipo == "gasto":
        gasto(o)
        return f"gasto «{o.descripcion}»"
    if tipo == "pago_compra":
        pago_compra(o)
        return "pago a proveedor"
    if tipo == "egreso":
        g = Gasto.query.filter_by(mov_caja_id=o.id).first()
        p = PagoCompra.query.filter_by(mov_caja_id=o.id).first()
        if g is not None:
            gasto(g)
        elif p is not None:
            pago_compra(p)
        else:
            caja(o.id)
            poner(PagoMecanico.query.filter_by(mov_caja_id=o.id).first())
            for mm in MovCajaMayor.query.filter_by(mov_caja_id=o.id).all():
                mayor(mm)
        return f"salida de caja «{o.concepto}»"
    if tipo in ("cotizacion", "pedido"):   # no mueven plata
        poner(o)
        return f"{'cotización' if tipo == 'cotizacion' else 'pedido'} {o.folio}"
    # caja mayor
    concepto = o.concepto
    g = db.session.get(Gasto, o.ref_id) if o.origen == "gasto" and o.ref_id and not o.gmf_de_id else None
    p = PagoCompra.query.filter_by(mov_mayor_id=o.id).first()
    if p is None and o.origen == "pago_compra":
        p = next((x for x in PagoCompra.query.filter_by(compra_id=o.ref_id, medio_id=o.medio_id).all()
                  if round(x.valor) == round(o.valor) and x.fecha.date() == o.fecha.date()), None)
    if g is not None:
        gasto(g)
    elif p is not None:
        pago_compra(p)
    elif o.categoria == "directo" and o.ref_id:
        caja(o.ref_id)
        poner(PagoVenta.query.filter_by(mov_caja_id=o.ref_id).first())
    else:
        mayor(o)
        poner(PagoMecanico.query.filter_by(mov_mayor_id=o.id).first())
    return f"movimiento de caja mayor «{concepto}»"
