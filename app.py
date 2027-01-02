"""Moto Speed — punto de venta, caja, inventario con costo promedio, cartera, nómina,
reportes y tienda online para un almacén de repuestos de moto."""
import json
import os
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta
from functools import wraps
from io import BytesIO
from urllib.parse import quote

from dotenv import load_dotenv
from flask import (has_request_context, make_response, Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   g, send_file, session, url_for)
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

import buscador
import facturacion
from models import siguiente as _siguiente
from models import billetes_para
import inversion as invmod
import exportar
import importador
import nomina as nom
import reportes as rpt
from models import (CATEGORIAS_CAJA_MENOR, PagoCompra, separar_equivalencias, asignar_codigo_interno, leido_por, marcar_leido, mensajes_de, mensajes_sin_leer, normalizar, DIAS, RESULTADOS_VISITA, Ruta, Visita, CargaMasiva, migrar, CATEGORIAS_GASTO, LISTAS_PRECIO, MOTIVOS_AJUSTE, ROLES, TIPOS_MEDIO, TIPOS_MOV,
                    TIPOS_PAGO_EMP, UNIDADES, Ajuste, Categoria, Cliente, Compra, Cotizacion,
                    AporteSocio, CATEGORIAS_INVERSION, FichaDato, FichaMoto, nombre_conjunto, GastoFijo, Inversion, InversionPago, InversionSoporte, Socio, TIPOS_INVERSION,
                    Empleado, Gasto, MedioPago, Mensaje, MovCaja, Movimiento, PagoNomina, Pedido, Producto,
                    Proveedor, Turno, Usuario, Venta, ahora, config, db, semilla)
import services
import wompi
import crm
from models import CobroWompi
from services import (ErrorNegocio, abrir_turno, anular_ajuste, anular_compra, anular_mov_caja,
                      anular_venta, cant, cerrar_turno, crear_pedido, devolver, guardar_cotizacion,
                      mov_caja, pagar_compra, pedido_vencido, pesos, registrar_abono, registrar_ajuste,
                      registrar_compra, registrar_venta, registrar_visita, crear_pedido_preventa, reservado_por_producto, resumen_turno,
                      saldo_cliente, turno_abierto)

load_dotenv()

app = Flask(__name__)
# Render atiende en https y reenvía al app en http: con esto los enlaces absolutos (vista previa de
# WhatsApp, enlaces para compartir) salen con https y el dominio correcto.
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or secrets.token_hex(32)
db_url = (os.getenv("DATABASE_URL") or "sqlite:///topspeed.db").strip().strip('"').strip("'")
if "[YOUR-PASSWORD]" in db_url:
    raise SystemExit("ERROR DATABASE_URL: aún contiene [YOUR-PASSWORD]. Pon la contraseña real de Supabase.")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
# Supabase (modo sesión) deja máximo 15 conexiones en total. Durante un deploy corren a la vez la versión vieja
# y la nueva (2 procesos cada una), así que cada proceso guarda pocas conexiones abiertas: 2 fijas y hasta 4 en picos.
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_recycle": 280,      # se verifica en _verificar_conexion
                                           "pool_size": int(os.getenv("DB_POOL", "2")), "max_overflow": int(os.getenv("DB_OVERFLOW", "4")),
                                           "pool_timeout": 20}
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=30)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=14)
if os.getenv("RENDER"):
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["REMEMBER_COOKIE_SECURE"] = True
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 60 * 60 * 24 * 30
STATIC_V = (os.getenv("RENDER_GIT_COMMIT") or secrets.token_hex(4))[:8]
try:
    from flask_compress import Compress
    Compress(app)
except ImportError:
    pass

db.init_app(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Inicia sesión para continuar."
login_manager.login_message_category = "info"


@login_manager.user_loader
def cargar_usuario(uid):
    return db.session.get(Usuario, int(uid))


# ================================================================ utilidades
def n(valor, defecto=0.0):
    """Texto a número aceptando 1.500,5 / 1500.5 / $ 1.500."""
    if valor is None:
        return defecto
    if isinstance(valor, (int, float)):
        return float(valor)
    v = str(valor).strip().replace(" ", "").replace("$", "")
    if not v:
        return defecto
    if "," in v and "." in v:
        v = v.replace(".", "").replace(",", ".")
    elif "," in v:
        v = v.replace(",", ".")
    elif v.count(".") > 1 or (v.count(".") == 1 and len(v.split(".")[1]) == 3):
        v = v.replace(".", "")
    try:
        return float(v)
    except ValueError:
        return defecto


def pct(valor, defecto=0.0):
    """Porcentajes y decimales: 0,522 / 0.522 / 19 (sin la regla de miles)."""
    try:
        return float(str(valor).strip().replace("%", "").replace(",", ".")) if str(valor or "").strip() else defecto
    except ValueError:
        return defecto


def _fecha(txt, defecto=None):
    try:
        return datetime.strptime(txt or "", "%Y-%m-%d").date()
    except ValueError:
        return defecto


def fecha_form(texto):
    d = _fecha(texto)
    hoy = ahora()
    if d is None or d == hoy.date():
        return hoy
    return datetime.combine(d, datetime.min.time()).replace(hour=12)


def periodo():
    hoy = ahora().date()
    desde = _fecha(request.args.get("desde"), hoy.replace(day=1))
    hasta = _fecha(request.args.get("hasta"), hoy)
    if hasta < desde:
        desde, hasta = hasta, desde
    return desde, hasta


def rango_dt(desde, hasta):
    return datetime.combine(desde, datetime.min.time()), datetime.combine(hasta + timedelta(days=1), datetime.min.time())


# correcciones que antes eran solo del administrador y ahora también hace el cajero
# todo lo que edita, anula, quita o cambia el medio queda abierto para todos los usuarios
RE_CORRECCION = re.compile(r"(editar|anular|quitar|devolver|cambiar|_medio|reabrir|recerrar|ajuste|soporte)")

CORRECCIONES_CAJERO = {
    "caja_mayor_mov", "caja_mayor_anular", "caja_mayor_base", "caja_ajuste", "caja_ajustes", "caja_ajuste_anular",
    "caja_mayor_pago", "caja_egresos", "turno_reabrir", "turno_reabrir_error", "turno_ajuste", "turno_mov_medio",
    "turno_corregir_contado",
    "turno_recerrar", "cliente_unir", "cliente_archivar", "compra_pago_medio", "compra_editar", "pago_compra_a_mayor", "compra_a_caja_mayor", "compra_anular",
    "ajuste_anular", "gasto_anular", "recordatorio_mensaje", "prospecto_borrar",
}


def requiere(*roles):
    def deco(f):
        @wraps(f)
        @login_required
        def envuelta(*a, **kw):
            if not current_user.puede(*roles) and not (current_user.corrige and (f.__name__ in CORRECCIONES_CAJERO
                                                                               or RE_CORRECCION.search(f.__name__))):
                flash("Tu usuario no tiene permiso para esa sección.", "err")
                return redirect(url_for("inicio_usuario"))
            return f(*a, **kw)
        return envuelta
    return deco


def errores_flash(e):
    for m in e.errores:
        flash(m, "err")


def get_or_404(modelo, oid):
    obj = db.session.get(modelo, oid)
    if obj is None:
        abort(404)
    return obj


def wa_link(numero, texto):
    num = "".join(ch for ch in (numero or "") if ch.isdigit())
    if len(num) == 10:
        num = "57" + num
    return f"https://wa.me/{num}?text={quote(texto)}" if num else f"https://wa.me/?text={quote(texto)}"


def procesar_imagen(archivo, lado=1000):
    from PIL import Image, ImageOps
    try:
        img = Image.open(archivo)
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            fondo = Image.new("RGB", img.size, (255, 255, 255))
            fondo.paste(img, mask=img.split()[-1])
            img = fondo
        else:
            img = img.convert("RGB")
        img.thumbnail((lado, lado))
        buf = BytesIO()
        img.save(buf, "JPEG", quality=82, optimize=True)
        return buf.getvalue()
    except Exception:
        raise ErrorNegocio("No pude leer la imagen. Usa una foto JPG o PNG.")

def descargar_imagen(url):
    """Baja una foto desde un enlace (https) para ponerla a un repuesto. Máximo 8 MB."""
    import urllib.request
    if not re.match(r"^https?://", url, re.I):
        raise ErrorNegocio("El enlace de la foto debe empezar por https://")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (MotoSpeed)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            if not (r.headers.get("Content-Type") or "").lower().startswith("image/"):
                raise ErrorNegocio("Ese enlace no es una imagen. Copia la dirección de la imagen (clic derecho → Copiar dirección de imagen).")
            datos = r.read(8 * 1024 * 1024 + 1)
    except ErrorNegocio:
        raise
    except Exception:
        raise ErrorNegocio("No pude descargar la foto de ese enlace.")
    if len(datos) > 8 * 1024 * 1024:
        raise ErrorNegocio("La foto del enlace pasa de 8 MB.")
    return BytesIO(datos)


def leer_soporte(arch):
    """Archivo de soporte subido (foto o PDF) -> (datos, mime, nombre) o None si no se subió nada.
    Las fotos se reducen a JPG de 1600 px; los PDF hasta 5 MB."""
    if not arch or not arch.filename:
        return None
    datos = arch.read()
    nombre = os.path.basename(arch.filename)[:160]
    if arch.filename.lower().endswith(".pdf") or arch.mimetype == "application/pdf":
        if len(datos) > 5 * 1024 * 1024:
            raise ErrorNegocio(f"El PDF «{nombre}» pasa de 5 MB. Súbelo más liviano o como foto.")
        return datos, "application/pdf", nombre
    try:
        return procesar_imagen(BytesIO(datos), 1600), "image/jpeg", nombre
    except ErrorNegocio:
        raise ErrorNegocio(f"No pude leer «{nombre}». Usa una foto (JPG, PNG) o un PDF.")


def poner_soporte(pago, sop):
    if pago is not None and sop:
        pago.soporte, pago.soporte_mime, pago.soporte_nombre = sop



# límites sencillos contra abuso (login y pedidos de la tienda)
_intentos = defaultdict(list)


def limitar(clave, maximo, segundos):
    t = time.time()
    lst = [x for x in _intentos[clave] if t - x < segundos]
    _intentos[clave] = lst
    if len(lst) >= maximo:
        return False
    lst.append(t)
    return True


def ip():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


# ======================================================== CSRF y contexto
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(24)
    return session["_csrf"]


@app.before_request
def proteger_post():
    if request.method == "POST" and request.path != "/wompi/eventos":   # los avisos de Wompi no traen token
        enviado = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not enviado or not secrets.compare_digest(enviado, session.get("_csrf", "")):
            if request.is_json or request.headers.get("X-CSRF-Token") is not None:
                return jsonify(ok=False, errores=["La sesión expiró. Recarga la página."]), 400
            flash("La página estaba vieja. Intenta de nuevo.", "err")
            return redirect(request.referrer or url_for("login"))


# =============================================== avisos de cambios para todos los usuarios
# endpoint → pestaña. Cada POST exitoso (redirige y no dejó errores) deja un mensaje para los demás usuarios
# en el mismo buzón de las ventas anuladas. No incluye la operación diaria (ventas, caja, tienda, preventa).
AVISOS_CAMBIOS = {
    "ingreso_pendiente_aprobar": "Cartera", "venta_ce_no_recibida": "Ventas", "compra_socio_aporte": "Compras", "compra_pago_socio": "Compras",
    "producto_form": "Repuestos", "producto_foto_borrar": "Repuestos", "productos_imagenes_zip": "Repuestos",
    "categorias": "Categorías",
    "compra_nueva": "Compras", "compra_pago": "Compras", "compra_devolver": "Compras", "compra_anular": "Compras", "compra_editar": "Compras",
    "proveedor_form": "Proveedores",
    "ajuste_nuevo": "Ajustes de inventario", "ajuste_anular": "Ajustes de inventario",
    "inversion_registro": "Inversión inicial", "inversion_anular": "Inversión inicial",
    "inversion_soporte_quitar": "Inversión inicial", "inversion_aporte": "Inversión inicial",
    "inversion_socio": "Inversión inicial", "inversion_apertura": "Inversión inicial",
    "gastos": "Gastos", "gasto_pendiente_aprobar": "Gastos", "gasto_pendiente_rechazar": "Gastos", "gastos_fijos_guardar": "Gastos", "gasto_fijo_pagar": "Gastos", "gasto_anular": "Gastos",
    "empleado_form": "Nómina", "nomina_nueva": "Nómina", "nomina_anular": "Nómina",
    "venta_devolucion": "Ventas", "venta_abono": "Cartera", "pedido_cancelar": "Pedidos",
    "compra_pago_medio": "Compras",
    "cliente_form": "Clientes", "cliente_archivar": "Clientes",
    "caja_movimiento": "Caja", "caja_ajuste": "Ajustes de caja",
    "caja_traslado": "Caja mayor", "caja_mayor_mov": "Caja mayor", "caja_mayor_pago": "Caja mayor", "caja_ajuste_anular": "Ajustes de caja", "caja_mayor_anular": "Caja mayor", "caja_mayor_base": "Caja mayor",
    "usuario_form": "Usuarios", "configuracion": "Configuración",
    "ruta_form": "Rutas", "ruta_clientes": "Rutas",
}


def avisar_cambio(modulo, titulo, texto="", url=None, usuario=None):
    """Mensaje para todos los usuarios (el que hizo el cambio no lo recibe como pendiente)."""
    u = usuario or current_user
    db.session.add(Mensaje(tipo="cambio", para="todos", titulo=f"{modulo} · {titulo}"[:160],
                           texto=(f"Hecho por {u.nombre}" + (f"\n{texto}" if texto else ""))[:600],
                           url=(url or None) and url[:200], autor_id=u.id))


# ---------------------------------------- historial y avisos de cambios en la referencia de los repuestos
def _quien_recibe_referencias():
    """Usuario al que le llegan los avisos de referenciación: Roldán (por nombre o usuario)."""
    from models import Usuario
    for u in Usuario.query.filter(Usuario.activo.is_(True)).all():
        if "roldan" in normalizar(f"{u.nombre} {u.usuario}"):
            return u
    return None


def _registrar_cambios_referencia(session, flush_context, instances):
    from sqlalchemy.orm.attributes import get_history
    from flask import has_request_context
    from models import CambioReferencia, CAMPOS_REFERENCIA
    if session.info.get("_en_ref"):
        return
    autor = current_user if has_request_context() and current_user and current_user.is_authenticated else None
    limpio = lambda v: (v or "").strip()
    cambios = []   # (producto, [(campo, antes, despues)])
    for p in list(session.new) + list(session.dirty):
        if not isinstance(p, Producto):
            continue
        filas = []
        for campo in CAMPOS_REFERENCIA:
            h = get_history(p, campo)
            if not h.has_changes():
                continue
            antes = limpio((h.deleted or [None])[0]) if h.deleted else ""
            despues = limpio((h.added or [None])[0])
            if antes != despues:
                filas.append((campo, antes, despues))
        if filas:
            cambios.append((p, filas))
    if not cambios:
        return
    session.info["_en_ref"] = True
    try:
        for p, filas in cambios:
            for campo, antes, despues in filas:
                session.add(CambioReferencia(producto=p, campo=campo, antes=antes or None, despues=despues or None,
                                             usuario_id=autor.id if autor else None))
        dest = _quien_recibe_referencias()
        if dest is None or (autor is not None and autor.id == dest.id):
            return   # lo hizo Roldán (o no hay a quién avisar): queda solo en el historial
        quien = autor.nombre if autor else "el sistema"
        txt = lambda v: v[:120] if v else "(vacío)"
        if len(cambios) <= 5:
            for p, filas in cambios:
                cuerpo = "\n".join(f"{CAMPOS_REFERENCIA[c]}: {txt(a)} → {txt(d)}" for c, a, d in filas)
                session.add(Mensaje(tipo="referencia", para=f"u:{dest.id}",
                                    titulo=f"Referencia · {p.codigo_interno or p.codigo} {p.nombre}"[:160],
                                    texto=f"Hecho por {quien}\n{cuerpo}"[:600],
                                    url=f"/productos/{p.id}" if p.id else f"/productos?q={p.codigo}"[:200],
                                    autor_id=autor.id if autor else None))
        else:
            lineas = [f"{p.codigo_interno or p.codigo} {p.nombre[:40]}" for p, _ in cambios]
            session.add(Mensaje(tipo="referencia", para=f"u:{dest.id}",
                                titulo=f"Referencia · {len(cambios)} repuestos cambiados por {quien}"[:160],
                                texto=("Ver el detalle (antes y después) en el historial de referencias.\n" + "\n".join(lineas))[:600],
                                url="/productos/referencias/historial", autor_id=autor.id if autor else None))
    finally:
        session.info.pop("_en_ref", None)


from sqlalchemy import event as _sa_event   # noqa: E402
from sqlalchemy.orm import Session as _SaSession   # noqa: E402
_sa_event.listen(_SaSession, "before_flush", _registrar_cambios_referencia)


ORIGEN_PRECIO = {"carga_lote": "Carga masiva", "producto_form": "Edición del repuesto", "compra_nueva": "Compra", "compra_editar": "Edición de compra",
                 "cotprov_crear_faltantes": "Cotización del proveedor", "api_producto_nuevo": "Repuesto nuevo",
                 "caja_facil_compra": "Compra en Mi caja", "caja_facil_compra_editar": "Edición de compra en Mi caja"}


def _registrar_cambios_precio(session, flush_context, instances):
    """Cada vez que cambia un precio (a mano, por una compra o por Excel) queda la línea en el historial."""
    from sqlalchemy.orm.attributes import get_history
    from flask import has_request_context
    from models import CambioPrecio, CAMPOS_PRECIO
    filas = []
    for p in list(session.new) + list(session.dirty):
        if not isinstance(p, Producto):
            continue
        nuevo = p.id is None
        for campo in CAMPOS_PRECIO:
            h = get_history(p, campo)
            if not h.has_changes() or not h.added:
                continue
            despues = float(h.added[0] or 0)
            if nuevo:
                antes = None
            elif h.deleted:
                antes = float(h.deleted[0] or 0)
            else:   # el valor viejo no estaba cargado en memoria: se lee de la base
                with session.no_autoflush:
                    antes = float(session.query(getattr(Producto, campo)).filter(Producto.id == p.id).scalar() or 0)
            if (nuevo and despues <= 0) or (antes is not None and abs(antes - despues) < 0.5):
                continue
            filas.append((p, campo, antes, despues))
    if not filas:
        return
    en_web = has_request_context()
    autor = current_user if en_web and current_user and current_user.is_authenticated else None
    carga = g.get("carga_precio") if en_web else None
    origen = ORIGEN_PRECIO.get(request.endpoint) if en_web else None
    if origen is None and en_web:
        origen = AVISOS_CAMBIOS.get(request.endpoint) or (request.endpoint or "").replace("_", " ").capitalize()
    if carga:
        origen = f"Carga masiva {carga[1]}"
    for p, campo, antes, despues in filas:
        session.add(CambioPrecio(producto=p, campo=campo, antes=antes, despues=despues, costo=p.costo_ref or None,
                                 origen=(origen or "Sistema")[:60], carga_id=carga[0] if carga else None,
                                 usuario_id=autor.id if autor else None))


_sa_event.listen(_SaSession, "before_flush", _registrar_cambios_precio)


# La conexión a la base solo se verifica si llevaba más de 20 s sin usarse. Antes (pool_pre_ping) se verificaba en
# cada pantalla, y cada verificación es una ida y vuelta a la base.
def _verificar_conexion(con, registro, _proxy):
    usada = registro.info.get("usada")
    if usada is None or time.monotonic() - usada < 20 or not db_url.startswith("postgresql"):
        return
    try:
        con.autocommit = True
        with con.cursor() as cur:
            cur.execute("SELECT 1")
        con.autocommit = False
    except Exception as e:
        from sqlalchemy.exc import DisconnectionError
        raise DisconnectionError() from e      # SQLAlchemy la descarta y abre otra


# ---- medidor de velocidad (lo ve el administrador abajo a la izquierda): tiempo del servidor y de la base por pantalla
from sqlalchemy.engine import Engine as _SaEngine


@app.before_request
def _medidor_inicio():
    g.med_t0, g.med_n, g.med_bd = time.perf_counter(), 0, 0.0


def _medidor_antes(con, cur, sql, params, ctx, varios):
    con.info["med_t"] = time.perf_counter()


def _medidor_despues(con, cur, sql, params, ctx, varios):
    if has_request_context() and "med_n" in g:
        g.med_n += 1
        g.med_bd += time.perf_counter() - con.info.get("med_t", time.perf_counter())


_sa_event.listen(_SaEngine, "before_cursor_execute", _medidor_antes)
_sa_event.listen(_SaEngine, "after_cursor_execute", _medidor_despues)


def medidor():
    """Lo medido hasta este punto de la pantalla (se llama al final de base.html)."""
    return {"servidor": round((time.perf_counter() - g.med_t0) * 1000), "base": round(g.med_bd * 1000), "consultas": g.med_n}


from sqlalchemy.pool import Pool as _SaPool
_sa_event.listen(_SaPool, "checkout", _verificar_conexion)
_sa_event.listen(_SaPool, "checkin", lambda con, registro: registro.info.__setitem__("usada", time.monotonic()))


@app.before_request
def _contar_flashes():
    g.flashes_antes = len(session.get("_flashes", []))


@app.after_request
def _aviso_cambios(resp):
    try:
        if (request.method != "POST" or request.endpoint not in AVISOS_CAMBIOS or not current_user.is_authenticated
                or resp.status_code not in (301, 302, 303) or g.get("sin_aviso")):
            return resp
        nuevos = session.get("_flashes", [])[g.get("flashes_antes", 0):]
        if any(cat == "err" for cat, _ in nuevos):
            return resp
        oks = [msg for cat, msg in nuevos if cat == "ok"]
        titulo = (oks[0].split(" Busca arriba")[0] if oks else f"{current_user.nombre} hizo un cambio")
        texto = "\n".join(x for x in [g.get("aviso_texto") or "", *oks[1:]] if x)
        destino = resp.location or ""
        if destino.startswith("http"):
            destino = "/" + destino.split("/", 3)[-1] if destino.count("/") >= 3 else ""
        destino = re.sub(r"^(/productos/\d+)/editar.*$", r"\1", destino)   # el aviso abre la ficha, no la edición
        avisar_cambio(g.get("aviso_modulo") or AVISOS_CAMBIOS[request.endpoint], titulo, texto, destino or None)
        db.session.commit()
    except Exception:          # un aviso nunca debe tumbar la acción que ya se guardó
        db.session.rollback()
    return resp


@app.route("/fecha/<tipo>/<int:obj_id>", methods=["POST"])
@requiere("cajero")
def cambiar_fecha(tipo, obj_id):
    """Cambia la fecha de una venta, pago, gasto, movimiento, cotización, pedido o guía (cualquier usuario)."""
    volver = request.form.get("volver") or ""
    if not volver.startswith("/") or volver.startswith("//") or "\\" in volver:
        volver = url_for("inicio_usuario")
    try:
        try:
            dia = datetime.strptime(request.form.get("fecha") or "", "%Y-%m-%d").date()
        except ValueError:
            raise ErrorNegocio("Escribe una fecha válida.")
        que = services.cambiar_fecha(tipo, obj_id, dia)
        db.session.commit()
        flash(f"Fecha cambiada a {dia.strftime('%d/%m/%Y')}: {que}.", "ok")
        try:
            avisar_cambio("Fechas", f"Fecha cambiada a {dia.strftime('%d/%m/%Y')}: {que}", f"Lo cambió {current_user.nombre}.", volver)
            db.session.commit()
        except Exception:
            db.session.rollback()
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(volver)


@app.context_processor
def contexto():
    cfg = config()
    extra = {"cfg": cfg, "medidor": medidor, "csrf_token": csrf_token, "STATIC_V": STATIC_V, "pesos": pesos, "cant": cant,
             "PAGO_EN_LINEA": wompi.activo(),
             "ROLES": ROLES, "LISTAS_PRECIO": LISTAS_PRECIO, "TIPOS_MEDIO": TIPOS_MEDIO, "ahora": ahora}
    if current_user.is_authenticated:
        extra["TURNO"] = g.ref_turno[0] if "ref_turno" in g else turno_abierto()
        extra["FACIL"] = usa_caja_facil()
        extra["IMPRIMIR_AUTO"] = session.pop("imprimir", None)
        extra["CAJON_AUTO"] = session.pop("abrir_cajon", None)
        # los avisos del menú van en UNA sola consulta: cada ida a la base cuesta, y esto corre en todas las pantallas
        from models import CotizacionProv, GastoPendiente, ManoObra, Recordatorio
        cuantos = lambda q, modelo: q.order_by(None).with_entities(db.func.count(modelo.id)).scalar_subquery()
        avisos = {"PEDIDOS_PEND": cuantos(Pedido.query.filter_by(estado="pendiente"), Pedido),
                  "MENSAJES_PEND": cuantos(mensajes_sin_leer(current_user), Mensaje),
                  "MO_PEND": db.session.query(db.func.coalesce(db.func.sum(ManoObra.valor), 0)).filter(
                      ManoObra.pagado.is_(False), ManoObra.anulado.is_(False)).scalar_subquery()}
        if current_user.puede("bodega"):
            avisos["COTIZ_PEND"] = cuantos(CotizacionProv.query.filter_by(estado="pendiente"), CotizacionProv)
        if current_user.puede("cajero"):
            avisos["RECORDATORIOS_PEND"] = cuantos(crm.recordatorios_vencidos(), Recordatorio)
        if current_user.puede("admin"):
            avisos["GASTOS_PEND"] = cuantos(GastoPendiente.query.filter_by(estado="pendiente"), GastoPendiente)
            avisos["INGRESOS_PEND"] = cuantos(GastoPendiente.query.filter_by(estado="pendiente", tipo="ingreso"), GastoPendiente)
        if cfg.fe_activa and current_user.puede("cajero"):
            avisos["FE_PEND"] = cuantos(facturacion.pendientes(cfg), Venta)
        extra.update({k: v or 0 for k, v in zip(avisos, db.session.query(*avisos.values()).one())})
    return extra


DIAS_SEM = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES_L = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"]


@app.template_filter("fecha_larga")
def f_fecha_larga(d):
    """date → 'Martes 8 de diciembre'."""
    if not d:
        return ""
    return f"{DIAS_SEM[d.weekday()].capitalize()} {d.day} de {MESES_L[d.month - 1]}"


@app.template_filter("pesos")
def f_pesos(v):
    return pesos(v)


@app.template_filter("frases")
def f_frases(texto):
    """Parte el mensaje del recibo en frases, una por línea («¡Gracias por tu compra!» queda sola)."""
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", texto or "") if x.strip()]


@app.template_filter("cant")
def f_cant(v):
    return cant(v)


@app.template_filter("fh")
def f_fh(d):
    return d.strftime("%d/%m/%Y %I:%M %p").replace("AM", "a. m.").replace("PM", "p. m.") if d else ""


@app.template_filter("f")
def f_f(d):
    return d.strftime("%d/%m/%Y") if d else ""


@app.errorhandler(404)
def no_encontrado(e):
    return render_template("error.html", titulo="No encontrado", msg="Esa página no existe."), 404


@app.errorhandler(413)
def muy_grande(e):
    flash("El archivo es muy pesado (máximo 8 MB).", "err")
    return redirect(request.referrer or url_for("login"))


@app.errorhandler(500)
def error_500(e):
    db.session.rollback()
    return render_template("error.html", titulo="Algo falló", msg="Ocurrió un error inesperado. Intenta de nuevo."), 500


# ================================================================ arranque
with app.app_context():
    # Render arranca varios procesos a la vez: un candado evita crear dos veces los datos iniciales
    es_pg = db.engine.dialect.name == "postgresql"
    CANDADO = 73105151   # número propio de Moto Speed (la base la comparten otras apps)
    if es_pg:
        import time as _t
        from sqlalchemy.exc import OperationalError as _OpErr, DBAPIError as _DbErr

        def _tomar_candado():
            """Espera el candado de arranque. Si la base está llena reintenta; si el candado lo tiene una conexión
            olvidada (dormida hace más de 1 minuto, p. ej. de un arranque que se cayó), la cierra y sigue."""
            for _i in range(40):
                try:
                    for _j in range(12):   # hasta 1 minuto esperando a que otro proceso termine su arranque
                        if db.session.execute(db.text("SELECT pg_try_advisory_lock(:k)"), {"k": CANDADO}).scalar():
                            db.session.commit()
                            return
                        db.session.commit()
                        _t.sleep(5)
                    try:
                        n = db.session.execute(db.text(
                            "SELECT count(pg_terminate_backend(a.pid)) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                            "WHERE l.locktype = 'advisory' AND l.objid = :k AND l.granted AND a.pid <> pg_backend_pid() "
                            "AND a.state = 'idle' AND a.state_change < now() - interval '60 seconds'"), {"k": CANDADO}).scalar()
                        db.session.commit()
                        print(f"arranque: candado ocupado; conexiones olvidadas cerradas: {n}", flush=True)
                    except _DbErr as _e:
                        db.session.rollback()
                        print(f"arranque: no se pudo liberar el candado ({str(_e.orig).strip()[:90]})", flush=True)
                except _OpErr as _e:
                    db.session.rollback()
                    print(f"arranque: la base no acepta más conexiones ({str(_e.orig).strip()[:90]}), reintento en 5 s", flush=True)
                    _t.sleep(5)
            raise RuntimeError("arranque: no se pudo tomar el candado de la base")

        _tomar_candado()
    try:
        db.create_all()
        migrar()
        semilla()
        try:
            import medidas
            medidas.sembrar()
        except Exception as e:   # las fichas de medidas no deben tumbar la app
            db.session.rollback()
            print(f"AVISO medidas por moto: {e}", flush=True)
        try:
            import fotos_catalogo
            fotos_catalogo.aplicar()
        except Exception as e:   # una foto dañada no debe tumbar la app
            db.session.rollback()
            print(f"AVISO fotos de catálogo: {e}", flush=True)
        if not Usuario.query.first():
            clave = os.getenv("ADMIN_PASSWORD")
            if clave:
                u = Usuario(usuario=(os.getenv("ADMIN_USER") or "admin").strip().lower(), nombre="Administrador", rol="admin")
                u.set_password(clave)
                db.session.add(u)
                db.session.commit()
                print("Usuario administrador creado.", flush=True)
            else:
                print("AVISO: no hay usuarios. Define ADMIN_PASSWORD para crear el administrador.", flush=True)
    finally:
        if es_pg:   # soltar siempre el candado, aunque el arranque falle, para no trancar la próxima publicación
            try:
                db.session.rollback()
                db.session.execute(db.text("SELECT pg_advisory_unlock(:k)"), {"k": CANDADO})
                db.session.commit()
            except Exception:
                db.session.rollback()
    db.session.remove()   # devuelve la conexión del arranque
    # Ninguna conexión del arranque debe pasar a los procesos que gunicorn crea después: si dos procesos usan la
    # misma conexión SSL, Postgres responde «decryption failed or bad record mac» en la primera consulta.
    db.engine.dispose()
    _motor = db.engine
    try:
        os.register_at_fork(after_in_child=lambda: _motor.dispose(close=False))
    except AttributeError:   # sistemas sin fork
        pass


@app.route("/salud")
def salud():
    """Respuesta liviana para despertar la app (la usa la página de entrada de softgestapps.com)."""
    r = jsonify(ok=True)
    r.headers["Access-Control-Allow-Origin"] = "*"
    r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/velocidad")
@requiere("admin")
def velocidad():
    """Diagnóstico: en qué región está la base y cuánto tarda una consulta mínima (ida y vuelta)."""
    db.session.execute(db.text("SELECT 1"))
    ms = []
    for _ in range(8):
        t0 = time.perf_counter()
        db.session.execute(db.text("SELECT 1"))
        ms.append(round((time.perf_counter() - t0) * 1000, 1))
    return jsonify(base=db.engine.url.host, ms_por_consulta=ms)


# ================================================================ archivos
@app.route("/sello-pagos")
def sello_pagos():
    """Sello oficial de medios de pago que se subió en Configuración (se muestra en la tienda)."""
    cfg = config()
    if not cfg.sello_pagos:
        abort(404)
    r = send_file(BytesIO(cfg.sello_pagos), mimetype=cfg.sello_pagos_mime or "image/png")
    r.headers["Cache-Control"] = "public, max-age=2592000"
    return r


@app.route("/logo")
def logo():
    cfg = config()
    if cfg.logo:
        r = send_file(BytesIO(cfg.logo), mimetype=cfg.logo_mime or "image/png")
        r.headers["Cache-Control"] = "public, max-age=2592000"
        return r
    # Sin logo propio en Configuración: logo oficial de Moto Speed.
    # ?f=c -> versión cuadrada (para los espacios redondos: menú, login, tienda).
    archivo = "logo-cuadrado.webp" if request.args.get("f") == "c" else "logo.webp"
    return redirect(url_for("static", filename=archivo, v=STATIC_V))


_LOGO_RECIBO = {}


def logo_gris(datos):
    """Logo para impresora térmica: blanco y negro puro (1 bit) al tamaño exacto de impresión (48 mm a 203 dpi
    = 384 puntos). La térmica no imprime grises, así que se entrega ya en trazo limpio: si el logo es oscuro
    se invierte (fondo blanco, letras y contornos negros)."""
    from PIL import Image, ImageOps, ImageStat
    im = Image.open(BytesIO(datos)).convert("RGBA")
    mascara = im.getchannel("A").point(lambda a: 255 if a > 20 else 0)
    fondo = Image.new("RGBA", im.size, "white")
    fondo.alpha_composite(im)
    g = ImageOps.autocontrast(fondo.convert("L"), cutoff=1)
    if ImageStat.Stat(g, mascara).mean[0] < 120:      # logo mayormente oscuro
        g = ImageOps.autocontrast(ImageOps.invert(g), cutoff=1)
    g = Image.composite(g, Image.new("L", g.size, 255), mascara)
    ancho = 384
    g = g.resize((ancho, max(1, round(ancho * g.height / g.width))), Image.LANCZOS)
    bn = g.point(lambda v: 0 if v < 150 else 255).convert("1", dither=Image.Dither.NONE)
    out = BytesIO()
    bn.save(out, "PNG", optimize=True)
    return out.getvalue()


@app.route("/logo/recibo")
def logo_recibo():
    cfg = config()
    if cfg.logo:
        clave = cfg.logo_v or 0
        if clave not in _LOGO_RECIBO:
            try:
                _LOGO_RECIBO.clear()
                _LOGO_RECIBO[clave] = logo_gris(cfg.logo)
            except Exception:
                return redirect(url_for("logo", v=cfg.logo_v))
        r = send_file(BytesIO(_LOGO_RECIBO[clave]), mimetype="image/png")
        r.headers["Cache-Control"] = "public, max-age=2592000"
        return r
    return redirect(url_for("static", filename="logo-recibo.png", v=STATIC_V))


@app.route("/img/p/<int:pid>")
def img_producto(pid):
    tam = request.args.get("s")
    v = request.args.get("v", type=int)
    if tam == "t":
        if v is None or (pid, v) not in _MINIATURAS:
            # Solo se trae de la base la miniatura (~15 KB), no la foto completa
            fila = db.session.query(Producto.imagen_mini, Producto.imagen_v).filter(Producto.id == pid).first()
            if fila is None or not fila[1]:
                return redirect(url_for("static", filename="sin-foto.svg"))
            mini, ver = fila
            if not mini:
                p = db.session.get(Producto, pid)
                if not p.imagen:
                    return redirect(url_for("static", filename="sin-foto.svg"))
                mini = hacer_miniatura(p.imagen)
                p.imagen_mini = mini
                db.session.commit()
            v = ver
            _guardar_cache(_MINIATURAS, (pid, v), mini, 3000)
        r = send_file(BytesIO(_MINIATURAS[(pid, v)]), mimetype="image/jpeg")
        r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return r
    if tam != "og" and v is not None and (pid, v) in _FOTOS:
        r = send_file(BytesIO(_FOTOS[(pid, v)]), mimetype="image/jpeg")
        r.headers["Cache-Control"] = "public, max-age=2592000"
        return r
    p = db.session.get(Producto, pid)
    if p is None or not p.imagen:
        return redirect(url_for("static", filename="sin-foto.svg"))
    if tam == "og":
        # Vista previa al compartir (WhatsApp/Facebook): JPEG cuadrado de 600 px, liviano (< 300 KB)
        return send_file(BytesIO(imagen_vista_previa(p.id, p.imagen_v or 0, p.imagen)), mimetype="image/jpeg",
                         max_age=2592000)
    _guardar_cache(_FOTOS, (p.id, p.imagen_v or 0), p.imagen, 250)
    r = send_file(BytesIO(p.imagen), mimetype=p.imagen_mime or "image/jpeg")
    r.headers["Cache-Control"] = "public, max-age=2592000"
    return r


_VISTA_PREVIA = {}
_MINIATURAS = {}


_FOTOS = {}


def _guardar_cache(cache, clave, datos, maximo):
    """Caché en memoria de imágenes, para no volver a pedirlas a la base de datos (cuida el egress de Supabase)."""
    if len(cache) >= maximo:
        cache.pop(next(iter(cache)))
    cache[clave] = datos


def hacer_miniatura(datos):
    """JPEG de 400 px (~15 KB) para listados de la tienda, el POS y el inventario."""
    from PIL import Image, ImageOps
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(datos))).convert("RGB")
        img.thumbnail((400, 400), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, "JPEG", quality=82, optimize=True, progressive=True)
        return buf.getvalue()
    except Exception:
        return datos


def imagen_vista_previa(pid, version, datos):
    clave = (pid, version)
    if clave not in _VISTA_PREVIA:
        from PIL import Image, ImageOps
        try:
            img = ImageOps.exif_transpose(Image.open(BytesIO(datos))).convert("RGB")
            img = ImageOps.pad(img, (600, 600), color=(255, 255, 255))
            buf = BytesIO()
            img.save(buf, "JPEG", quality=80, optimize=True)
            if len(_VISTA_PREVIA) > 300:
                _VISTA_PREVIA.clear()
            _VISTA_PREVIA[clave] = buf.getvalue()
        except Exception:
            return datos
    return _VISTA_PREVIA[clave]


# ================================================================== login
@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("inicio_usuario"))
    sin_usuarios = Usuario.query.first() is None
    if request.method == "POST":
        if not limitar("login:" + ip(), 10, 600):
            flash("Demasiados intentos. Espera unos minutos.", "err")
            return redirect(url_for("login"))
        u = Usuario.query.filter_by(usuario=(request.form.get("usuario") or "").strip().lower()).first()
        if u and u.activo and u.check_password(request.form.get("clave") or ""):
            login_user(u, remember=bool(request.form.get("recordar")))
            session.permanent = True
            u.ultimo_ingreso = ahora()
            db.session.commit()
            return redirect(request.args.get("next") if (request.args.get("next") or "").startswith("/") else url_for("inicio_usuario"))
        flash("Usuario o clave incorrectos.", "err")
    return render_template("login.html", sin_usuarios=sin_usuarios)


@app.route("/logout")
def logout():
    logout_user()
    return redirect(url_for("login"))


@app.route("/inicio")
@login_required
def inicio_usuario():
    if current_user.es_dev and session.get("vista_cajero"):
        return redirect(url_for("caja_facil"))
    if current_user.es_admin:
        return redirect(url_for("panel"))
    if current_user.rol == "bodega":
        return redirect(url_for("productos"))
    if current_user.rol == "preventista":
        return redirect(url_for("mi_ruta"))
    if usa_caja_facil():
        return redirect(url_for("caja_facil"))
    return redirect(url_for("pos"))


@app.route("/cuenta", methods=["GET", "POST"])
@login_required
def cuenta():
    if request.method == "POST":
        if not current_user.check_password(request.form.get("actual") or ""):
            flash("La clave actual no es correcta.", "err")
        elif len(request.form.get("nueva") or "") < 6:
            flash("La nueva clave debe tener al menos 6 caracteres.", "err")
        elif request.form.get("nueva") != request.form.get("repite"):
            flash("Las claves nuevas no coinciden.", "err")
        else:
            current_user.set_password(request.form["nueva"])
            db.session.commit()
            flash("Clave actualizada.", "ok")
            return redirect(url_for("inicio_usuario"))
    return render_template("cuenta.html")


# ================================================================== panel
@app.route("/panel")
@requiere("admin")
def panel():
    hoy = ahora().date()
    g.ref_medios = MedioPago.query.order_by(MedioPago.orden, MedioPago.id).all()     # de una vez: si no, una consulta por medio
    datos = rpt.datos_periodo(min(hoy.replace(day=1), hoy - timedelta(days=29)), hoy)
    r_hoy = rpt.resumen(hoy, hoy, datos)
    r_mes = rpt.resumen(hoy.replace(day=1), hoy, datos)
    r_30 = rpt.resumen(hoy - timedelta(days=29), hoy, datos)
    prods = Producto.query.filter_by(activo=True).all()
    bajos = sorted([p for p in prods if p.bajo_minimo], key=lambda p: p.stock - p.stock_minimo)[:12]
    valor_inv = sum(p.valor_inventario for p in prods)
    cartera = sum(v.saldo for v in Venta.query.filter_by(estado="credito").all())
    por_pagar = sum(c.saldo for c in Compra.query.filter(Compra.anulada.is_(False), Compra.pagado < Compra.total).all())
    turno = turno_abierto()
    g.ref_turno = (turno,)       # el menú lo reutiliza
    caja = resumen_turno(turno) if turno else None
    pedidos = Pedido.query.filter_by(estado="pendiente").order_by(Pedido.fecha.desc()).limit(6).all()
    top = rpt.top_productos(hoy - timedelta(days=29), hoy, 8)
    serie30 = [(d.strftime("%d/%m"), round(v), round(u)) for d, v, u in r_30["serie"]]
    tope = facturacion.tope_anual(config())
    fijos_pend = [x for x in invmod.fijos_del_mes() if not x["pago"] and x["atraso"] >= -5]
    return render_template("panel.html", tope=tope, fijos_pend=fijos_pend, serie30=serie30, hoy=hoy, r_hoy=r_hoy, r_mes=r_mes, r_30=r_30, bajos=bajos, valor_inv=valor_inv,
                           cartera=cartera, por_pagar=por_pagar, turno=turno, caja=caja, pedidos=pedidos, top=top,
                           num_prods=len(prods), num_bajos=sum(1 for p in prods if p.bajo_minimo))


# ===================================================================== POS
def producto_json(p, reservado=None, ver_costo=False):
    d = {"id": p.id, "codigo": p.codigo, "interno": p.codigo_interno or "", "barras": p.codigo_barras or "", "nombre": p.nombre,
         "marca": p.marca or "", "compat": p.compatibilidad or "", "ubicacion": p.ubicacion or "",
         "equiv": ", ".join(p.lista_equivalencias),
         "unidad": p.unidad, "stock": p.stock, "reservado": (reservado or {}).get(p.id, 0), "virtual": bool(p.virtual),
         "servicio": bool(p.servicio),
         "arrastre": p.origen == "arrastre", "donde": p.donde_comprar or "",
         "promo": bool(p.promo_compra) and not p.virtual and (p.stock or 0) > 0, "promo_nota": p.promo_nota or "",
         "detal": p.precio_detal, "mayor": p.precio_mayor or p.precio_detal, "taller": p.precio_taller or p.precio_detal,
         "iva": p.iva_pct, "img": url_for("img_producto", pid=p.id, v=p.imagen_v, s="t") if p.imagen_v else ""}
    if ver_costo:
        d["costo"] = round(p.costo_ref)
        d["ultimo"] = round(p.ultimo_costo or p.costo_promedio or 0)
    return d


def buscar_productos(q, limite=30, solo_activos=True):
    query = Producto.query
    if solo_activos:
        query = query.filter(Producto.activo.is_(True))
    q = (q or "").strip()
    if not q:
        return query.order_by(Producto.nombre).limit(limite).all()
    iguales = [Producto.codigo_interno == q, Producto.codigo.ilike(q), Producto.codigo_barras == q]
    if q.isdigit() and len(q) < 4:
        iguales.append(Producto.codigo_interno == q.zfill(4))
    exacto = Producto.query.filter(or_(*iguales), Producto.activo.is_(True)).first()
    res = buscador.buscar(query, q, limite) if len(q) > 1 else []
    if not res:   # una sola letra, o un trozo de palabra o de código
        for palabra in normalizar(q).split()[:6]:
            query = query.filter(Producto.busqueda.like(f"%{palabra}%"))
        res = query.order_by(Producto.nombre).limit(limite).all()
    if exacto:
        res = [exacto] + [p for p in res if p.id != exacto.id]
    return res


@app.route("/pos")
@requiere("cajero")
def pos():
    if usa_caja_facil() and turno_abierto() is None:
        flash("Primero abre el día: cuenta la plata del cajón.", "warn")
        return redirect(url_for("caja_facil"))
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden, MedioPago.id).all()
    precarga = None
    if request.args.get("cotizacion"):
        c = db.session.get(Cotizacion, int(request.args["cotizacion"]))
        if c and c.estado == "abierta":
            precarga = {"tipo": "cotizacion", "id": c.id, "folio": c.folio, "lista": c.lista,
                        "descuento": c.descuento, "nota": c.nota or "",
                        "cliente": cliente_json(c.cliente) if c.cliente else None,
                        "cliente_nombre": c.cliente_nombre or "", "cliente_tel": c.cliente_tel or "",
                        "items": [{"producto": producto_json(it.producto, ver_costo=current_user.ve_costos),
                                   "cantidad": it.cantidad, "precio": it.precio} for it in c.items if it.producto.activo]}
    elif request.args.get("pedido"):
        ped = db.session.get(Pedido, int(request.args["pedido"]))
        if ped and ped.estado == "pendiente":
            cli = ped.cliente or (Cliente.query.filter(Cliente.telefono.ilike(f"%{ped.telefono[-10:]}%")).first()
                                  if ped.telefono else None)
            etiqueta = (f"Preventa {ped.folio} · {ped.vendedor.nombre}" if ped.es_preventa and ped.vendedor
                        else f"Pedido web {ped.folio}")
            precarga = {"tipo": "pedido", "id": ped.id, "folio": ped.folio, "lista": ped.lista or "detal", "descuento": 0,
                        "nota": etiqueta + (f" · {ped.nota}" if ped.nota else ""),
                        "cliente": cliente_json(cli) if cli else None, "cliente_nombre": ped.nombre,
                        "cliente_tel": ped.telefono, "cliente_doc": ped.documento or "",
                        "items": [{"producto": producto_json(it.producto, ver_costo=current_user.ve_costos),
                                   "cantidad": it.cantidad, "precio": it.precio} for it in ped.items]}
            cobro = services.wompi_cobro_aprobado_de_pedido(ped)
            medio_w = MedioPago.query.filter_by(wompi=True).first()
            if cobro and medio_w:
                precarga["wompi"] = {"cobro": cobro.id, "medio_id": medio_w.id, "nombre": medio_w.nombre,
                                     "valor": cobro.monto, "tx": cobro.tx_id or ""}
    return render_template("pos.html", medios=medios, turno=turno_abierto(), precarga=precarga, wompi_activo=wompi.activo(),
                           motos=crm.motos_conocidas(),
                           categorias=Categoria.query.order_by(Categoria.nombre).all(),
                           proveedores=Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all(),
                           destacados=[producto_json(p, ver_costo=current_user.ve_costos) for p in
                                       Producto.query.filter_by(activo=True, destacado=True).limit(12).all()])


class _TurnoOffline:
    """Para la copia del POS que se guarda en el navegador: siempre muestra el POS (el estado real lo pone el JS)."""
    numero = "—"
    def __init__(self, usuario):
        self.usuario = usuario


@app.route("/pos/offline")
@requiere("cajero")
def pos_offline():
    """Copia del POS para abrir sin internet (la guarda el service worker). Busca, vende y abre caja con lo guardado."""
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden, MedioPago.id).all()
    return render_template("pos.html", medios=medios, turno=_TurnoOffline(current_user), precarga=None, wompi_activo=False,
                           motos=crm.motos_conocidas(), categorias=[], proveedores=[], destacados=[], pagina_offline=True)


@app.route("/pos/catalogo.json")
@requiere("cajero")
def pos_catalogo():
    """Lo que el POS guarda en el computador para vender sin conexión: repuestos, precios, stock, clientes y la caja."""
    reservado = reservado_por_producto()
    prods = []
    for p in Producto.query.filter(Producto.activo.is_(True)).all():
        d = producto_json(p, reservado, current_user.ve_costos)
        d["min"] = round(p.costo_ref or 0)   # para no dejar vender bajo el costo sin conexión (no se muestra)
        d["bus"] = p.busqueda or normalizar(f"{p.codigo_interno or ''} {p.codigo} {p.codigo_barras or ''} {p.nombre} {p.marca or ''}")
        d["img"] = ""
        prods.append(d)
    clis = [cliente_json(c) for c in Cliente.query.filter_by(activo=True).order_by(Cliente.nombre).limit(3000).all()]
    t = turno_abierto()
    return jsonify(ts=ahora().strftime("%Y-%m-%dT%H:%M:%S"), productos=prods, clientes=clis,
                   destacados=[p.id for p in Producto.query.filter_by(activo=True, destacado=True).limit(12).all()],
                   turno={"abierto": bool(t), "numero": t.numero if t else None, "desde": t.apertura.strftime("%d/%m %I:%M %p") if t else "",
                          "usuario": t.usuario.nombre if t else ""},
                   admin=current_user.puede("admin"), activo=bool(config().pos_sin_conexion))


@app.route("/pos/abrir-caja", methods=["POST"])
@requiere("cajero")
def pos_abrir_caja_offline():
    """Apertura de caja que se hizo en el POS sin conexión: llega con la cola. Si ya hay una caja abierta, se usa esa."""
    d = request.get_json(silent=True) or {}
    uid = str(d.get("uid") or "")[:40] or None
    ya = turno_abierto()
    if ya is not None and (not uid or ya.uid != uid):
        return jsonify(ok=True, numero=ya.numero, ya_estaba=True)
    hora = str(d.get("hecha_en") or "")[:19]
    try:
        t = services.abrir_turno(current_user, n(d.get("base")), f"Abierta en el POS sin conexión el {hora.replace('T', ' ')}", uid=uid)
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return jsonify(ok=True, numero=t.numero)


@app.route("/api/productos/nuevo", methods=["POST"])
@requiere("bodega")
def api_producto_nuevo():
    """Crear un repuesto rápido desde la compra (o el ajuste) cuando no existe: queda con stock 0 y lo suma la compra."""
    d = request.get_json(silent=True) or {}
    nombre = (d.get("nombre") or "").strip()[:160]
    codigo = (d.get("codigo") or "").strip()[:60]
    barras = (d.get("barras") or "").strip()[:60] or None
    errs = []
    if len(nombre) < 3:
        errs.append("Escribe el nombre del repuesto.")
    if codigo and Producto.query.filter(Producto.codigo.ilike(codigo)).first():
        errs.append(f"Ya existe un repuesto con el código {codigo}: búscalo en la lista.")
    if barras and Producto.query.filter(Producto.codigo_barras == barras).first():
        errs.append("Ya existe un repuesto con ese código de barras: búscalo en la lista.")
    if errs:
        return jsonify(ok=False, errores=errs), 400
    cat = db.session.get(Categoria, int(d["categoria_id"])) if str(d.get("categoria_id") or "").isdigit() else None
    p = Producto(nombre=nombre.upper(), codigo=codigo or None, codigo_barras=barras, marca=(d.get("marca") or "").strip()[:60] or None,
                 categoria=cat, precio_detal=max(round(n(d.get("precio"))), 0), stock=0, activo=True,
                 compatibilidad=(d.get("moto") or "").strip()[:200] or None)
    with db.session.no_autoflush:
        asignar_codigo_interno(p)
        if not p.codigo:
            p.codigo = p.codigo_interno
            if Producto.query.filter(Producto.codigo.ilike(p.codigo)).first():
                p.codigo = f"MS-{p.codigo_interno}"
    p.actualizar_busqueda()
    db.session.add(p)
    db.session.commit()
    return jsonify(ok=True, producto=producto_json(p, {}, current_user.ve_costos))


@app.route("/api/productos")
@login_required
def api_productos():
    res = buscar_productos(request.args.get("q"), 30, solo_activos=not request.args.get("todos"))
    reservado = reservado_por_producto()
    return jsonify([producto_json(p, reservado, current_user.ve_costos) for p in res])


def cliente_json(c):
    return {"id": c.id, "nombre": c.nombre, "documento": c.documento or "", "telefono": c.telefono or "",
            "lista": c.lista, "cupo": c.cupo, "saldo": saldo_cliente(c), "moto": c.moto or "",
            "direccion": c.direccion or "", "ciudad": c.ciudad or "", "email": c.email or "", "plazo": c.plazo_dias or 30}


@app.route("/api/clientes")
@login_required
def api_clientes():
    q = (request.args.get("q") or "").strip()
    query = Cliente.query.filter_by(activo=True)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Cliente.nombre.ilike(like), Cliente.documento.ilike(like), Cliente.telefono.ilike(like)))
    return jsonify([cliente_json(c) for c in query.order_by(Cliente.nombre).limit(15).all()])


@app.route("/api/clientes", methods=["POST"])
@requiere("cajero")
def api_cliente_nuevo():
    d = request.get_json(silent=True) or {}
    nombre = (d.get("nombre") or "").strip()
    if len(nombre) < 2:
        return jsonify(ok=False, errores=["Escribe el nombre del cliente."]), 400
    doc = (d.get("documento") or "").strip()[:30] or None
    if doc and Cliente.query.filter_by(documento=doc).first():
        return jsonify(ok=False, errores=["Ya existe un cliente con ese documento."]), 400
    c = Cliente(nombre=nombre[:140], documento=doc, telefono=(d.get("telefono") or "").strip()[:40] or None,
                moto=(d.get("moto") or "").strip()[:80] or None,
                lista=d.get("lista") if d.get("lista") in LISTAS_PRECIO else "detal", plazo_dias=30)
    db.session.add(c)
    db.session.commit()
    return jsonify(ok=True, cliente=cliente_json(c))


def _respuesta_venta(v, repetida=False):
    return jsonify(ok=True, id=v.id, folio=v.folio, total=v.total, cambio=v.cambio, saldo=v.saldo, repetida=repetida,
                   recibido_ef=sum((p.recibido or 0) for p in v.pagos if p.recibido),
                   billetes=[[d, k] for d, k in billetes_para(v.cambio or 0)],
                   devuelta_url=url_for("venta_devuelta", vid=v.id),
                   ticket=url_for("venta_ticket", vid=v.id), detalle=url_for("venta_detalle", vid=v.id),
                   guia=url_for("venta_guia", vid=v.id) if v.contraentrega else "",
                   whatsapp=wa_link(v.cliente_tel, texto_recibo(v)) if v.cliente_tel else "")


@app.route("/pos/venta", methods=["POST"])
@requiere("cajero")
def pos_venta():
    d = request.get_json(silent=True) or {}
    uid = str(d.get("uid") or "").strip()[:40] or None
    if uid:   # la misma venta enviada otra vez (se cortó la respuesta o venía de la cola sin conexión): no se registra doble
        ya = Venta.query.filter_by(uid=uid).first()
        if ya is not None:
            return _respuesta_venta(ya, repetida=True)
    cliente = db.session.get(Cliente, int(d["cliente_id"])) if d.get("cliente_id") else None
    pedido = db.session.get(Pedido, int(d["pedido_id"])) if d.get("pedido_id") else None
    if pedido and pedido.estado != "pendiente":
        return jsonify(ok=False, errores=["Ese pedido web ya fue confirmado o cancelado."]), 400
    cot = db.session.get(Cotizacion, int(d["cotizacion_id"])) if d.get("cotizacion_id") else None
    try:
        v = registrar_venta(current_user, d.get("items"), d.get("pagos"), cliente=cliente,
                            cliente_nombre=d.get("cliente_nombre", ""), cliente_doc=d.get("cliente_doc", ""),
                            cliente_tel=d.get("cliente_tel", ""), lista=d.get("lista", "detal"),
                            descuento=n(d.get("descuento")), credito=bool(d.get("credito")), nota=d.get("nota", ""),
                            pedido=pedido, cotizacion=cot if cot and cot.estado == "abierta" else None,
                            moto=d.get("moto", ""), sin_conexion=bool(d.get("hecha_en")), mano_obra=n(d.get("mano_obra")))
        if d.get("pide_factura"):
            facturacion.pedir_factura(v, True, d.get("cliente_doc", ""), d.get("cliente_email", ""))
        compras = services.compras_de_arrastre(v, current_user, d.get("items"))
        if d.get("envio"):
            services.marcar_contraentrega(v, d.get("envio"), current_user)
        if uid:
            v.uid = uid
        if d.get("hecha_en"):
            try:
                v.hecha_sin_conexion = datetime.fromisoformat(str(d["hecha_en"])[:19])
                v.nota = ((v.nota or "") + f" · Cobrada sin conexión el {v.hecha_sin_conexion:%d/%m %I:%M %p}; llegó después").strip(" ·")[:300]
            except ValueError:
                pass
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    except IntegrityError:
        db.session.rollback()
        ya = Venta.query.filter_by(uid=uid).first() if uid else None
        if ya is None:
            raise
        return _respuesta_venta(ya, repetida=True)   # llegaron dos envíos de la misma venta al mismo tiempo
    if d.get("hecha_en"):
        try:   # venta cobrada sin conexión: avisar si quedó sin stock, bajo el costo o con otro precio
            notas = []
            lista_v = d.get("lista", "detal")
            for it in v.items:
                p = it.producto
                if not p.virtual and (p.stock or 0) < 0:
                    notas.append(f"{p.nombre[:45]}: quedó con stock {cant(p.stock)} (revisar conteo o mercancía)")
                lista_p = {"mayor": p.precio_mayor, "taller": p.precio_taller}.get(lista_v) or p.precio_detal or 0
                if lista_p and abs((it.precio or 0) - lista_p) >= 1:
                    notas.append(f"{p.nombre[:45]}: se cobró {pesos(it.precio)} y el precio actual es {pesos(lista_p)}")
                if p.costo_ref and (it.precio or 0) + 0.5 < p.costo_ref:
                    notas.append(f"{p.nombre[:45]}: se vendió por debajo del costo ({pesos(p.costo_ref)})")
            if notas:
                avisar_cambio("Ventas", f"Venta sin conexión {v.folio} por revisar", "\n".join(notas[:12]),
                              url_for("venta_detalle", vid=v.id))
                db.session.commit()
        except Exception:
            db.session.rollback()
    if compras:
        try:   # aviso al admin: compras hechas afuera para ventas de arrastre
            for c in compras:
                avisar_cambio("Compras", f"Compra de arrastre C-{c.numero:05d} por {pesos(c.total)} para la venta {v.folio}",
                              (("Pagada con " + ", ".join(sorted({pg.medio.nombre for pg in c.pagos if pg.medio})) or "Pagada")
                               if (c.pagado or 0) >= (c.total or 0) - 0.5
                               else f"A crédito con {c.proveedor.nombre if c.proveedor else 'el proveedor'}")
                              + "\n" + "\n".join(f"{cant(i.cantidad)} × {i.producto.nombre[:50]}" for i in c.items),
                              url_for("venta_detalle", vid=v.id))
            db.session.commit()
        except Exception:
            db.session.rollback()
    if v.credito and (v.saldo or 0) > 0.5:
        try:   # aviso para los demás: venta que queda en cartera
            pagado = (v.total or 0) - (v.saldo or 0)
            avisar_cambio("Cartera", f"Venta a crédito {v.folio} a {v.cliente_nombre or 'cliente'} por {pesos(v.total)}",
                          f"Quedó a crédito: {pesos(v.saldo)}" + (f" · abonó {pesos(pagado)} al comprar" if pagado > 0.5 else "")
                          + (f" · vence el {v.vence.strftime('%d/%m/%Y')}" if v.vence else "")
                          + "\n" + "\n".join(f"{cant(it.cantidad)} × {it.nombre[:50]}" for it in v.items[:10]),
                          url_for("venta_detalle", vid=v.id))
            db.session.commit()
        except Exception:
            db.session.rollback()
    return _respuesta_venta(v)


@app.route("/pos/arrastre", methods=["POST"])
@requiere("cajero")
def pos_arrastre():
    """Venta de arrastre: crea el repuesto en la bodega virtual y lo devuelve para agregarlo a la venta."""
    d = request.get_json(silent=True) or {}
    try:
        p = services.crear_item_arrastre(current_user, d)
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return jsonify(ok=True, producto=producto_json(p, ver_costo=current_user.ve_costos))


@app.route("/pos/cotizacion", methods=["POST"])
@requiere("cajero")
def pos_cotizacion():
    d = request.get_json(silent=True) or {}
    cliente = db.session.get(Cliente, int(d["cliente_id"])) if d.get("cliente_id") else None
    try:
        c = guardar_cotizacion(current_user, d.get("items"), cliente, d.get("cliente_nombre", ""),
                               d.get("cliente_tel", ""), d.get("lista", "detal"), n(d.get("descuento")),
                               d.get("nota", ""))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return jsonify(ok=True, url=url_for("cotizacion_detalle", cid=c.id))


def texto_recibo(v):
    cfg = config()
    lineas = [f"*{cfg.nombre}* · Recibo {v.folio}", f"{v.fecha:%d/%m/%Y %I:%M %p}", ""]
    for it in v.items:
        lineas.append(f"{cant(it.cantidad)} × {it.nombre} — {pesos(it.total)}")
    if v.descuento:
        lineas.append(f"Descuento: -{pesos(v.descuento)}")
    lineas += ["", f"*Total: {pesos(v.total)}*"]
    if v.saldo:
        lineas.append(f"Saldo pendiente: {pesos(v.saldo)}")
    lineas += ["", "Ver recibo: " + url_for("recibo_publico", token=v.token, _external=True)]
    return "\n".join(lineas)


# ================================================================= ventas
@app.route("/ventas")
@requiere("cajero")
def ventas():
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    q = Venta.query.filter(Venta.fecha >= ini, Venta.fecha < fin)
    estado = request.args.get("estado")
    if estado in ("pagada", "credito", "anulada"):
        q = q.filter(Venta.estado == estado)
    if request.args.get("origen") in ("pos", "tienda", "preventa"):
        q = q.filter(Venta.origen == request.args["origen"])
    elif request.args.get("origen") == "arrastre":
        q = q.filter(Venta.arrastre.is_(True))
    texto = (request.args.get("q") or "").strip()
    if texto:
        from models import VentaItem as _VI
        num = "".join(ch for ch in texto if ch.isdigit())
        conds = [Venta.cliente_nombre.ilike(f"%{texto}%"), Venta.cliente_doc.ilike(f"%{texto}%")]
        if num and (texto.upper().startswith("V") or texto.isdigit()):
            conds.append(Venta.numero == int(num))
        # también por repuesto: todas las palabras deben estar en el nombre o el código del ítem (ej. «freno disco»)
        palabras = [w for w in texto.split() if w]
        if palabras:
            sub = db.session.query(_VI.venta_id).filter(*[or_(_VI.nombre.ilike(f"%{w}%"), _VI.codigo.ilike(f"%{w}%")) for w in palabras])
            conds.append(Venta.id.in_(sub))
        q = q.filter(or_(*conds))
    from sqlalchemy.orm import selectinload as _sel
    lista = q.options(_sel(Venta.items)).order_by(Venta.fecha.desc()).limit(500).all()
    validas = [v for v in lista if not v.anulada]
    return render_template("ventas.html", ventas=lista, desde=desde, hasta=hasta,
                           total=sum(v.neto for v in validas), ganancia=sum(v.ganancia for v in validas))


@app.route("/ventas/<int:vid>")
@requiere("cajero")
def venta_detalle(vid):
    v = get_or_404(Venta, vid)
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    # la nota junta apuntes automáticos («Compra C-00023 · Pasó a crédito: …»): se muestran por separado
    notas = {"compras": [], "credito": [], "otras": []}
    for parte in [p.strip() for p in (v.nota or "").split(" · ") if p.strip()]:
        if parte.startswith("Pasó a crédito:"):
            notas["credito"].append(parte.split(":", 1)[1].strip())
        elif re.fullmatch(r"Compra (C-\d+)(, C-\d+)*", parte):
            for num in re.findall(r"C-(\d+)", parte):
                c = Compra.query.filter_by(numero=int(num)).first()
                if c is not None:
                    for pg in c.pagos:
                        pg._fuente = services.fuente_pago_compra(pg)
                    notas["compras"].append(c)
        else:
            notas["otras"].append(parte)
    return render_template("venta_detalle.html", v=v, medios=medios, turno=turno_abierto(), notas=notas,
                           proveedores=Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all() if notas["compras"] else [],
                           fe_lineas=facturacion.lineas_factura(v), FE_URL=config().fe_url or facturacion.URL_DIAN,
                           CONSUMIDOR_FINAL=facturacion.CONSUMIDOR_FINAL,
                           wa=wa_link(v.cliente_tel, texto_recibo(v)),
                           devs=[(d, json.loads(d.detalle or "[]")) for d in v.devoluciones],
                           pagos_medio=services.pagos_por_medio(v), ef_devolvible=services.efectivo_devolvible(v),
                           adj_abonos=__import__("models").adjuntos_de("abono", [p.id for p in v.pagos]),
                           clientes=Cliente.query.filter_by(activo=True).order_by(Cliente.nombre).all()
                           if not v.anulada and any(p.tipo == "contado" and not p.anulado for p in v.pagos) else [])


# ============================================ factura electrónica (facturador gratuito DIAN)
@app.route("/facturacion-dian")
@requiere("cajero")
def facturacion_dian():
    cfg = config()
    pend = facturacion.pendientes(cfg).order_by(Venta.fecha).limit(500).all()
    hechas = (Venta.query.filter(Venta.fe_numero.isnot(None), Venta.fe_numero != "")
              .order_by(Venta.fe_fecha.desc()).limit(60).all())
    nc_pend = Venta.query.filter(Venta.estado == "anulada", Venta.fe_numero.isnot(None), Venta.fe_numero != "",
                                 db.or_(Venta.fe_nota_credito.is_(None), Venta.fe_nota_credito == "")).all()
    tope = facturacion.tope_anual(cfg) if current_user.puede("admin") else None
    return render_template("facturacion_dian.html", pend=pend, hechas=hechas, nc_pend=nc_pend, tope=tope,
                           FE_URL=cfg.fe_url or facturacion.URL_DIAN)


@app.route("/mecanico", methods=["GET", "POST"])
@requiere("cajero")
def mecanico():
    """Mano de obra del mecánico: lo que se le cobró a los clientes y está por pagarle, y los pagos hechos."""
    from models import ManoObra, PagoMecanico
    cfg = config()
    if request.method == "POST":
        f = request.form
        try:
            if f.get("accion") == "nombre":
                cfg.mecanico_nombre = (f.get("nombre") or "").strip()[:80] or None
                db.session.commit()
                flash("Nombre del mecánico guardado.", "ok")
            elif f.get("accion") == "anular":
                if not current_user.corrige:
                    raise ErrorNegocio("Solo el administrador puede anular un pago al mecánico.")
                services.anular_pago_mecanico(current_user, get_or_404(PagoMecanico, int(f.get("pago_id") or 0)))
                db.session.commit()
                flash("Pago al mecánico anulado: la plata volvió a la caja y esas manos de obra quedan otra vez por pagar.", "ok")
            elif f.get("accion") == "descartar":
                if not current_user.puede("admin"):
                    raise ErrorNegocio("Solo el administrador puede eliminar una mano de obra por pagar.")
                m = get_or_404(ManoObra, int(f.get("mo_id") or 0))
                services.descartar_mano_obra(m, f.get("motivo"))
                folio = m.venta.folio if m.venta else ""
                avisar_cambio("Mano de obra", f"Eliminada de por pagar {folio}",
                              f"{pesos(m.valor)} · {(f.get('motivo') or '').strip()}\nNo movió plata.", url_for("mecanico"))
                db.session.commit()
                flash(f"Mano de obra {folio} de {pesos(m.valor)} eliminada de por pagar. No se movió plata.", "ok")
            else:
                ids = [int(x) for x in f.getlist("mo") if x.isdigit()]
                pg = services.pagar_mecanico(current_user, ids, f.get("fuente"), f.get("nota"), n(f.get("comision")))
                db.session.commit()
                flash(f"Pago al mecánico registrado: {pesos(pg.valor)} en efectivo desde la "
                      + ("caja mayor." if pg.fuente == "mayor" else "caja del día.")
                      + (f" Comisión descontada: {pesos(pg.comision)}." if pg.comision else ""), "ok")
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
        return redirect(url_for("mecanico"))
    pend = (ManoObra.query.filter_by(pagado=False, anulado=False).order_by(ManoObra.fecha).all())
    pagos = PagoMecanico.query.order_by(PagoMecanico.fecha.desc()).limit(30).all()
    comisiones = (PagoMecanico.query.filter(PagoMecanico.anulado.is_(False), PagoMecanico.comision > 0)
                  .order_by(PagoMecanico.fecha.desc()).all())
    hoy = ahora()
    com_mes = sum(p.comision for p in comisiones if (p.fecha.year, p.fecha.month) == (hoy.year, hoy.month))
    return render_template("mecanico.html", comisiones=comisiones, com_mes=com_mes, pend=pend, pagos=pagos, total=sum(m.valor for m in pend), turno=turno_abierto())


@app.route("/ventas/<int:vid>/pide-factura", methods=["POST"])
@requiere("cajero")
def venta_pide_factura(vid):
    v = get_or_404(Venta, vid)
    f = request.form
    try:
        facturacion.pedir_factura(v, f.get("accion") != "quitar", f.get("documento"), f.get("email"))
        db.session.commit()
        flash("Listo: la venta quedó pendiente por facturar en la DIAN." if v.fe_pide
              else "La venta ya no está marcada para factura electrónica.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid) + "#fe")


@app.route("/ventas/<int:vid>/factura-dian", methods=["POST"])
@requiere("cajero")
def venta_factura_dian(vid):
    v = get_or_404(Venta, vid)
    f = request.form
    numero = re.sub(r"\s+", "", (f.get("fe_numero") or "")).upper()[:40]
    cufe = re.sub(r"\s+", "", (f.get("fe_cufe") or "")).lower()[:120]
    if f.get("accion") == "quitar":
        if not current_user.corrige:
            abort(403)
        v.fe_numero = v.fe_cufe = v.fe_fecha = v.fe_por_id = None
        db.session.commit()
        flash("Se quitó el registro de la factura electrónica de esta venta.", "ok")
        return redirect(url_for("venta_detalle", vid=vid))
    if f.get("accion") == "nota_credito":
        v.fe_nota_credito = numero or None
        db.session.commit()
        flash("Nota crédito registrada." if numero else "Se quitó la nota crédito.", "ok")
        return redirect(url_for("venta_detalle", vid=vid))
    if not numero:
        flash("Escribe el número de la factura que te dio la DIAN (ej. FE1234).", "err")
    elif Venta.query.filter(Venta.fe_numero == numero, Venta.id != v.id).first():
        otra = Venta.query.filter(Venta.fe_numero == numero, Venta.id != v.id).first()
        flash(f"La factura {numero} ya está registrada en la venta {otra.folio}.", "err")
    elif cufe and not re.fullmatch(r"[0-9a-f]{40,120}", cufe):
        flash("El CUFE no se ve bien: son letras (a-f) y números, normalmente 96 caracteres. Cópialo completo.", "err")
    else:
        if v.fe_numero and v.fe_numero != numero and not current_user.corrige:
            abort(403)
        v.fe_numero, v.fe_cufe = numero, cufe or None
        v.fe_fecha, v.fe_por_id = ahora(), current_user.id
        db.session.commit()
        flash(f"Venta {v.folio} marcada como facturada en la DIAN ({numero}).", "ok")
        if f.get("volver") == "lista":
            return redirect(url_for("facturacion_dian"))
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/ticket")
@requiere("cajero")
def venta_ticket(vid):
    v = get_or_404(Venta, vid)
    return render_template("ticket.html", v=v, publico=False, auto=request.args.get("imprimir") == "1")


@app.route("/ventas/<int:vid>/guia")
@requiere("cajero")
def venta_guia(vid):
    v = get_or_404(Venta, vid)
    if not v.contraentrega:
        flash("Primero llena los datos del envío contraentrega.", "err")
        return redirect(url_for("venta_detalle", vid=vid) + "#envio")
    formato = "hoja" if request.args.get("formato") == "hoja" else "tirilla"
    return render_template("guia.html", v=v, formato=formato, auto=request.args.get("imprimir") == "1",
                           cliente=v.cliente)


@app.route("/ventas/<int:vid>/descuento", methods=["POST"])
@requiere("cajero")
def venta_descuento(vid):
    v = get_or_404(Venta, vid)
    try:
        val = services.descuento_venta(v, current_user, n(request.form.get("valor")), request.form.get("motivo"))
        db.session.commit()
        flash(f"Descuento de {pesos(val)} aplicado. Nuevo total {pesos(v.total)} · debe {pesos(v.saldo)}.", "ok")
        try:
            avisar_cambio("Ventas", f"Descuento de {pesos(val)} en la venta {v.folio} ({v.cliente_nombre or 'cliente'})",
                          f"Nuevo total: {pesos(v.total)}\nMotivo: {request.form.get('motivo', '').strip()}", url_for("venta_detalle", vid=v.id))
            db.session.commit()
        except Exception:
            db.session.rollback()
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    if request.form.get("volver") == "cartera":
        return redirect(url_for("cartera"))
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/envio", methods=["POST"])
@requiere("cajero")
def venta_envio(vid):
    v = get_or_404(Venta, vid)
    f = request.form
    try:
        if f.get("quitar"):
            v.contraentrega = False
            db.session.commit()
            flash("Se quitó el envío contraentrega de la venta (el número de guía queda reservado).", "ok")
            return redirect(url_for("venta_detalle", vid=vid))
        # datos del destinatario: se corrigen en la venta y se guardan en el cliente si allá faltaban
        if (f.get("nombre") or "").strip():
            v.cliente_nombre = f.get("nombre").strip()[:140]
        if (f.get("telefono") or "").strip():
            v.cliente_tel = f.get("telefono").strip()[:40]
            if v.cliente and not v.cliente.telefono:
                v.cliente.telefono = v.cliente_tel
        if "documento" in f:
            v.cliente_doc = (f.get("documento") or "").strip()[:30] or None
            if v.cliente and v.cliente_doc and not v.cliente.documento:
                v.cliente.documento = v.cliente_doc
        services.marcar_contraentrega(v, {"ciudad": f.get("ciudad"), "direccion": f.get("direccion"), "nota": f.get("nota"),
                                          "mas_envio": bool(f.get("mas_envio")), "transportadora": f.get("transportadora"),
                                          "guia_externa": f.get("guia_externa")}, current_user)
        db.session.commit()
        flash(f"Guía {v.guia_folio} lista para imprimir.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid) + "#envio")


@app.route("/ventas/<int:vid>/anulacion")
@requiere("cajero")
def venta_anulacion_ticket(vid):
    v = get_or_404(Venta, vid)
    if not v.anulada:
        flash("Esa venta no está anulada.", "err")
        return redirect(url_for("venta_detalle", vid=vid))
    return render_template("ticket_anulacion.html", v=v, auto=request.args.get("imprimir") == "1")


@app.route("/r/<token>")
def recibo_publico(token):
    v = Venta.query.filter_by(token=token).first_or_404()
    return render_template("ticket.html", v=v, publico=True, auto=False)


@app.route("/ventas/<int:vid>/abono", methods=["POST"])
@requiere("cajero")
def venta_abono(vid):
    v = get_or_404(Venta, vid)
    medio = db.session.get(MedioPago, int(request.form.get("medio_id") or 0))
    try:
        if medio is None:
            raise ErrorNegocio("Elige el medio de pago.")
        valor = n(request.form.get("valor"))
        if turno_abierto() is None and not medio.es_efectivo:   # sin caja abierta, lo que llega por bancos entra directo a la caja mayor
            services.abono_directo_caja_mayor(v, current_user, valor, medio, request.form.get("referencia"))
        else:
            registrar_abono(v, current_user, valor, medio, request.form.get("referencia"))
        db.session.commit()
        flash(f"Abono de {pesos(valor)} a la venta {v.folio} ({v.cliente_nombre or 'cliente'}) registrado.", "ok")
        g.aviso_texto = (f"Medio: {medio.nombre}" + (f" · ref. {request.form.get('referencia')}" if request.form.get("referencia") else "")
                         + (f"\nSaldo pendiente: {pesos(v.saldo)}" if (v.saldo or 0) > 0.5 else "\nLa venta quedó pagada."))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/a-credito", methods=["POST"])
@requiere("cajero")
def venta_a_credito(vid):
    v = get_or_404(Venta, vid)
    try:
        cid = request.form.get("cliente_id")
        cliente = db.session.get(Cliente, int(cid)) if (cid or "").isdigit() else None
        motivo = request.form.get("motivo")
        quitado = services.pasar_a_credito(v, current_user, cliente, motivo)
        avisar_cambio("Ventas", f"{v.folio} pasó a crédito",
                      f"{v.cliente_nombre} · se quitaron {pesos(quitado)} de la caja\nMotivo: {motivo}\nSaldo: {pesos(v.saldo)}",
                      url_for("venta_detalle", vid=v.id))
        db.session.commit()
        flash(f"La venta {v.folio} quedó a crédito de {v.cliente_nombre}: debe {pesos(v.saldo)}. "
              f"Se quitaron {pesos(quitado)} de la caja (saca ese dinero del cajón si era efectivo).", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/abono/<int:pid>/reversar", methods=["POST"])
@requiere("cajero")
def venta_abono_reversar(vid, pid):
    v = get_or_404(Venta, vid)
    from models import PagoVenta
    p = get_or_404(PagoVenta, pid)
    if p.venta_id != v.id:
        abort(404)
    try:
        motivo = request.form.get("motivo")
        services.reversar_abono(p, current_user, motivo)
        avisar_cambio("Ventas", f"Abono reversado en {v.folio}",
                      f"{v.cliente_nombre or 'Cliente'} · {pesos(p.valor)} ({p.medio.nombre if p.medio else ''})\nMotivo: {motivo}"
                      f"\nSaldo pendiente: {pesos(v.saldo)}", url_for("venta_detalle", vid=v.id))
        db.session.commit()
        msg = f"Abono de {pesos(p.valor)} reversado. La venta vuelve a deber {pesos(v.saldo)}."
        if p.medio and p.medio.tipo == "efectivo":
            msg += f" Devuelve {pesos(p.valor)} en efectivo del cajón."
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/abono/<int:pid>/editar", methods=["POST"])
@requiere("cajero")
def venta_abono_editar(vid, pid):
    """Editar un abono de cliente: valor, medio de pago y referencia (lo puede hacer cualquier usuario)."""
    v = get_or_404(Venta, vid)
    from models import PagoVenta
    p = get_or_404(PagoVenta, pid)
    if p.venta_id != v.id:
        abort(404)
    f = request.form
    try:
        val = f.get("medio_id") or ""
        medio = db.session.get(MedioPago, int(val)) if val.isdigit() else None
        valor = round(n(f.get("valor")))
        nuevo, antes = services.editar_abono(p, current_user, valor, medio, f.get("referencia"), f.get("motivo"))
        ahora_txt = f"{pesos(nuevo.valor)} en {nuevo.medio.nombre}" + (f" · ref. {nuevo.referencia}" if nuevo.referencia else "")
        avisar_cambio("Ventas", f"Abono editado en {v.folio}",
                      f"{v.cliente_nombre or 'Cliente'}\nAntes: {antes}\nAhora: {ahora_txt}\nSaldo pendiente: {pesos(v.saldo)}",
                      url_for("venta_detalle", vid=v.id))
        db.session.commit()
        flash(f"Abono de {v.folio} corregido: {ahora_txt}. "
              + (f"El cliente sigue debiendo {pesos(v.saldo)}." if (v.saldo or 0) > 0.5 else "La venta quedó pagada."), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    volver = f.get("volver") or ""
    if volver.startswith("/") and not volver.startswith("//"):
        return redirect(volver)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/pago/<int:pid>/medio", methods=["POST"])
@requiere("cajero")
def venta_pago_medio(vid, pid):
    """Editar el medio de pago de un pago de la venta (efectivo, BOLD, Nequi…)."""
    v = get_or_404(Venta, vid)
    from models import PagoVenta
    p = get_or_404(PagoVenta, pid)
    if p.venta_id != v.id:
        abort(404)
    try:
        val = request.form.get("medio_id") or ""
        medio = db.session.get(MedioPago, int(val)) if val.isdigit() else None
        antes = services.cambiar_medio_pago_venta(p, current_user, medio)
        avisar_cambio("Ventas", f"Medio de pago cambiado en {v.folio}",
                      f"{pesos(p.valor)}: {antes} → {medio.nombre}", url_for("venta_detalle", vid=v.id))
        db.session.commit()
        msg = f"Pago de {pesos(p.valor)} pasado de {antes} a {medio.nombre}."
        mc = db.session.get(MovCaja, p.mov_caja_id) if p.mov_caja_id else None
        caja_abierta = bool(mc and mc.turno and mc.turno.abierto)
        if not caja_abierta:
            msg += (f" Era de una caja ya cerrada: la caja de hoy no cambia y el dinero queda en la caja mayor en {medio.nombre}."
                    + (" Guarda ese efectivo con la caja mayor, no en el cajón." if medio.es_efectivo else ""))
        elif antes.lower().startswith("efectivo"):
            msg += " Ese dinero ya no se cuenta en el cajón."
        elif medio.es_efectivo:
            msg += " Ahora ese dinero debe estar en el cajón."
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    volver = request.form.get("volver") or ""
    if volver.startswith("/") and not volver.startswith("//"):
        return redirect(volver)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/mano-obra", methods=["POST"])
@requiere("cajero")
def venta_mano_obra(vid):
    v = get_or_404(Venta, vid)
    f = request.form
    medio = medio_bold() if f.get("medio") == "bold" else services.efectivo()
    antes = v.mano_obra or 0
    try:
        val = services.fijar_mano_obra(v, current_user, n(f.get("valor")), medio)
        if current_user.rol != "admin":
            avisar_cambio("Ventas", f"Mano de obra de la venta {v.folio}: {pesos(antes)} → {pesos(val)}",
                          f"{current_user.nombre} · {medio.nombre if val else 'quitada'}", url_for("venta_detalle", vid=v.id), current_user)
        db.session.commit()
        flash((f"Mano de obra del mecánico de {pesos(val)} registrada en la venta {v.folio} ({medio.nombre})." if val
               else f"Mano de obra quitada de la venta {v.folio}.") + " Queda por pagar al mecánico." * bool(val), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    sig = request.form.get("next") or ""
    return redirect(sig if sig.startswith("/") and not sig.startswith("//") else url_for("venta_editar", vid=v.id))


@app.route("/ventas/<int:vid>/editar", methods=["GET", "POST"])
@requiere("cajero")
def venta_editar(vid):
    """Editar todo de una venta: cliente, repuestos, precios, cantidades y pagos (medio y valor)."""
    v = get_or_404(Venta, vid)
    sc = es_sin_control(v)
    if sc and not current_user.puede("admin") and v.fecha and v.fecha.date() != ahora().date():
        msg = "Las ventas sin control solo se pueden editar el mismo día en que se hicieron. Pídele el cambio al administrador."
        if request.method == "POST":
            return jsonify(ok=False, errores=[msg]), 400
        flash(msg, "err")
        return redirect(url_for("venta_detalle", vid=vid))
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        cli = db.session.get(Cliente, int(d["cliente_id"])) if str(d.get("cliente_id") or "").isdigit() else None
        temporales = []
        if sc and d.get("items") is not None:
            nuevos_items = []
            for x in d.get("items") or []:
                nm = " ".join(str(x.get("nombre") or "").upper().split())
                if len(nm) < 2:
                    return jsonify(ok=False, errores=["Escribe el nombre de cada repuesto."]), 400
                p = producto_sin_control(nm, round(n(x.get("precio"))))
                temporales.append(p)
                nuevos_items.append({"producto_id": p.id, "cantidad": x.get("cantidad"), "precio": x.get("precio")})
            for it in v.items:
                if it.producto and it.producto.origen == "sin_control":
                    it.producto.activo = True
                    temporales.append(it.producto)
            d["items"] = nuevos_items
        try:
            cambios = services.editar_venta(v, current_user, cli, d.get("cliente_nombre", ""), d.get("cliente_doc", ""),
                                            d.get("cliente_tel", ""), d.get("moto", ""), d.get("nota", ""),
                                            d.get("items"), d.get("pagos"),
                                            None if d.get("descuento") is None else n(d.get("descuento")),
                                            anular_compras=d.get("anular_compras") is True)
            for p in temporales:
                p.activo = False
            if cambios:
                avisar_cambio("Ventas", f"Venta {v.folio} editada por {current_user.nombre}", "\n".join(cambios[:15]),
                              url_for("venta_detalle", vid=v.id))
            db.session.commit()
            flash(f"Venta {v.folio} actualizada." if cambios else "No hubo cambios.", "ok")
            return jsonify(ok=True, url=url_for("venta_detalle", vid=v.id))
        except ErrorNegocio as e:
            db.session.rollback()
            return jsonify(ok=False, errores=e.errores), 400
    if v.anulada:
        flash("La venta está anulada: no se puede editar.", "err")
        return redirect(url_for("venta_detalle", vid=vid))
    medios = MedioPago.query.order_by(MedioPago.orden, MedioPago.id).all()
    items = [{"p": producto_json(it.producto), "cantidad": it.cantidad, "precio": round(it.precio), "arrastre": bool(it.arrastre)}
             for it in v.items if it.producto]
    compras = [{"folio": f"C-{c.numero:05d}", "total": round(c.total), "pids": [it.producto_id for it in c.items]}
               for c in services.compras_de_venta(v)] if any(x["arrastre"] for x in items) else []
    pagos = [{"id": pg.id, "medio_id": pg.medio_id, "valor": round(pg.valor), "referencia": pg.referencia or "", "tipo": pg.tipo,
              "fecha": pg.fecha.strftime("%d/%m %I:%M %p")} for pg in v.pagos if not pg.anulado]
    bloqueo = ("tiene devoluciones del cliente" if v.devuelto else "ya tiene factura electrónica" if v.fe_cufe
               else "tiene un descuento dado después de la venta" if v.desc_extra
               else "tiene repuestos por surtir o servicios"
               if any(it.por_surtir or (it.producto and it.producto.servicio and it.producto.origen != "sin_control")
                      for it in v.items)
               else "")
    return render_template("venta_editar.html", v=v, medios=medios, items=items, pagos=pagos, bloqueo="" if sc else bloqueo, sin_control=sc, compras=compras,
                           cliente=cliente_json(v.cliente) if v.cliente else None, turno=turno_abierto())


@app.route("/ventas/<int:vid>/anular", methods=["POST"])
@requiere("cajero")
def venta_anular(vid):
    v = get_or_404(Venta, vid)
    try:
        efectivo = sum(p.valor for p in v.pagos if not p.anulado and p.medio and p.medio.tipo == "efectivo")
        anular_venta(v, current_user, request.form.get("motivo"))
        db.session.commit()
        msg = f"Venta {v.folio} anulada: el inventario y la caja quedaron corregidos."
        if efectivo > 0:
            msg += f" Devuelve {pesos(efectivo)} en efectivo del cajón."
        flash(msg, "ok")
        # se imprime el comprobante de anulación; al imprimir, el driver abre el cajón
        session["imprimir"] = url_for("venta_anulacion_ticket", vid=v.id)
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/devolucion/<int:did>/dinero", methods=["POST"])
@requiere("cajero")
def venta_devolucion_dinero(vid, did):
    from models import Devolucion
    d = get_or_404(Devolucion, did)
    if d.venta_id != vid:
        abort(404)
    medio = db.session.get(MedioPago, int(request.form.get("medio_id") or 0))
    try:
        if medio is None:
            raise ErrorNegocio("Elige en qué medio se le entregó el dinero.")
        mayor = request.form.get("desde") == "mayor"
        val = services.devolucion_a_dinero(d, current_user, medio, n(request.form.get("valor")) or None,
                                           desde="mayor" if mayor else "caja",
                                           confirmar_efectivo=bool(request.form.get("confirmar_efectivo")))
        db.session.commit()
        flash(f"Corregido: salieron {pesos(val)} en {medio.nombre} de la {'caja mayor' if mayor else 'caja del día'} "
              f"y la deuda del cliente volvió a subir. Saldo ahora: {pesos(d.venta.saldo)}.", "ok")
        if medio.tipo == "efectivo" and not mayor:
            session["abrir_cajon"] = True
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/devolucion", methods=["POST"])
@requiere("cajero")
def venta_devolucion(vid):
    v = get_or_404(Venta, vid)
    cantidades = {}
    for it in v.items:
        q = n(request.form.get(f"dev_{it.id}"))
        if q > 0:
            cantidades[it.id] = q
    como_pago = request.form.get("medio_id") == "como_pago"
    medio = None if como_pago else db.session.get(MedioPago, int(request.form.get("medio_id") or 0))
    try:
        if medio is None and not como_pago:
            raise ErrorNegocio("Elige cómo se devuelve el dinero.")
        modo = request.form.get("modo") or ""
        if modo not in ("saldo", "dinero", "auto"):
            if any(it.credito for it in v.items):
                modo = "auto"   # se sabe qué se llevó a crédito y qué pagó
            elif v.saldo > 0.5 and (v.pagado or 0) > 0.5:
                raise ErrorNegocio("Esta venta tiene una parte pagada y otra a crédito: elige si se le entrega "
                                   "el dinero o se descuenta de lo que debe.")
            else:
                modo = "saldo"
        d = devolver(v, current_user, cantidades, medio, request.form.get("motivo"), modo=modo,
                     desde="mayor" if request.form.get("desde") == "mayor" else "caja",
                     confirmar_efectivo=bool(request.form.get("confirmar_efectivo")))
        db.session.commit()
        msg = f"Devolución registrada por {pesos(d.valor)}."
        if d.reembolso:
            msg += " Se le devuelven " + " + ".join(f"{pesos(v)} en {m.nombre}" + (" (caja mayor)" if may else " (cajón)")
                                                   for m, v, may in d.reembolsos) + "."
            if any(m.tipo == "efectivo" and not may for m, _, may in d.reembolsos):
                session["abrir_cajon"] = True   # se abre el cajón para sacar el reembolso
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/cartera")
@requiere("cajero")
def cartera():
    tipo = request.args.get("tipo") or ""
    todas = Venta.query.filter_by(estado="credito").order_by(Venta.fecha).all()
    n_tipo = {"credito": sum(1 for v in todas if not v.contraentrega), "contraentrega": sum(1 for v in todas if v.contraentrega)}
    vs = [v for v in todas if (tipo != "credito" or not v.contraentrega) and (tipo != "contraentrega" or v.contraentrega)]
    # ventas que se cobraron con el medio «Crédito contraentrega»: quedaron «pagadas» pero la transportadora aún no paga
    from models import PagoVenta as _PV
    ce_medios = [m.id for m in MedioPago.query.all() if "contraentrega" in (m.nombre or "").lower()]
    ce_pagos = []
    if ce_medios and tipo != "credito":
        ce_pagos = (_PV.query.join(Venta, _PV.venta_id == Venta.id)
                    .filter(_PV.medio_id.in_(ce_medios), _PV.anulado.is_(False), Venta.estado != "anulada")
                    .order_by(_PV.fecha).all())
    medios_pago = [m for m in MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all() if m.id not in ce_medios and not m.wompi]
    from models import GastoPendiente as _GP
    por_verificar = {g.venta_id: g for g in _GP.query.filter(_GP.estado == "pendiente", _GP.tipo == "ingreso", _GP.venta_id.isnot(None)).all()}
    hoy = ahora().date()
    por_cliente = defaultdict(lambda: {"saldo": 0, "ventas": [], "vencido": 0})
    for v in vs:
        k = v.cliente_id or 0
        d = por_cliente[k]
        d["cliente"] = v.cliente
        d["nombre"] = v.cliente_nombre
        d["saldo"] += v.saldo
        d["ventas"].append(v)
        if v.vence and v.vence < hoy:
            d["vencido"] += v.saldo
    filas = sorted(por_cliente.values(), key=lambda d: -d["saldo"])
    for d in filas:
        c = d.get("cliente")
        d["wa"] = wa_link(c.telefono if c else "", f"Hola {d['nombre']}, te saluda {config().nombre}. "
                          f"Te recordamos que tienes un saldo pendiente de {pesos(d['saldo'])}. ¡Gracias!") if c and c.telefono else ""
    return render_template("cartera.html", filas=filas, total=sum(d["saldo"] for d in filas),
                           vencido=sum(d["vencido"] for d in filas), hoy=hoy, tipo=tipo, n_tipo=n_tipo,
                           ce_pagos=ce_pagos, ce_total=sum(p.valor or 0 for p in ce_pagos), medios_pago=medios_pago,
                           turno=turno_abierto(), por_verificar=por_verificar)


@app.route("/cartera/contraentrega/<int:vid>/pago", methods=["POST"])
@requiere("cajero")
def cartera_ce_pago(vid):
    """La transportadora pagó una contraentrega. Por BOLD/transferencia queda por verificar en «Por aprobar»;
    en efectivo se registra de una vez."""
    from models import PagoVenta
    v = get_or_404(Venta, vid)
    f = request.form
    volver = f.get("volver") or url_for("cartera", tipo="contraentrega")
    try:
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
        if medio is None:
            raise ErrorNegocio("Elige por dónde pagó la transportadora.")
        pid = f.get("pago_id") or ""
        pago = db.session.get(PagoVenta, int(pid)) if pid.isdigit() else None
        if pago is not None and pago.venta_id != v.id:
            abort(404)
        if medio.es_efectivo:
            if pago is not None:
                services.cambiar_medio_pago_venta(pago, current_user, medio)
                msg = f"{v.folio}: {pesos(pago.valor)} pasó de contraentrega a efectivo en la caja mayor. Guarda ese efectivo con la caja mayor."
            else:
                registrar_abono(v, current_user, n(f.get("valor")), medio, f.get("referencia"))
                msg = f"Abono en efectivo de {pesos(n(f.get('valor')))} a {v.folio} registrado."
        else:
            gp = services.reportar_pago_por_verificar(v, current_user, n(f.get("valor")), medio, f.get("referencia"), pago)
            avisar_cambio("Cartera", f"Contraentrega {v.folio} por verificar en {medio.nombre}",
                          f"{v.cliente_nombre or ''} · {pesos(gp.valor)}\nVerifica en {medio.nombre} y apruébalo en «Por aprobar».",
                          url_for("gastos_pendientes") + "#gp-")
            msg = (f"⏳ {v.folio}: {pesos(gp.valor)} por {medio.nombre} quedó PENDIENTE POR VERIFICAR. "
                   f"Cuando confirmes en {medio.nombre} que llegó, apruébalo en «Por aprobar».")
        db.session.commit()
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(volver if volver.startswith("/") and not volver.startswith("//") else url_for("cartera"))


def _abonos_periodo():
    from models import PagoVenta
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    q = (PagoVenta.query.join(Venta, PagoVenta.venta_id == Venta.id)
         .filter(PagoVenta.tipo == "abono", PagoVenta.anulado.is_(False), PagoVenta.fecha >= ini, PagoVenta.fecha < fin))
    medio_id = request.args.get("medio") or ""
    if medio_id.isdigit():
        q = q.filter(PagoVenta.medio_id == int(medio_id))
    texto = (request.args.get("q") or "").strip()
    if texto:
        q = q.filter(or_(Venta.cliente_nombre.ilike(f"%{texto}%"), Venta.cliente_doc.ilike(f"%{texto}%")))
    pagos = q.order_by(PagoVenta.fecha).all()
    usuarios = {u.id: u.nombre for u in Usuario.query.all()}
    filas = [{"p": p, "v": db.session.get(Venta, p.venta_id), "usuario": usuarios.get(p.usuario_id, "—")} for p in pagos]
    por_medio = defaultdict(lambda: [0, 0.0])
    for f in filas:
        por_medio[f["p"].medio.nombre][0] += 1
        por_medio[f["p"].medio.nombre][1] += f["p"].valor
    return desde, hasta, medio_id, texto, filas, sorted(por_medio.items(), key=lambda kv: -kv[1][1])


@app.route("/cartera/abonos")
@requiere("cajero")
def cartera_abonos():
    desde, hasta, medio_id, texto, filas, por_medio = _abonos_periodo()
    return render_template("cartera_abonos.html", desde=desde, hasta=hasta, medio_id=medio_id, texto=texto, filas=filas,
                           por_medio=por_medio, total=sum(f["p"].valor for f in filas),
                           clientes=len({(f["v"].cliente_id or f["v"].cliente_nombre) for f in filas}),
                           medios=MedioPago.query.order_by(MedioPago.orden).all())


@app.route("/cartera/abonos/excel")
@requiere("cajero")
def cartera_abonos_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    desde, hasta, _, _, filas, por_medio = _abonos_periodo()
    wb = Workbook()
    ws = wb.active
    ws.title = "Abonos"
    ws.append([f"{config().nombre} · Abonos de cartera del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    enc = ["Fecha", "Venta", "Cliente", "Documento", "Medio", "Referencia", "Recibió", "Valor abono", "Saldo actual"]
    ws.append(enc)
    for c in ws[3]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="0B0A07")
    for f in filas:
        p, v = f["p"], f["v"]
        ws.append([p.fecha, v.folio, v.cliente_nombre or "", v.cliente_doc or "", p.medio.nombre, p.referencia or "",
                   f["usuario"], p.valor, v.saldo])
    fin = ws.max_row
    ws.append(["Total", "", "", "", "", "", "", f"=SUM(H4:H{fin})" if fin >= 4 else 0, ""])
    ws.cell(ws.max_row, 1).font = Font(bold=True); ws.cell(ws.max_row, 8).font = Font(bold=True)
    ws.append([])
    ws.append(["Por medio de pago"]); ws.cell(ws.max_row, 1).font = Font(bold=True)
    for nombre, (num, val) in por_medio:
        ws.append([nombre, f"{num} abonos", "", "", "", "", "", val])
    for r in ws.iter_rows(min_row=4):
        r[0].number_format = "dd/mm/yyyy hh:mm"
        for c in (r[7], r[8]):
            c.number_format = '"$" #,##0'
    for col, w in zip("ABCDEFGHI", (17, 10, 28, 14, 14, 16, 16, 14, 14)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A4"
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"abonos_{desde:%Y%m%d}_{hasta:%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/cuentas-por-pagar")
@requiere("cajero", "bodega")
def cuentas_por_pagar():
    """Lo que se le debe a cada proveedor: compras a crédito con saldo, agrupadas por proveedor."""
    hoy = ahora().date()
    solo_vencidas = request.args.get("f") == "vencidas"
    filas = _cxp_filas(hoy, solo_vencidas)
    for d in filas:
        for c in d["compras"]:
            services.sincronizar_items_pagados(c)
    saldos_mayor = services.saldos_caja_mayor()
    from models import MovCajaMayor
    mayor = {(mm.ref_id, round(mm.valor), mm.medio_id) for mm in MovCajaMayor.query.filter_by(origen="pago_compra", anulado=False).all()}
    ini, _ = rango_dt(hoy - timedelta(days=45), hoy)
    recientes = []
    from sqlalchemy.orm import contains_eager
    for pg in (PagoCompra.query.join(Compra).options(contains_eager(PagoCompra.compra).selectinload(Compra.proveedor)).filter(Compra.anulada.is_(False), PagoCompra.fecha >= ini)
               .order_by(PagoCompra.fecha.desc(), PagoCompra.id.desc()).limit(80).all()):
        pg._fuente = services.fuente_pago_compra(pg, mayor)
        recientes.append(pg)
    sin_caja = [pg for pg in PagoCompra.query.join(Compra).filter(Compra.anulada.is_(False), PagoCompra.desde_caja.is_(False),
                                                                   PagoCompra.medio_id.isnot(None), PagoCompra.concepto.is_(None),
                                                                   PagoCompra.mov_mayor_id.is_(None)).all()
                if services.fuente_pago_compra(pg, mayor) == "ninguna"]
    return render_template("cuentas_por_pagar.html", filas=filas, hoy=hoy, solo_vencidas=solo_vencidas,
                           recientes=recientes, sin_caja=sin_caja,
                           medios=MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all(), turno=turno_abierto(),
                           saldos_mayor={k: v["saldo"] for k, v in saldos_mayor.items()},
                           proveedores_pago=Proveedor.query.order_by(Proveedor.nombre).all(),
                           socios_pago=Socio.query.order_by(Socio.nombre).all(), mes_ini=hoy.replace(day=1),
                           total=sum(d["saldo"] for d in filas), vencido=sum(d["vencido"] for d in filas),
                           pronto=sum(d["pronto"] for d in filas), num_compras=sum(len(d["compras"]) for d in filas))


def _cxp_filas(hoy, solo_vencidas=False):
    compras = [c for c in Compra.query.options(*carga_compras()).filter(Compra.anulada.is_(False), Compra.pagado < Compra.total)
               .order_by(Compra.vence.is_(None), Compra.vence, Compra.fecha).all() if (c.saldo or 0) > 0.5]
    por_prov = defaultdict(lambda: {"saldo": 0.0, "vencido": 0.0, "pronto": 0.0, "compras": [], "proximo": None})
    for c in compras:
        vencida = bool(c.vence and c.vence < hoy)
        if solo_vencidas and not vencida:
            continue
        d = por_prov[("s", c.socio_id) if c.socio_id else (c.proveedor_id or 0)]
        d["proveedor"] = None if c.socio_id else c.proveedor
        d["socio"] = c.socio
        d["saldo"] += c.saldo
        d["compras"].append(c)
        if vencida:
            d["vencido"] += c.saldo
        elif c.vence and (c.vence - hoy).days <= 7:
            d["pronto"] += c.saldo
        if c.vence and (d["proximo"] is None or c.vence < d["proximo"]):
            d["proximo"] = c.vence
        d["clave"] = f"s{c.socio_id}" if c.socio_id else str(c.proveedor_id or 0)
    return sorted(por_prov.values(), key=lambda d: (bool(d.get("socio")), -d["vencido"], -d["saldo"]))


@app.route("/cuentas-por-pagar/pagar", methods=["POST"])
@requiere("bodega")
def cuentas_por_pagar_pagar():
    """Pago de varias compras a la vez (con ítems elegidos) y con varios medios / cajas."""
    f = request.form
    try:
        selecciones = []
        for cid in f.getlist("compra"):
            c = db.session.get(Compra, int(cid)) if cid.isdigit() else None
            if c is None:
                continue
            ids = [int(x) for x in f.getlist(f"items_{c.id}") if x.isdigit()]
            todos = {it.id for it in c.items}
            selecciones.append((c, ids if ids and set(ids) != todos else None))
        pagos = []
        for i in range(int(f.get("n_pagos") or 0)):
            mid = f.get(f"p{i}_medio") or ""
            pagos.append((db.session.get(MedioPago, int(mid)) if mid.isdigit() else None, f.get(f"p{i}_fuente"), n(f.get(f"p{i}_valor"))))
        if any(fu == "caja" for _, fu, v in pagos if v) and turno_abierto() is None:
            raise ErrorNegocio("No hay caja abierta: elige la caja mayor o abre la caja.")
        sop = leer_soporte(request.files.get("soporte"))
        res = services.pagar_compras(current_user, selecciones, pagos, sop)
        avisar_cambio("Compras", "Pago a proveedores", res, url_for("cuentas_por_pagar"))
        db.session.commit()
        flash(res, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("cuentas_por_pagar"))


@app.route("/cuentas-por-pagar/pago/<int:pid>/a-caja-mayor", methods=["POST"])
@requiere("admin")
def pago_compra_a_mayor(pid):
    pg = get_or_404(PagoCompra, pid)
    try:
        res = services.pago_compra_a_caja_mayor(pg, current_user)
        avisar_cambio("Caja mayor", "Pago a proveedor descontado de la caja mayor", res, url_for("caja_mayor"))
        db.session.commit()
        flash(res, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or (url_for("cuentas_por_pagar") + "#pagos-recientes"))


@app.route("/cuentas-por-pagar/pagos.<fmt>")
@requiere("cajero", "bodega")
def cuentas_por_pagar_pagos(fmt):
    """Reporte de los pagos ya hechos a proveedores (todos o uno), en PDF o Excel, por rango de fechas."""
    import exportar
    from models import MovCajaMayor
    hoy = ahora().date()
    desde = _fecha(request.args.get("desde"), hoy.replace(day=1))
    hasta = _fecha(request.args.get("hasta"), hoy)
    ini, fin = rango_dt(desde, hasta)
    q = (PagoCompra.query.join(Compra).filter(Compra.anulada.is_(False), PagoCompra.fecha >= ini, PagoCompra.fecha < fin)
         .order_by(PagoCompra.fecha, PagoCompra.id))
    clave = request.args.get("p") or ""
    if clave.startswith("s") and clave[1:].isdigit():
        q = q.filter(Compra.socio_id == int(clave[1:]))
    elif clave.isdigit():
        q = q.filter(Compra.proveedor_id == int(clave), Compra.socio_id.is_(None))
    from models import Usuario
    usuarios = {u.id: u.nombre for u in Usuario.query.all()}
    mayor = {(mm.ref_id, round(mm.valor), mm.medio_id) for mm in MovCajaMayor.query.filter_by(origen="pago_compra", anulado=False).all()}
    grupos = {}
    for pg in q.all():
        c = pg.compra
        pg._fuente = {"caja": "Caja del día", "mayor": "Caja mayor", "otro": "", "ninguna": "Ninguna caja"}[services.fuente_pago_compra(pg, mayor)]
        pg._usuario = usuarios.get(pg.usuario_id, "")
        if c.socio_id:
            k, nombre, nit = f"s{c.socio_id}", f"{c.socio.nombre} (socio)", ""
        else:
            k = str(c.proveedor_id or 0)
            nombre, nit = (c.proveedor.nombre, c.proveedor.nit) if c.proveedor else ("Sin proveedor", "")
        grupos.setdefault(k, [nombre, nit, []])[2].append(pg)
    lista = sorted((tuple(v) for v in grupos.values()), key=lambda g: -sum(p.valor or 0 for p in g[2]))
    nombre = lista[0][0] if clave and lista else "todos"
    titulo = f"Pagos hechos · {nombre}" if clave and lista else "Pagos hechos a proveedores"
    archivo = re.sub(r"[^A-Za-z0-9]+", "_", normalizar(f"Pagos {nombre}")).strip("_") + f"_{desde:%Y%m%d}_{hasta:%Y%m%d}"
    if fmt == "xlsx":
        return send_file(exportar.pagos_prov_excel(lista, desde, hasta, config(), titulo), as_attachment=True, download_name=archivo + ".xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if fmt == "pdf":
        buf = exportar.pagos_prov_pdf(lista, desde, hasta, config(), os.path.join(app.root_path, "static", "logo.webp"), titulo, current_user.nombre)
        return send_file(buf, as_attachment=False, download_name=archivo + ".pdf", mimetype="application/pdf")
    abort(404)


@app.route("/cuentas-por-pagar/reporte.<fmt>")
@requiere("cajero", "bodega")
def cuentas_por_pagar_reporte(fmt):
    """Reporte de cuentas por pagar en PDF o Excel: todos los proveedores o uno (?p=<id> · ?p=s<socio>)."""
    import exportar
    hoy = ahora().date()
    solo_vencidas = request.args.get("f") == "vencidas"
    filas = _cxp_filas(hoy, solo_vencidas)
    clave = request.args.get("p")
    if clave:
        filas = [d for d in filas if d["clave"] == clave]
        if not filas:
            flash("Ese proveedor no tiene saldo pendiente.", "warn")
            return redirect(url_for("cuentas_por_pagar"))
        nombre = exportar._cxp_nombre(filas[0])
        titulo = f"Estado de cuenta · {nombre}"
    else:
        nombre = "todos"
        titulo = "Cuentas por pagar" + (" · solo vencidas" if solo_vencidas else "")
    archivo = re.sub(r"[^A-Za-z0-9]+", "_", normalizar(f"CxP {nombre}")).strip("_") + f"_{hoy:%Y%m%d}"
    if fmt == "xlsx":
        return send_file(exportar.cxp_excel(filas, hoy, config(), titulo), as_attachment=True, download_name=archivo + ".xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if fmt == "pdf":
        buf = exportar.cxp_pdf(filas, hoy, config(), os.path.join(app.root_path, "static", "logo.webp"), titulo, current_user.nombre)
        return send_file(buf, as_attachment=False, download_name=archivo + ".pdf", mimetype="application/pdf")
    abort(404)


# =================================================================== caja
DENOMINACIONES = [100000, 50000, 20000, 10000, 5000, 2000, 1000, 500, 200, 100, 50]


@app.route("/caja")
@requiere("cajero")
def caja():
    if usa_caja_facil() and not request.args.get("completa"):
        return redirect(url_for("caja_facil"))
    t = turno_abierto()
    r = resumen_turno(t) if t else None
    ultimo = Turno.query.filter_by(estado="cerrado").order_by(Turno.id.desc()).first()
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    proveedores = Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all()
    compras_pend = [c for c in Compra.query.options(db.selectinload(Compra.proveedor)).filter(Compra.anulada.is_(False)).order_by(Compra.fecha).all() if c.saldo > 0.5]
    traslado = services.sugerido_traslado(t, config().caja_base_meta) if t else []
    from models import MOTIVOS_AJUSTE_CAJA
    import json as _json
    try:
        conteo = _json.loads(t.conteo_guardado) if t is not None and t.conteo_guardado else None
    except ValueError:
        conteo = None
    return render_template("caja.html", t=t, r=r, ultimo=ultimo, medios=medios, denominaciones=DENOMINACIONES, traslado=traslado, motivos_ajuste=MOTIVOS_AJUSTE_CAJA,
                           conteo=conteo,
                           proveedores=proveedores, compras_pend=compras_pend, cats_menor=CATEGORIAS_CAJA_MENOR)


@app.route("/caja/abrir", methods=["POST"])
@requiere("cajero")
def caja_abrir():
    try:
        abrir_turno(current_user, n(request.form.get("base")), request.form.get("nota"))
        db.session.commit()
        flash("Caja abierta. ¡Buenas ventas!", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("caja"))


@app.route("/caja/movimiento", methods=["POST"])
@requiere("cajero")
def caja_movimiento():
    f = request.form
    tipo = f.get("tipo")
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0))
    concepto = (f.get("concepto") or "").strip()
    vale = None
    try:
        if tipo not in ("ingreso", "egreso"):
            raise ErrorNegocio("Elige si es entrada o salida de dinero.")
        if medio is None:
            raise ErrorNegocio("Elige el medio.")
        valor = n(f.get("valor"))
        if tipo == "ingreso":
            if len(concepto) < 3:
                raise ErrorNegocio("Escribe el concepto (ej. base extra, préstamo del dueño).")
            mov_caja("ingreso", valor, medio, concepto, "manual", None, current_user.id)
        else:
            prov = db.session.get(Proveedor, int(f.get("proveedor_id") or 0)) if (f.get("proveedor_id") or "").isdigit() else None
            compra = db.session.get(Compra, int(f.get("compra_id") or 0)) if (f.get("compra_id") or "").isdigit() else None
            if compra and prov and compra.proveedor_id != prov.id:
                raise ErrorNegocio("Esa compra es de otro proveedor.")
            sop = leer_soporte(request.files.get("soporte")) if compra and f.get("clase") == "proveedor" else None
            m = services.egreso_caja(current_user, f.get("clase"), valor, medio, concepto, proveedor=prov, compra=compra,
                                     categoria=f.get("categoria"), beneficiario=f.get("beneficiario"))
            if sop:
                poner_soporte(compra.pagos[-1], sop)
            if m is not None and getattr(m, "vale", None):
                vale = m.id
        db.session.commit()
        flash("Movimiento registrado." + (" Imprime el vale y hazlo firmar." if vale else ""), "ok")
        if vale:
            return redirect(url_for("caja_vale", mid=vale))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja"))


# ============================================================ caja mayor
@app.route("/caja/traslado", methods=["POST"])
@requiere("cajero")
def caja_traslado():
    """Pasa a la caja mayor lo que sobra de la caja diaria (efectivo sobre la base, Nequi, transferencias…)."""
    f = request.form
    valores = {}
    for k, v in f.items():
        if k.startswith("tras_") and k[5:].isdigit():
            valores[int(k[5:])] = n(v)
    try:
        hechos = services.trasladar_a_caja_mayor(current_user, valores, f.get("nota"))
        db.session.commit()
        flash("Pasaste a la caja mayor " + " · ".join(f"{m.medio.nombre} {pesos(m.valor)}" for m in hechos)
              + f" (total {pesos(sum(m.valor for m in hechos))}).", "ok")
        g.aviso_texto = f"Desde la caja #{hechos[0].turno.numero if hechos[0].turno else ''}"
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja") + "#traslado")


@app.route("/caja-mayor")
@requiere("cajero")
def caja_mayor():
    from models import MovCajaMayor, CATEGORIAS_CAJA_MAYOR
    saldos = services.saldos_caja_mayor()
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    filas = [{"medio": m, **saldos.get(m.id, {"entradas": 0.0, "salidas": 0.0, "saldo": 0.0})} for m in medios]
    filas += [{"medio": d["medio"], **d} for mid, d in saldos.items() if all(m.id != mid for m in medios)]
    movs = MovCajaMayor.query.order_by(MovCajaMayor.fecha.desc(), MovCajaMayor.id.desc()).limit(300).all()
    from models import MOTIVOS_AJUSTE_CAJA, CATEGORIAS_GASTO
    compras_pend = [c for c in Compra.query.options(db.selectinload(Compra.proveedor)).filter(Compra.anulada.is_(False), Compra.pagado < Compra.total)
                    .order_by(Compra.vence.is_(None), Compra.vence, Compra.fecha).all() if (c.saldo or 0) > 0.5]
    t_ab = turno_abierto()
    por_pasar = [x for x in services.sugerido_traslado(t_ab, config().caja_base_meta or 0) if x["sugerido"] > 0] if t_ab else []
    es_cred = lambda m: "credito" in (m.nombre or "").lower().replace("é", "e")   # medio «Crédito contraentrega»
    cred_v = [v for v in Venta.query.filter_by(estado="credito").all() if v.saldo > 0.5]
    tarjetas = {
        "bancos": [x for x in filas if not x["medio"].es_efectivo and not es_cred(x["medio"]) and x["saldo"]],
        "contra_medio": [x for x in filas if not x["medio"].es_efectivo and es_cred(x["medio"]) and x["saldo"]],
        "credito": sum(v.saldo for v in cred_v if not v.contraentrega), "n_credito": sum(1 for v in cred_v if not v.contraentrega),
        "contra": sum(v.saldo for v in cred_v if v.contraentrega), "n_contra": sum(1 for v in cred_v if v.contraentrega),
    }
    # para el botón «Editar» de lo que se corrige en otro lado: venta del abono o de la venta que entró por bancos
    ids_mc = [m.ref_id for m in movs if m.origen == "traslado" and m.categoria == "directo" and m.ref_id]
    venta_de = {}
    if ids_mc:
        for mc in MovCaja.query.filter(MovCaja.id.in_(ids_mc)).all():
            if mc.origen in ("venta", "abono", "mano_obra") and mc.ref_id:
                venta_de[mc.id] = mc.ref_id
    from models import PagoVenta as _PV
    ids_ab = [m.ref_id for m in movs if m.origen == "abono" and m.ref_id]
    abono_venta = {p.id: p.venta_id for p in _PV.query.filter(_PV.id.in_(ids_ab)).all()} if ids_ab else {}
    edit_gasto = {m.id: services.partes_gasto_mayor(m) for m in movs if m.origen == "gasto" and not m.gmf_de_id}
    return render_template("caja_mayor.html", filas=filas, total=sum(x["saldo"] for x in filas), movs=movs, tj=tarjetas,
                           venta_de=venta_de, abono_venta=abono_venta, edit_gasto=edit_gasto, cats_ingreso=ingresos_caja_facil(),
                           total_efectivo=sum(x["saldo"] for x in filas if x["medio"].es_efectivo),
                           total_bancos=sum(x["saldo"] for x in filas if not x["medio"].es_efectivo), por_pasar=por_pasar,
                           medios=medios, categorias=CATEGORIAS_CAJA_MAYOR, t=turno_abierto(), compras_pend=compras_pend,
                           cats_gasto=CATEGORIAS_GASTO, motivos_ajuste=MOTIVOS_AJUSTE_CAJA, hoy=ahora().date(),
                           denominaciones=DENOMINACIONES, conteo=_conteo_mayor())


def _conteo_mayor():
    import json as _json
    try:
        return _json.loads(config().conteo_mayor) if config().conteo_mayor else None
    except ValueError:
        return None


@app.route("/caja-mayor/conteo", methods=["POST"])
@requiere("cajero")
def caja_mayor_conteo():
    """Guarda el conteo de billetes y monedas del efectivo de la caja mayor (no mueve plata)."""
    import json as _json
    cfg = config()
    d = request.get_json(silent=True) or {}
    cant = {str(int(k)): max(int(n(v)), 0) for k, v in (d.get("cantidades") or {}).items()
            if str(k).isdigit() and int(k) in DENOMINACIONES and n(v)}
    if not cant and not (d.get("nota") or "").strip():
        cfg.conteo_mayor = None
        db.session.commit()
        return jsonify(ok=True, borrado=True)
    hora = ahora()
    total = sum(int(k) * v for k, v in cant.items())
    esperado = sum(x["saldo"] for x in services.saldos_caja_mayor().values() if x["medio"].es_efectivo)
    cfg.conteo_mayor = _json.dumps({"cantidades": cant, "nota": (d.get("nota") or "")[:500], "por": current_user.nombre,
                                    "hora": hora.strftime("%d/%m/%Y %I:%M %p").lower(), "total": total, "esperado": round(esperado)})
    db.session.commit()
    return jsonify(ok=True, total=total, hora=hora.strftime("%d/%m %I:%M %p").lower(), por=current_user.nombre)


ORIGEN_MAYOR = {("entrada", "traslado"): "Traslado desde la caja diaria", ("entrada", "manual"): "Entrada manual",
                ("entrada", "ajuste"): "Ajuste (entrada)", ("salida", "pago_compra"): "Pago a proveedor",
                ("salida", "gasto"): "Gasto", ("salida", "manual"): "Salida / pago", ("salida", "devolucion"): "Devuelto a la caja diaria",
                ("salida", "dev_venta"): "Devolución a cliente", ("salida", "ajuste"): "Ajuste (salida)",
                ("entrada", "abono"): "Abono de cliente (sin caja abierta)"}


def _reporte_mayor():
    from models import MovCajaMayor
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    medio_id = request.args.get("medio") or ""
    tipo = request.args.get("tipo") or ""
    base = MovCajaMayor.query.filter(MovCajaMayor.anulado.is_(False))
    if medio_id.isdigit():
        base = base.filter(MovCajaMayor.medio_id == int(medio_id))
    previos = base.filter(MovCajaMayor.fecha < ini).all()
    del_periodo = base.filter(MovCajaMayor.fecha >= ini, MovCajaMayor.fecha < fin).order_by(MovCajaMayor.fecha, MovCajaMayor.id).all()
    medios = {}
    def fila(m):
        return medios.setdefault(m.medio_id, {"medio": m.medio, "inicial": 0.0, "traslados": 0.0, "otras": 0.0,
                                              "salidas": 0.0, "final": 0.0})
    for m in previos:
        fila(m)["inicial"] += m.valor if m.tipo == "entrada" else -m.valor
    for m in del_periodo:
        d = fila(m)
        if m.tipo == "entrada":
            d["traslados" if m.origen == "traslado" else "otras"] += m.valor
        else:
            d["salidas"] += m.valor
    for d in medios.values():
        d["final"] = d["inicial"] + d["traslados"] + d["otras"] - d["salidas"]
    por_concepto = defaultdict(lambda: [0, 0.0])
    for m in del_periodo:
        k = ORIGEN_MAYOR.get((m.tipo, m.origen), m.origen)
        if m.origen == "traslado" and m.categoria == "directo":
            k = "Ventas y abonos por bancos (directo)"
        if m.tipo == "salida" and m.origen == "manual" and m.categoria:
            k = m.categoria
        por_concepto[(m.tipo, k)][0] += 1
        por_concepto[(m.tipo, k)][1] += m.valor
    # lista con saldo corrido (por medio)
    corrido = {mid: d["inicial"] for mid, d in medios.items()}
    lista = []
    for m in del_periodo:
        corrido[m.medio_id] += m.valor if m.tipo == "entrada" else -m.valor
        tipo_m = "traslados" if m.tipo == "entrada" and m.origen == "traslado" else ("salidas" if m.tipo == "salida" else "entradas")
        if tipo and tipo != tipo_m:
            continue
        lista.append({"m": m, "saldo": corrido[m.medio_id],
                      "etiqueta": "Bancos directo" if m.categoria == "directo" else ORIGEN_MAYOR.get((m.tipo, m.origen), m.origen)})
    filas = sorted(medios.values(), key=lambda d: (not d["medio"].es_efectivo, d["medio"].orden))
    return desde, hasta, medio_id, tipo, filas, lista, sorted(por_concepto.items(), key=lambda kv: (kv[0][0], -kv[1][1]))


@app.route("/caja-mayor/reporte")
@requiere("cajero")
def caja_mayor_reporte():
    desde, hasta, medio_id, tipo, filas, lista, por_concepto = _reporte_mayor()
    tot = {k: sum(f[k] for f in filas) for k in ("inicial", "traslados", "otras", "salidas", "final")}
    bancos = {k: sum(f[k] for f in filas if not f["medio"].es_efectivo) for k in tot}
    efect = {k: sum(f[k] for f in filas if f["medio"].es_efectivo) for k in tot}
    t_ab = turno_abierto()
    por_pasar = [x for x in services.sugerido_traslado(t_ab, config().caja_base_meta or 0) if x["sugerido"] > 0] if t_ab else []
    return render_template("caja_mayor_reporte.html", bancos=bancos, efect=efect, por_pasar=por_pasar, desde=desde, hasta=hasta, medio_id=medio_id, tipo=tipo, filas=filas,
                           lista=lista, por_concepto=por_concepto, tot=tot,
                           medios=MedioPago.query.order_by(MedioPago.orden).all())


@app.route("/caja-mayor/reporte/pdf")
@requiere("cajero")
def caja_mayor_reporte_pdf():
    desde, hasta, medio_id, tipo, filas, lista, por_concepto = _reporte_mayor()
    tot = {k: sum(f[k] for f in filas) for k in ("inicial", "traslados", "otras", "salidas", "final")}
    filtros = []
    if medio_id.isdigit():
        m = db.session.get(MedioPago, int(medio_id))
        if m: filtros.append(f"Medio: {m.nombre}")
    if tipo:
        filtros.append({"traslados": "Solo traslados", "salidas": "Solo pagos y salidas", "entradas": "Otras entradas"}.get(tipo, ""))
    tot["bancos"] = sum(f["final"] for f in filas if not f["medio"].es_efectivo)
    tot["efectivo"] = sum(f["final"] for f in filas if f["medio"].es_efectivo)
    buf = exportar.caja_mayor_pdf(desde, hasta, " · ".join(filtros), filas, tot, por_concepto, lista, config(),
                                  os.path.join(app.root_path, "static", "logo.webp"), current_user.nombre)
    return send_file(buf, mimetype="application/pdf", download_name=f"Caja_mayor_{desde:%Y%m%d}_{hasta:%Y%m%d}.pdf",
                     as_attachment=request.args.get("descargar") == "1")


@app.route("/caja-mayor/reporte/excel")
@requiere("cajero")
def caja_mayor_reporte_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    desde, hasta, _, _, filas, lista, por_concepto = _reporte_mayor()
    wb = Workbook()
    neg = Font(bold=True, color="FFFFFF"); fondo = PatternFill("solid", fgColor="0B0A07"); din = '"$" #,##0'
    def encabezado(ws, cols):
        ws.append(cols)
        for c in ws[ws.max_row]:
            c.font = neg; c.fill = fondo
    ws = wb.active; ws.title = "Saldos"
    ws.append([f"{config().nombre} · Caja mayor del {desde:%d/%m/%Y} al {hasta:%d/%m/%Y}"]); ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    encabezado(ws, ["Medio", "Saldo inicial", "Traslados recibidos", "Otras entradas", "Pagos y salidas", "Saldo final"])
    for f in filas:
        ws.append([f["medio"].nombre, f["inicial"], f["traslados"], f["otras"], f["salidas"], f["final"]])
    n_fin = ws.max_row
    if n_fin >= 4:
        ws.append(["Total"] + [f"=SUM({col}4:{col}{n_fin})" for col in "BCDEF"])
        for c in ws[ws.max_row]: c.font = Font(bold=True)
    ws.append([]); ws.append(["Resumen por concepto"]); ws.cell(ws.max_row, 1).font = Font(bold=True)
    encabezado(ws, ["Tipo", "Concepto", "Movimientos", "Valor"])
    for (t, k), (num, val) in por_concepto:
        ws.append(["Entrada" if t == "entrada" else "Salida", k, num, val])
    for r in ws.iter_rows(min_row=4):
        for c in r[1:6]:
            if isinstance(c.value, (int, float)) or (isinstance(c.value, str) and c.value.startswith("=")):
                c.number_format = din
    for col, w in zip("ABCDEF", (26, 16, 18, 16, 16, 16)): ws.column_dimensions[col].width = w
    w2 = wb.create_sheet("Movimientos")
    encabezado(w2, ["Fecha", "Comprobante", "Tipo", "Concepto", "Detalle", "Beneficiario", "Medio", "Entrada", "Salida", "Saldo del medio", "Usuario"])
    for x in lista:
        m = x["m"]
        w2.append([m.fecha, m.folio, x["etiqueta"], m.concepto, m.categoria or "", m.beneficiario or "", m.medio.nombre,
                   m.valor if m.tipo == "entrada" else None, m.valor if m.tipo == "salida" else None, x["saldo"],
                   m.usuario.nombre if m.usuario else ""])
    for r in w2.iter_rows(min_row=2):
        r[0].number_format = "dd/mm/yyyy hh:mm"
        for c in r[7:10]: c.number_format = din
    for col, w in zip("ABCDEFGHIJK", (17, 12, 24, 40, 20, 22, 14, 13, 13, 15, 16)): w2.column_dimensions[col].width = w
    w2.freeze_panes = "A2"
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"caja_mayor_{desde:%Y%m%d}_{hasta:%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/caja-mayor/mov", methods=["POST"])
@requiere("admin")
def caja_mayor_mov():
    f = request.form
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
    tipo = f.get("tipo")
    a_caja = tipo == "a_caja"
    try:
        mm = services.mov_caja_mayor(current_user, "salida" if a_caja else tipo, n(f.get("valor")), medio,
                                     f.get("concepto"), f.get("categoria") if tipo == "salida" else (f.get("categoria_ent") or None), a_caja=a_caja, beneficiario=f.get("beneficiario"),
                                     sin_gmf=bool(f.get("sin_gmf")))
        db.session.commit()
        flash(("Devolviste a la caja diaria " if a_caja else ("Entrada a la caja mayor: " if mm.tipo == "entrada" else "Salida de la caja mayor: "))
              + f"{mm.medio.nombre} {pesos(mm.valor)} · {mm.concepto}", "ok")
        if mm.numero:
            return redirect(url_for("caja_mayor_recibo", mid=mm.id, auto=1))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_mayor"))


@app.route("/caja-mayor/<int:mid>/editar", methods=["POST"])
@requiere("cajero")
def caja_mayor_editar(mid):
    """Editar un movimiento de la caja mayor: valor, medio, concepto, tipo y quién recibe (todos los usuarios)."""
    from models import MovCajaMayor
    mm = get_or_404(MovCajaMayor, mid)
    f = request.form
    try:
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
        antes = f"{mm.categoria + ' · ' if mm.categoria else ''}{mm.concepto} · {mm.medio.nombre} {pesos(mm.valor)}"
        nuevo = services.editar_caja_mayor(current_user, mm, n(f.get("valor")), medio, f.get("concepto"), f.get("categoria"),
                                           f.get("beneficiario"))
        ahora_txt = f"{nuevo.categoria + ' · ' if nuevo.categoria else ''}{nuevo.concepto} · {nuevo.medio.nombre} {pesos(nuevo.valor)}"
        avisar_cambio("Caja mayor", "Movimiento de caja mayor editado", f"Antes: {antes}\nAhora: {ahora_txt}", url_for("caja_mayor"))
        db.session.commit()
        flash(f"Movimiento corregido: {ahora_txt}", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_mayor"))


@app.route("/caja-mayor/<int:mid>/anular", methods=["POST"])
@requiere("admin")
def caja_mayor_anular(mid):
    from models import MovCajaMayor
    mm = get_or_404(MovCajaMayor, mid)
    try:
        services.anular_caja_mayor(current_user, mm)
        db.session.commit()
        flash(f"Movimiento de caja mayor anulado: {mm.medio.nombre} {pesos(mm.valor)} · {mm.concepto}", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_mayor"))


@app.route("/caja-mayor/base", methods=["POST"])
@requiere("admin")
def caja_mayor_base():
    cfg = config()
    cfg.caja_base_meta = max(round(n(request.form.get("base"))), 0)
    cfg.caja_mayor_auto = bool(request.form.get("auto"))
    cfg.bancos_directo = bool(request.form.get("directo"))
    cfg.pos_sin_conexion = bool(request.form.get("sin_conexion"))
    cfg.caja_facil = bool(request.form.get("caja_facil"))
    if request.form.get("motivos_ing") is not None:
        cfg.caja_facil_ingresos = ", ".join(m.strip()[:30] for m in request.form.get("motivos_ing").split(",") if m.strip())[:300] or None
    if request.form.get("motivos") is not None:
        cfg.caja_facil_motivos = ", ".join(m.strip()[:30] for m in request.form.get("motivos").split(",") if m.strip())[:300] or None
    db.session.commit()
    flash(f"Base que se deja en la caja diaria: {pesos(cfg.caja_base_meta)}. "
          + ("Al cerrar la caja, lo demás pasa solo a la caja mayor." if cfg.caja_mayor_auto else "El traslado a la caja mayor es manual."), "ok")
    return redirect(request.form.get("volver") or url_for("caja_mayor"))


@app.route("/caja/mov/<int:mid>")
@requiere("cajero")
def caja_mov_detalle(mid):
    """Detalle de un movimiento de caja (se abre en ventana al tocar la fila)."""
    from models import DevolucionCompra
    m = get_or_404(MovCaja, mid)
    t = m.turno
    if not current_user.corrige and t and not t.abierto \
            and current_user.id not in (t.usuario_id, t.cerrado_por_id):
        abort(404)
    venta = compra = pago = gasto = dev = original = None
    if m.origen in ("venta", "abono", "devolucion") and m.ref_id:
        venta = db.session.get(Venta, m.ref_id)
    elif m.origen == "compra" and m.ref_id:
        compra = db.session.get(Compra, m.ref_id)
        if compra:
            pago = next((p for p in compra.pagos if p.mov_caja_id == m.id), None)
    elif m.origen in ("gasto", "caja_menor") and m.ref_id:
        gasto = db.session.get(Gasto, m.ref_id)
    elif m.origen == "dev_compra" and m.ref_id:
        dev = db.session.get(DevolucionCompra, m.ref_id)
    elif m.origen == "reverso" and m.ref_id:
        original = db.session.get(MovCaja, m.ref_id)
    pago_venta = None
    if venta:
        pago_venta = next((p for p in venta.pagos if p.mov_caja_id == m.id), None)
    return render_template("_mov_detalle.html", m=m, venta=venta, compra=compra, pago=pago, gasto=gasto,
                           dev=dev, original=original, pago_venta=pago_venta)


@app.route("/caja/ajuste", methods=["POST"])
@requiere("admin")
def caja_ajuste():
    """Documento de ajuste de caja AJC (solo administrador) para la caja diaria o la caja mayor: entrada o salida
    con su motivo (sobrante, faltante, corrección…). Es distinto al traslado entre cajas."""
    f = request.form
    caja = f.get("caja") or "diaria"
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
    try:
        aj = services.crear_ajuste_caja(current_user, caja, f.get("tipo"), n(f.get("valor")), medio, f.get("motivo"), f.get("detalle"))
        db.session.commit()
        flash(f"Ajuste {aj.folio} registrado en la {aj.nombre_caja.lower()}: {'entran' if aj.tipo == 'ingreso' else 'salen'} {pesos(aj.valor)} en {aj.medio.nombre}.", "ok")
        g.aviso_texto = f"{aj.motivo}: {aj.detalle}"
        return redirect(url_for("caja_ajuste_doc", aid=aj.id, auto=1))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_mayor") if caja == "mayor" else url_for("caja"))


@app.route("/caja/ajustes")
@requiere("admin")
def caja_ajustes():
    from models import AjusteCaja
    q = AjusteCaja.query
    if request.args.get("caja") in ("diaria", "mayor"):
        q = q.filter_by(caja=request.args["caja"])
    ajustes = q.order_by(AjusteCaja.numero.desc()).limit(500).all()
    return render_template("caja_ajustes.html", ajustes=ajustes, filtro=request.args.get("caja", ""))


@app.route("/caja/ajuste/<int:aid>")
@requiere("cajero")
def caja_ajuste_doc(aid):
    from models import AjusteCaja
    return render_template("ajuste_caja_doc.html", a=get_or_404(AjusteCaja, aid), auto=request.args.get("auto") == "1")


@app.route("/caja/ajuste/<int:aid>/anular", methods=["POST"])
@requiere("admin")
def caja_ajuste_anular(aid):
    from models import AjusteCaja
    aj = get_or_404(AjusteCaja, aid)
    try:
        services.anular_ajuste_caja(current_user, aj, request.form.get("motivo"))
        db.session.commit()
        flash(f"Ajuste {aj.folio} anulado: se revirtió en la {aj.nombre_caja.lower()}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_ajuste_doc", aid=aid))


@app.route("/caja-mayor/pago", methods=["POST"])
@requiere("admin")
def caja_mayor_pago():
    """Egreso por pago desde la caja mayor: a un proveedor (compra a crédito) o un gasto del negocio."""
    f = request.form
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
    compra = db.session.get(Compra, int(f.get("compra_id") or 0)) if (f.get("compra_id") or "").isdigit() else None
    try:
        mm = services.pagar_desde_caja_mayor(current_user, f.get("clase"), n(f.get("valor")), medio, compra=compra,
                                             categoria=f.get("categoria"), descripcion=f.get("descripcion"),
                                             beneficiario=f.get("beneficiario"))
        db.session.commit()
        flash(f"Pago desde la caja mayor: {mm.medio.nombre} {pesos(mm.valor)} · {mm.concepto}"
              + (f". La compra queda con saldo {pesos(compra.saldo)}." if compra and compra.saldo > 0.5 else (". La compra quedó pagada." if compra else "")), "ok")
        return redirect(url_for("caja_mayor_recibo", mid=mm.id, auto=1))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_mayor"))


@app.route("/caja-mayor/<int:mid>/recibo")
@requiere("cajero")
def caja_mayor_recibo(mid):
    """Comprobante de egreso de la caja mayor (CE-0001): se imprime al pagar y se puede reimprimir."""
    from models import MovCajaMayor
    mm = get_or_404(MovCajaMayor, mid)
    if not mm.numero:
        abort(404)
    compra = db.session.get(Compra, mm.ref_id) if mm.origen == "pago_compra" and mm.ref_id else None
    return render_template("recibo_caja_mayor.html", m=mm, compra=compra, auto=request.args.get("auto") == "1",
                           reimpresion=request.args.get("auto") != "1")


@app.route("/caja/movimiento/<int:mid>/anular", methods=["POST"])
@requiere("cajero")
def caja_mov_anular(mid):
    """Reversión de un movimiento de caja. El admin y el cajero pueden hacerlo; si no es el
    admin, queda un aviso en la bandeja de mensajes del administrador."""
    m = get_or_404(MovCaja, mid)
    if not current_user.corrige and m.turno and m.turno.usuario_id != current_user.id and not m.turno.abierto:
        abort(404)
    try:
        services.reversar_mov_caja(m, current_user, request.form.get("motivo"))
        db.session.commit()
        msg = "Movimiento revertido."
        if not current_user.puede("admin"):
            msg += " Se le avisó al administrador."
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("caja"))


# =============================================================== buzón de mensajes (todos los usuarios)
@app.route("/mensajes")
@login_required
def mensajes():
    ver = request.args.get("ver", "pendientes")
    q = mensajes_sin_leer(current_user) if ver == "pendientes" else mensajes_de(current_user)
    return render_template("mensajes.html", mensajes=q.order_by(Mensaje.fecha.desc()).limit(300).all(), ver=ver,
                           leido_por=leido_por)


@app.route("/mensajes/<int:mid>/leido", methods=["POST"])
@login_required
def mensaje_leido(mid):
    m = mensajes_de(current_user).filter(Mensaje.id == mid).first_or_404()
    marcar_leido(m, current_user)
    db.session.commit()
    return redirect(request.form.get("volver") or url_for("mensajes"))


@app.route("/mensajes/leer-todos", methods=["POST"])
@login_required
def mensajes_leer_todos():
    for m in mensajes_sin_leer(current_user).all():
        marcar_leido(m, current_user)
    db.session.commit()
    flash("Bandeja al día.", "ok")
    return redirect(url_for("mensajes"))


# =============================================================== cajón monedero
@app.route("/cajon")
@requiere("cajero")
def cajon():
    """Página mínima que se manda a la impresora de tickets para que el driver abra el cajón."""
    return render_template("cajon.html")


@app.route("/caja/vale/<int:mid>")
@requiere("cajero")
def caja_vale(mid):
    m = get_or_404(MovCaja, mid)
    if m.origen != "caja_menor":
        abort(404)
    return render_template("vale_caja_menor.html", m=m)


@app.route("/caja/egresos")
@requiere("admin")
def caja_egresos():
    """Salidas de caja discriminadas por tipo en un periodo."""
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    clase = request.args.get("clase", "")
    movs = (MovCaja.query.filter(MovCaja.tipo == "egreso", MovCaja.anulado.is_(False), MovCaja.fecha >= ini,
                                 MovCaja.fecha < fin).order_by(MovCaja.fecha.desc()).all())
    totales = {}
    for m in movs:
        totales[m.clase] = totales.get(m.clase, 0) + m.valor
    if clase:
        movs = [m for m in movs if m.clase == clase]
    return render_template("caja_egresos.html", movs=movs, totales=sorted(totales.items(), key=lambda kv: -kv[1]),
                           clase=clase, desde=desde, hasta=hasta)


@app.route("/caja/conteo", methods=["POST"])
@requiere("cajero")
def caja_guardar_conteo():
    """Guarda el conteo de billetes y monedas del cierre sin cerrar la caja, para seguir después."""
    import json as _json
    t = turno_abierto()
    if t is None:
        return jsonify(ok=False, error="No hay caja abierta."), 400
    d = request.get_json(silent=True) or {}
    cant = {str(int(k)): max(int(n(v)), 0) for k, v in (d.get("cantidades") or {}).items()
            if str(k).isdigit() and int(k) in DENOMINACIONES and n(v)}
    sc = {str(int(k)): max(int(n(v)), 0) for k, v in (d.get("sin_control") or {}).items()
          if str(k).isdigit() and int(k) in DENOMINACIONES and n(v)}
    if not cant and not sc and not (d.get("nota") or "").strip():
        t.conteo_guardado = None
        db.session.commit()
        return jsonify(ok=True, borrado=True)
    hora = ahora()
    t.conteo_guardado = _json.dumps({"cantidades": cant, "sin_control": sc, "nota": (d.get("nota") or "")[:500],
                                     "por": current_user.nombre, "hora": hora.strftime("%d/%m/%Y %I:%M %p").lower()})
    db.session.commit()
    total = sum(int(k) * v for k, v in cant.items())
    return jsonify(ok=True, total=total, hora=hora.strftime("%I:%M %p").lower(), por=current_user.nombre)


@app.route("/caja/cerrar", methods=["POST"])
@requiere("cajero")
def caja_cerrar():
    t = turno_abierto()
    if t is None:
        flash("No hay caja abierta.", "err")
        return redirect(url_for("caja"))
    denoms = {}
    total = 0
    for d in DENOMINACIONES:
        q = int(n(request.form.get(f"d_{d}")))
        if q > 0:
            denoms[str(d)] = q
            total += q * d
    contado = total if denoms else n(request.form.get("contado"))
    try:
        cerrar_turno(t, current_user, contado, denoms, request.form.get("nota"))
        t.conteo_guardado = None
        db.session.commit()
        from models import MovCajaMayor
        auto = MovCajaMayor.query.filter(MovCajaMayor.turno_id == t.id, MovCajaMayor.anulado.is_(False),
                                         MovCajaMayor.concepto.like("Traslado automático%")).all()
        flash(f"Caja #{t.numero} cerrada." + (f" Pasaron {pesos(sum(x.valor for x in auto))} a la caja mayor: "
              + ", ".join(f"{x.medio.nombre} {pesos(x.valor)}" for x in auto)
              + f". En el cajón queda la base de {pesos(min(t.efectivo_contado or 0, config().caja_base_meta or 0))}." if auto else ""), "ok")
        session["imprimir"] = url_for("turno_ticket", tid=t.id)   # sale el cuadre impreso (y se abre el cajón)
        return redirect(url_for("turno_detalle", tid=t.id))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
        return redirect(url_for("caja"))


@app.route("/caja/turnos")
@requiere("cajero")
def turnos():
    q = Turno.query.order_by(Turno.id.desc())
    if not current_user.corrige:
        q = q.filter(or_(Turno.usuario_id == current_user.id, Turno.cerrado_por_id == current_user.id))
    return render_template("turnos.html", turnos=q.limit(120).all())


@app.route("/caja/turno/<int:tid>")
@requiere("cajero")
def turno_detalle(tid):
    t = get_or_404(Turno, tid)
    if not current_user.corrige and current_user.id not in (t.usuario_id, t.cerrado_por_id):
        abort(404)
    r = resumen_turno(t)
    return render_template("turno_detalle.html", t=t, r=r, denoms=json.loads(t.denominaciones or "{}"),
                           denominaciones=DENOMINACIONES,
                           es_ultima=(Turno.query.order_by(Turno.id.desc()).first().id == t.id),
                           devueltas=Venta.query.filter(Venta.turno_id == t.id, Venta.cambio > 0).order_by(Venta.fecha).all(),
                           hay_abierta=turno_abierto() is not None,
                           medios_ajuste=MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all(),
                           medios_no_ef=[m for m in MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
                                         if not m.es_efectivo])


# --------------------------------------------- reabrir caja para ajustes (solo administrador)
def _turno_accion(tid, accion, exito):
    t = get_or_404(Turno, tid)
    try:
        msg = accion(t)
        db.session.commit()
        flash(msg or exito, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("turno_detalle", tid=tid))


@app.route("/caja/turno/<int:tid>/reabrir", methods=["POST"])
@requiere("admin")
def turno_reabrir(tid):
    def accion(t):
        services.reabrir_turno_ajuste(t, current_user, request.form.get("motivo"))
        avisar_cambio("Caja", f"Caja #{t.numero} reabierta para ajustes", t.motivo_reapertura,
                      url_for("turno_detalle", tid=t.id))
        return f"Caja #{t.numero} reabierta para ajustes. Al terminar, vuelve a cerrarla."
    return _turno_accion(tid, accion, "")


@app.route("/caja/turno/<int:tid>/reabrir-error", methods=["POST"])
@requiere("admin")
def turno_reabrir_error(tid):
    t = get_or_404(Turno, tid)
    try:
        services.reabrir_turno_error(t, current_user, request.form.get("motivo"))
        avisar_cambio("Caja", f"Caja #{t.numero} reabierta (se había cerrado por error)",
                      (t.ajustes_log or "").split("\n")[-1], url_for("turno_detalle", tid=t.id))
        db.session.commit()
        flash(f"Caja #{t.numero} abierta de nuevo. Sigue vendiendo normal y ciérrala con el conteo al final del día.", "ok")
        return redirect(url_for("caja"))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("turno_detalle", tid=tid))


@app.route("/caja/turno/<int:tid>/ajuste", methods=["POST"])
@requiere("admin")
def turno_ajuste(tid):
    f = request.form

    def accion(t):
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
        services.ajuste_turno(t, current_user, f.get("tipo"), n(f.get("valor")), medio, f.get("motivo"))
        return f"Ajuste registrado en la caja #{t.numero}."
    return _turno_accion(tid, accion, "")


@app.route("/caja/turno/<int:tid>/contado", methods=["POST"])
@requiere("admin")
def turno_corregir_contado(tid):
    f = request.form

    def accion(t):
        if not (f.get("contado") or "").strip():
            raise ErrorNegocio("Escribe el efectivo que de verdad había.")
        services.corregir_contado(t, current_user, n(f.get("contado")), f.get("motivo"))
        return f"Contado corregido en la caja #{t.numero}. Ahora vuelve a cerrarla."
    return _turno_accion(tid, accion, "")


@app.route("/caja/turno/<int:tid>/mov/<int:mid>/medio", methods=["POST"])
@requiere("admin")
def turno_mov_medio(tid, mid):
    def accion(t):
        m = get_or_404(MovCaja, mid)
        if m.turno_id != t.id:
            abort(404)
        val = request.form.get("medio_id") or ""
        medio = db.session.get(MedioPago, int(val)) if val.isdigit() else None
        antes = services.cambiar_medio_mov(m, current_user, medio)
        return f"Movimiento pasado de {antes} a {medio.nombre}."
    return _turno_accion(tid, accion, "")


@app.route("/caja/turno/<int:tid>/recerrar", methods=["POST"])
@requiere("admin")
def turno_recerrar(tid):
    def accion(t):
        services.recerrar_turno(t, current_user)
        avisar_cambio("Caja", f"Caja #{t.numero} cerrada de nuevo después de ajustes",
                      (t.ajustes_log or "").split("\n")[-6:] and "\n".join((t.ajustes_log or "").split("\n")[-6:]),
                      url_for("turno_detalle", tid=t.id))
        return f"Caja #{t.numero} cerrada de nuevo con los ajustes."
    return _turno_accion(tid, accion, "")


BILLETES = [d for d in DENOMINACIONES if d >= 2000]
MONEDAS = [d for d in DENOMINACIONES if d < 2000]


@app.route("/caja/turno/<int:tid>/ticket")
@requiere("cajero")
def turno_ticket(tid):
    """Cuadre de caja para la impresora de tickets, con el conteo discriminado por denominación."""
    t = get_or_404(Turno, tid)
    if not current_user.corrige and current_user.id not in (t.usuario_id, t.cerrado_por_id):
        abort(404)
    r = resumen_turno(t)
    denoms = json.loads(t.denominaciones or "{}")
    cuenta = lambda lista: sum(int(denoms.get(str(d), 0)) for d in lista)
    valor = lambda lista: sum(int(denoms.get(str(d), 0)) * d for d in lista)
    return render_template("ticket_cuadre.html", t=t, r=r, denoms=denoms, billetes=BILLETES, monedas=MONEDAS,
                           cant_billetes=cuenta(BILLETES), cant_monedas=cuenta(MONEDAS),
                           total_billetes=valor(BILLETES), total_monedas=valor(MONEDAS),
                           esperado=t.efectivo_esperado if t.efectivo_esperado is not None else r["efectivo_esperado"],
                           ahora=ahora(), auto=request.args.get("imprimir") == "1")


# =============================================================== clientes
@app.route("/clientes")
@requiere("cajero")
def clientes():
    q = (request.args.get("q") or "").strip()
    query = Cliente.query.filter_by(activo=True)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Cliente.nombre.ilike(like), Cliente.documento.ilike(like), Cliente.telefono.ilike(like)))
    lista = query.order_by(Cliente.nombre).limit(300).all()
    saldos = defaultdict(float)
    for v in Venta.query.filter_by(estado="credito").all():
        saldos[v.cliente_id] += v.saldo
    return render_template("clientes.html", clientes=lista, saldos=saldos, q=q)


@app.route("/clientes/nuevo", methods=["GET", "POST"])
@app.route("/clientes/<int:cid>/editar", methods=["GET", "POST"])
@requiere("cajero")
def cliente_form(cid=None):
    c = get_or_404(Cliente, cid) if cid else Cliente(lista="detal", plazo_dias=30, cupo=0)
    if request.method == "POST":
        f = request.form
        c.nombre = (f.get("nombre") or "").strip()[:140]
        c.documento = (f.get("documento") or "").strip()[:30] or None
        c.telefono = (f.get("telefono") or "").strip()[:40] or None
        c.email = (f.get("email") or "").strip()[:120] or None
        c.direccion = (f.get("direccion") or "").strip()[:200] or None
        c.lista = f.get("lista") if f.get("lista") in LISTAS_PRECIO else "detal"
        c.barrio = (f.get("barrio") or "").strip()[:80] or None
        coords = leer_coordenadas(f.get("ubicacion"))
        if coords:
            c.lat, c.lng = coords
        elif (f.get("ubicacion") or "").strip() == "":
            c.lat = c.lng = None
        if current_user.puede("admin"):
            nueva_ruta = int(f.get("ruta_id")) if (f.get("ruta_id") or "").isdigit() else None
            if nueva_ruta != c.ruta_id:
                c.ruta_id = nueva_ruta
                c.orden_ruta = (db.session.query(db.func.max(Cliente.orden_ruta)).filter(Cliente.ruta_id == nueva_ruta)
                                .scalar() or 0) + 1 if nueva_ruta else 0
            c.cupo = max(n(f.get("cupo")), 0)
            c.plazo_dias = max(int(n(f.get("plazo_dias"), 30)), 0)
        c.notas = (f.get("notas") or "").strip()[:300] or None
        c.moto = (f.get("moto") or "").strip()[:80] or None
        if len(c.nombre) < 2:
            flash("Escribe el nombre.", "err")
        elif c.documento and Cliente.query.filter(Cliente.documento == c.documento, Cliente.id != (c.id or 0)).autoflush(False).first():
            flash("Ya hay otro cliente con ese documento.", "err")
        else:
            db.session.add(c)
            db.session.commit()
            flash("Cliente guardado.", "ok")
            return redirect(url_for("cliente_detalle", cid=c.id))
    return render_template("cliente_form.html", c=c, rutas=Ruta.query.filter_by(activa=True).order_by(Ruta.nombre).all(),
                           motos=crm.motos_conocidas())


@app.route("/clientes/<int:cid>")
@requiere("cajero")
def cliente_detalle(cid):
    c = get_or_404(Cliente, cid)
    vs = c.ventas.order_by(Venta.fecha.desc()).limit(100).all()
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    total_comprado = sum(v.neto for v in c.ventas.filter(Venta.estado != "anulada").all())
    otros = []
    if current_user.corrige:
        clave = normalizar(c.nombre).split()
        todos = Cliente.query.filter(Cliente.activo.is_(True), Cliente.id != c.id).order_by(Cliente.nombre).all()
        # primero los que se parecen (mismo nombre, documento o celular)
        parecido = lambda o: (normalizar(o.nombre) == normalizar(c.nombre) or (c.documento and o.documento == c.documento)
                              or (c.telefono and o.telefono == c.telefono) or (clave and normalizar(o.nombre).split()[:2] == clave[:2]))
        otros = sorted(todos, key=lambda o: (not parecido(o), normalizar(o.nombre)))
    return render_template("cliente_detalle.html", c=c, ventas=vs, saldo=saldo_cliente(c), medios=medios,
                           total_comprado=total_comprado, turno=turno_abierto(), otros=otros)


@app.route("/clientes/<int:cid>/unir", methods=["POST"])
@requiere("admin")
def cliente_unir(cid):
    dup = get_or_404(Cliente, cid)
    pid = request.form.get("principal_id")
    principal = db.session.get(Cliente, int(pid)) if (pid or "").isdigit() else None
    if principal is None:
        flash("Elige el cliente con el que se va a unir.", "err")
        return redirect(url_for("cliente_detalle", cid=cid))
    try:
        nombre_dup = dup.nombre
        movidos = services.unir_clientes(principal, dup)
        avisar_cambio("Clientes", f"Cliente duplicado unido: {nombre_dup}",
                      f"Todo pasó a {principal.nombre} (#{principal.id}) · {movidos} registro(s) movidos",
                      url_for("cliente_detalle", cid=principal.id))
        db.session.commit()
        flash(f"Listo: {nombre_dup} se unió a {principal.nombre}. Sus ventas, cartera y demás quedaron en este cliente "
              f"y el duplicado se archivó.", "ok")
        return redirect(url_for("cliente_detalle", cid=principal.id))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
        return redirect(url_for("cliente_detalle", cid=cid))


@app.route("/clientes/<int:cid>/archivar", methods=["POST"])
@requiere("admin")
def cliente_archivar(cid):
    c = get_or_404(Cliente, cid)
    if saldo_cliente(c) > 0:
        flash("No se puede archivar: tiene saldo pendiente.", "err")
        return redirect(url_for("cliente_detalle", cid=cid))
    c.activo = False
    db.session.commit()
    flash("Cliente archivado.", "ok")
    return redirect(url_for("clientes"))


# =========================================================== cotizaciones
@app.route("/cotizaciones")
@requiere("cajero")
def cotizaciones():
    lista = Cotizacion.query.order_by(Cotizacion.fecha.desc()).limit(200).all()
    return render_template("cotizaciones.html", cotizaciones=lista, hoy=ahora())


@app.route("/cotizaciones/<int:cid>")
@requiere("cajero")
def cotizacion_detalle(cid):
    c = get_or_404(Cotizacion, cid)
    cfg = config()
    texto = "\n".join([f"*{cfg.nombre}* · Cotización {c.folio}", ""] +
                      [f"{cant(i.cantidad)} × {i.nombre} — {pesos(i.cantidad * i.precio)}" for i in c.items] +
                      ([f"Descuento: -{pesos(c.descuento)}"] if c.descuento else []) +
                      ["", f"*Total: {pesos(c.total)}*", f"Válida por {c.vigencia_dias} días."])
    return render_template("cotizacion_detalle.html", c=c, wa=wa_link(c.cliente_tel, texto),
                           vence=c.fecha + timedelta(days=c.vigencia_dias))


@app.route("/cotizaciones/<int:cid>/descartar", methods=["POST"])
@requiere("cajero")
def cotizacion_descartar(cid):
    c = get_or_404(Cotizacion, cid)
    if c.estado == "abierta":
        c.estado = "descartada"
        db.session.commit()
    return redirect(url_for("cotizaciones"))


# ======================================================== pedidos web (admin)
@app.route("/pedidos")
@requiere("cajero")
def pedidos():
    estado = request.args.get("estado", "pendiente")
    origen = request.args.get("origen", "")
    q = Pedido.query
    if estado in ("pendiente", "confirmado", "cancelado"):
        q = q.filter_by(estado=estado)
    if origen == "preventa":
        q = q.filter(Pedido.origen == "preventa")
    elif origen == "web":
        q = q.filter(or_(Pedido.origen == "web", Pedido.origen.is_(None)))
    return render_template("pedidos.html", pedidos=q.order_by(Pedido.fecha.desc()).limit(200).all(), estado=estado,
                           origen=origen, vencido=pedido_vencido)


@app.route("/pedidos/<int:pid>")
@requiere("cajero")
def pedido_detalle(pid):
    p = get_or_404(Pedido, pid)
    cfg = config()
    texto = (f"Hola {p.nombre.split()[0]}, te saluda {cfg.nombre}. Recibimos tu pedido {p.folio} por {pesos(p.total)}. ")
    return render_template("pedido_detalle.html", p=p, vencido=pedido_vencido(p), wa=wa_link(p.telefono, texto),
                           venta=db.session.get(Venta, p.venta_id) if p.venta_id else None)


@app.route("/pedidos/<int:pid>/cancelar", methods=["POST"])
@requiere("cajero")
def pedido_cancelar(pid):
    p = get_or_404(Pedido, pid)
    if p.estado == "pendiente":
        p.estado = "cancelado"
        p.gestion_nota = (request.form.get("motivo") or "").strip()[:300] or "Cancelado"
        db.session.commit()
        flash(f"Pedido {p.folio} cancelado; las unidades apartadas vuelven a estar disponibles.", "ok")
        if p.pagado_en_linea:
            flash(f"El cliente ya había pagado {pesos(p.pagado_wompi)} con Wompi (transacción {p.wompi_tx}): "
                  "devuélvele el dinero desde el panel de Wompi.", "warn")
    return redirect(url_for("pedido_detalle", pid=pid))


# ============================================================== productos
@app.route("/productos")
@requiere("cajero", "bodega")
def productos():
    q = request.args.get("q", "")
    cat = request.args.get("cat", type=int)
    filtro = request.args.get("f", "")
    query = Producto.query.filter(Producto.activo.is_(filtro != "inactivos"))
    if cat:
        query = query.filter(Producto.categoria_id == cat)
    if q.strip():
        for palabra in normalizar(q).split()[:6]:
            query = query.filter(Producto.busqueda.like(f"%{palabra}%"))
    lista = query.order_by(Producto.nombre).all()
    if filtro == "bajos":
        lista = [p for p in lista if p.bajo_minimo]
    elif filtro == "agotados":
        lista = [p for p in lista if (p.stock or 0) <= 0 and not p.virtual]
    elif filtro == "virtual":
        lista = [p for p in lista if p.virtual]
    elif filtro == "promo":
        lista = [p for p in lista if p.promo_compra and not p.virtual and (p.stock or 0) > 0]
    elif filtro == "fisico":   # unidades reales en el local (no bodega virtual)
        lista = [p for p in lista if not p.virtual and (p.stock or 0) > 0]
    elif filtro == "sinfoto":
        lista = [p for p in lista if not p.imagen_v]
    elif filtro == "generica":
        lista = [p for p in lista if p.imagen_lote == "generica"]
    elif filtro == "sinprecio":
        lista = [p for p in lista if not (p.precio_detal or 0) > 0]
    elif filtro == "sinref":   # sin referencia ni motos donde sirve
        lista = [p for p in lista if sin_referencia(p)]
    total_valor = sum(p.valor_inventario for p in lista)
    n_genericas = Producto.query.filter(Producto.activo.is_(True), Producto.imagen_lote == "generica").count()
    vacio = lambda col: db.or_(col.is_(None), db.func.trim(col) == "")
    n_sinref = Producto.query.filter(Producto.activo.is_(True),
                                     db.or_(vacio(Producto.compatibilidad), vacio(Producto.equivalencias))).count()
    return render_template("productos.html", productos=lista[:600], total=len(lista), q=q, cat=cat, filtro=filtro,
                           n_genericas=n_genericas, n_sinref=n_sinref,
                           categorias=Categoria.query.order_by(Categoria.nombre).all(), total_valor=total_valor,
                           reservado=reservado_por_producto(), tomas=services.verificados_toma())


def sin_referencia(p):
    """Falta referenciar si no tiene las motos donde sirve o no tiene equivalencias (la referencia es opcional)."""
    return not (p.compatibilidad or "").strip() or not (p.equivalencias or "").strip()


@app.route("/api/productos/<int:pid>/referencia", methods=["POST"])
@requiere("bodega")
def producto_referencia(pid):
    """Referenciación rápida desde el listado: guarda la referencia y las motos donde sirve sin abrir el repuesto."""
    p = get_or_404(Producto, pid)
    d = request.get_json(silent=True) or {}
    ref = (d.get("referencia") or "").strip()[:80]
    comp = (d.get("compatibilidad") or "").strip()[:400]
    equiv = "\n".join(separar_equivalencias(d.get("equivalencias") or ""))
    if not ref and not comp and not equiv:
        return jsonify(ok=False, error="Escribe la referencia, las motos donde sirve o las equivalencias."), 400
    if ref:
        p.referencia = ref
    if comp:
        p.compatibilidad = comp
    if equiv:
        p.equivalencias = equiv
    p.actualizar_busqueda()
    db.session.commit()
    return jsonify(ok=True, referencia=p.referencia or "", compatibilidad=p.compatibilidad or "",
                   equivalencias=", ".join(p.lista_equivalencias), completo=not sin_referencia(p))


@app.route("/api/productos/<int:pid>/foto", methods=["POST"])
@requiere("bodega")
def producto_foto_rapida(pid):
    """Sube la foto de un repuesto desde el listado (misma optimización que la ficha: 1000 px JPEG + miniatura)."""
    p = get_or_404(Producto, pid)
    foto = request.files.get("foto")
    if not foto or not foto.filename:
        return jsonify(ok=False, error="Elige una foto."), 400
    try:
        p.imagen = procesar_imagen(foto)
    except ErrorNegocio as e:
        return jsonify(ok=False, error=" ".join(e.errores)), 400
    p.imagen_mini = hacer_miniatura(p.imagen)
    p.imagen_mime = "image/jpeg"
    p.imagen_v = (p.imagen_v or 0) + 1
    p.imagen_lote = "manual"
    db.session.commit()
    return jsonify(ok=True, mini=url_for("img_producto", pid=p.id, v=p.imagen_v, s="t"))


@app.route("/productos/referencias/historial")
@requiere("cajero", "bodega")
def referencias_historial():
    from models import CambioReferencia, CAMPOS_REFERENCIA
    q = (request.args.get("q") or "").strip()
    query = CambioReferencia.query.join(Producto)
    if q:
        for palabra in normalizar(q).split()[:6]:
            query = query.filter(Producto.busqueda.like(f"%{palabra}%"))
    filas = query.order_by(CambioReferencia.fecha.desc(), CambioReferencia.id.desc()).limit(500).all()
    return render_template("referencias_historial.html", filas=filas, q=q, campos=CAMPOS_REFERENCIA)


@app.route("/productos/precios/historial")
@requiere("cajero", "bodega")
def precios_historial():
    """Historial de precios: qué precio cambió, de cuánto a cuánto, quién y por dónde (carga masiva, edición, compra…)."""
    from sqlalchemy.orm import joinedload
    from models import CambioPrecio, CAMPOS_PRECIO
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    texto = (request.args.get("q") or "").strip()
    query = (CambioPrecio.query.options(joinedload(CambioPrecio.producto), joinedload(CambioPrecio.usuario))
             .join(Producto, Producto.id == CambioPrecio.producto_id).outerjoin(Usuario, Usuario.id == CambioPrecio.usuario_id)
             .filter(CambioPrecio.fecha >= ini, CambioPrecio.fecha < fin))
    if not current_user.ve_costos:
        query = query.filter(CambioPrecio.campo != "costo_virtual")
    for w in normalizar(texto).split()[:8]:
        query = query.filter(or_(Producto.busqueda.contains(w, autoescape=True), Usuario.nombre.icontains(w, autoescape=True),
                                 CambioPrecio.origen.icontains(w, autoescape=True)))
    ver = request.args.get("ver")
    if ver == "carga":
        query = query.filter(CambioPrecio.carga_id.isnot(None))
    elif ver == "sincarga":
        query = query.filter(CambioPrecio.carga_id.is_(None))
    cambio = request.args.get("cambio")
    if cambio == "subio":
        query = query.filter(CambioPrecio.antes.isnot(None), CambioPrecio.despues > CambioPrecio.antes)
    elif cambio == "bajo":
        query = query.filter(CambioPrecio.antes.isnot(None), CambioPrecio.despues < CambioPrecio.antes)
    elif cambio == "nuevo":
        query = query.filter(CambioPrecio.antes.is_(None))
    total = query.count()
    filas = query.order_by(CambioPrecio.fecha.desc(), CambioPrecio.id.desc()).limit(800).all()
    primero = db.session.query(db.func.min(CambioPrecio.fecha)).scalar()
    todas = {"q": texto, "ver": ver or "", "cambio": cambio or "", "desde": primero.date().isoformat(),
             "hasta": ahora().date().isoformat()} if texto and primero and primero < ini else None
    return render_template("precios_historial.html", cambios=filas, total=total, q=texto, desde=desde, hasta=hasta,
                           ver=ver, cambio=cambio, campos=CAMPOS_PRECIO, todas=todas, primero=primero)


@app.route("/productos/excel")
@requiere("cajero", "bodega")
def productos_excel():
    """Descarga el inventario en Excel (todo, virtual, con inventario, alertas y movimientos)."""
    import exportar
    hoy = ahora().date()
    try:
        desde = datetime.strptime(request.args.get("desde", ""), "%Y-%m-%d").date()
    except ValueError:
        desde = hoy - timedelta(days=90)
    try:
        hasta = datetime.strptime(request.args.get("hasta", ""), "%Y-%m-%d").date()
    except ValueError:
        hasta = hoy
    productos = (Producto.query.options(db.joinedload(Producto.categoria)).filter(Producto.activo.is_(True))
                 .order_by(Producto.codigo_interno, Producto.nombre).all())
    solo = request.args.get("solo")
    if solo == "fisico":   # solo lo que está de verdad en el local: sin bodega virtual y con unidades
        productos = [p for p in productos if not p.virtual and (p.stock or 0) > 0]
    elif solo == "virtual":
        productos = [p for p in productos if p.virtual]
    por_surtir = {}
    for it in services.pendientes_por_surtir():
        por_surtir[it.producto_id] = por_surtir.get(it.producto_id, 0) + (it.por_surtir or 0)
    movs = (Movimiento.query.options(db.joinedload(Movimiento.producto), db.joinedload(Movimiento.usuario))
            .filter(Movimiento.fecha >= datetime.combine(desde, datetime.min.time()),
                    Movimiento.fecha < datetime.combine(hasta + timedelta(days=1), datetime.min.time()))
            .order_by(Movimiento.fecha, Movimiento.id).all())
    buf = exportar.inventario_excel(productos, reservado_por_producto(), por_surtir, movs, current_user.ve_costos,
                                    config(), desde, hasta)
    return send_file(buf, as_attachment=True, download_name=f"inventario{'_' + solo if solo in ('fisico', 'virtual') else ''}_{hoy:%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


CAMPOS_AVISO = [("nombre", "Nombre"), ("codigo", "Código proveedor"), ("codigo_barras", "Código de barras"),
                 ("categoria", "Categoría"), ("marca", "Marca"), ("referencia", "Referencia"),
                 ("compatibilidad", "Compatible con"), ("equivalencias", "Equivalencias"), ("ubicacion", "Ubicación"),
                 ("unidad", "Unidad"), ("precio_detal", "Precio detal"), ("precio_mayor", "Precio mayor"),
                 ("precio_taller", "Precio taller"), ("regla", "Ganancia"), ("stock_minimo", "Stock mínimo"),
                 ("virtual", "Bodega virtual"), ("costo_virtual", "Costo virtual"), ("volver_virtual", "Volver a virtual"),
                 ("descripcion", "Descripción"), ("foto", "Foto"), ("en_tienda", "En la tienda"),
                 ("destacado", "Destacado"), ("promo_compra", "Comprado en promoción"), ("promo_nota", "Nota de promoción"),
                 ("activo", "Activo")]
PESOS_AVISO = {"precio_detal", "precio_mayor", "precio_taller", "costo_virtual"}


def _foto_producto(p):
    """Valores del repuesto para comparar antes y después de editarlo."""
    d = {k: getattr(p, k, None) for k, _ in CAMPOS_AVISO if hasattr(p, k)}
    d["categoria"] = p.categoria.nombre if getattr(p, "categoria", None) else None
    d["equivalencias"] = ", ".join(p.lista_equivalencias)
    d["regla"] = p.regla_txt or "% general"
    d["foto"] = p.imagen_v
    return d


def _diferencias_producto(a, b):
    def txt(k, v):
        if isinstance(v, bool) or k in ("virtual", "volver_virtual", "en_tienda", "destacado", "promo_compra", "activo"):
            return "sí" if v else "no"
        if k in PESOS_AVISO:
            return pesos(v or 0)
        if v in (None, ""):
            return "—"
        if isinstance(v, float):
            return cant(v)
        return str(v)[:80]
    out = []
    for k, etq in CAMPOS_AVISO:
        va, vb = (a or {}).get(k), b.get(k)
        if k in PESOS_AVISO or k == "stock_minimo":
            va, vb = round(va or 0), round(vb or 0)
        if (va or None) == (vb or None):
            continue
        if k == "descripcion":
            out.append("Descripción: cambió")
        elif k == "foto":
            out.append("Foto: " + ("la quitó" if not vb else "cambió"))
        else:
            out.append(f"{etq}: {txt(k, va)} → {txt(k, vb)}")
    return out


@app.route("/productos/nuevo", methods=["GET", "POST"])
@app.route("/productos/<int:pid>/editar", methods=["GET", "POST"])
@requiere("bodega")
def producto_form(pid=None):
    TOL_STOCK = 1e-6
    p = get_or_404(Producto, pid) if pid else Producto(unidad="unidad", en_tienda=True, activo=True, stock=0,
                                                       costo_promedio=0, iva_pct=0)
    cfg = config()
    if not pid and request.method == "GET" and request.args.get("virtual"):
        p.virtual = True
    if request.method == "POST":
        f = request.form
        nuevo = p.id is None
        antes = _foto_producto(p) if not nuevo else None
        p.codigo = (f.get("codigo") or "").strip()[:60]
        p.nombre = (f.get("nombre") or "").strip()[:200]
        p.codigo_barras = (f.get("codigo_barras") or "").strip()[:60] or None
        p.categoria_id = int(f.get("categoria_id")) if (f.get("categoria_id") or "").isdigit() else None
        if "equivalencias" in f:
            p.equivalencias = "\n".join(separar_equivalencias(f.get("equivalencias"))) or None
        for campo, largo in (("marca", 80), ("referencia", 80), ("compatibilidad", 400), ("ubicacion", 60)):
            setattr(p, campo, (f.get(campo) or "").strip()[:largo] or None)
        p.unidad = f.get("unidad") if f.get("unidad") in UNIDADES else "unidad"
        p.descripcion = (f.get("descripcion") or "").strip() or None
        p.stock_minimo = max(n(f.get("stock_minimo")), 0)
        if "recordar_dias" in f:
            rd = int(n(f.get("recordar_dias")))
            p.recordar_dias = rd if 0 < rd <= 730 else None
        p.precio_detal = max(round(n(f.get("precio_detal"))), 0)
        p.precio_mayor = max(round(n(f.get("precio_mayor"))), 0)
        p.precio_taller = max(round(n(f.get("precio_taller"))), 0)
        gt = f.get("ganancia_tipo") or ""
        if "ganancia_tipo" in f:
            if gt in ("pct", "valor") and n(f.get("ganancia_valor")) > 0:
                p.ganancia_tipo, p.ganancia_valor = gt, (pct(f.get("ganancia_valor")) if gt == "pct" else round(n(f.get("ganancia_valor"))))
            else:
                p.ganancia_tipo, p.ganancia_valor = None, None
        p.iva_pct = pct(f.get("iva_pct")) if cfg.cobra_iva else (p.iva_pct or 0)
        p.en_tienda = bool(f.get("en_tienda"))
        p.destacado = bool(f.get("destacado"))
        p.promo_compra = bool(f.get("promo_compra"))
        p.promo_nota = (f.get("promo_nota") or "").strip()[:160] or None
        p.activo = bool(f.get("activo")) if not nuevo else True
        errores = []
        if "virtual_form" in f:
            p.volver_virtual = bool(f.get("volver_virtual"))
        if "virtual_form" in f:
            p.servicio = bool(f.get("servicio"))
        quiere_virtual = bool(f.get("virtual")) and not p.servicio
        sin_precio = p.precio_detal <= 0 and not p.servicio
        stock_ini_form = n(f.get("stock_inicial")) if nuevo else 0
        if sin_precio and not quiere_virtual and (p.virtual or ((p.stock or 0) <= TOL_STOCK and stock_ini_form <= 0)):
            quiere_virtual = True     # sin precio y sin unidades: entra a la bodega virtual hasta que tenga precio
            p.volver_virtual = True   # y vuelve a virtual cuando se venda (se sigue ofreciendo)
        if quiere_virtual and not p.virtual and (p.stock or 0) > TOL_STOCK:
            errores.append("Solo un repuesto sin unidades (stock 0) puede pasar a la bodega virtual.")
        elif quiere_virtual:
            p.virtual = True
            p.costo_virtual = max(round(n(f.get("costo_virtual"))), 0)
            if p.costo_virtual <= 0 and not sin_precio:
                errores.append("Escribe el costo virtual (lo que te costaría al comprarlo).")
        else:
            p.virtual = False
        with db.session.no_autoflush:
            dup_codigo = p.codigo and Producto.query.filter(Producto.codigo.ilike(p.codigo), Producto.id != (p.id or 0)).first()
            dup_barras = p.codigo_barras and Producto.query.filter(Producto.codigo_barras == p.codigo_barras,
                                                                   Producto.id != (p.id or 0)).first()
            dup_interno = p.codigo_interno and Producto.query.filter(Producto.codigo_interno == p.codigo_interno,
                                                                     Producto.id != (p.id or 0)).first()
        if dup_interno:
            errores.append("Ese código interno ya lo tiene otro repuesto.")
        if len(p.nombre) < 2:
            errores.append("Escribe el nombre del repuesto.")
        if sin_precio and not quiere_virtual:
            errores.append("Sin precio detal el repuesto solo puede quedar en la bodega virtual (sin unidades). "
                           "Escribe el precio o quita el stock.")
        if dup_codigo:
            errores.append("Ese código ya lo tiene otro repuesto.")
        if dup_barras:
            errores.append("Ese código de barras ya lo tiene otro repuesto.")
        stock_ini, costo_ini = n(f.get("stock_inicial")), n(f.get("costo_inicial"))
        if quiere_virtual:
            stock_ini = 0
        if nuevo and stock_ini > 0 and costo_ini <= 0:
            errores.append("Si cargas stock inicial escribe también el costo unitario.")
        foto = request.files.get("foto")
        try:
            foto_url = (request.form.get("foto_url") or "").strip()
            if (not foto or not foto.filename) and foto_url:
                foto = descargar_imagen(foto_url)
                foto.filename = "enlace.jpg"
            generica = bool(request.form.get("foto_generica"))
            if foto and foto.filename:
                p.imagen = procesar_imagen(foto)
                p.imagen_mini = hacer_miniatura(p.imagen)
                p.imagen_mime = "image/jpeg"
                p.imagen_v = (p.imagen_v or 0) + 1
                # foto subida a mano: la de catálogo ya no la reemplaza. «generica» = foto de referencia, no del producto real
                p.imagen_lote = "generica" if generica else "manual"
            elif p.imagen_v and (p.imagen_lote == "generica") != generica:
                p.imagen_lote = "generica" if generica else "manual"
        except ErrorNegocio as e:
            errores += e.errores
        if errores:
            if not nuevo:
                db.session.rollback()
                p = db.session.get(Producto, pid)
            for m in errores:
                flash(m, "err")
            return render_template("producto_form.html", p=p, categorias=Categoria.query.order_by(Categoria.nombre).all(),
                                   unidades=UNIDADES, f=f)
        db.session.add(p)
        with db.session.no_autoflush:
            asignar_codigo_interno(p)
            if not p.codigo:          # sin código de proveedor: se usa el interno
                p.codigo = p.codigo_interno
                if Producto.query.filter(Producto.codigo.ilike(p.codigo), Producto.id != (p.id or 0)).first():
                    p.codigo = f"MS-{p.codigo_interno}"
        db.session.flush()
        if nuevo and stock_ini > 0:
            try:
                registrar_ajuste(current_user, "inicial",
                                 [{"producto_id": p.id, "cantidad": stock_ini, "costo": costo_ini}], "Al crear el repuesto")
                p.ultimo_costo = costo_ini
            except ErrorNegocio as e:
                db.session.rollback()
                errores_flash(e)
                return redirect(url_for("producto_form"))
        db.session.commit()
        if sin_precio:
            flash(f"⚠ «{p.nombre}» quedó creado con costo y precio en CERO (bodega virtual). Antes de venderlo debes "
                  "ponerle el precio de compra y el de venta: edítalo aquí o, al venderlo en el POS, la app te los pide. "
                  "Mientras tanto no sale en la tienda. Los encuentras en Repuestos → Sin precio.", "warn")
        if nuevo:
            g.aviso_texto = (f"Repuesto nuevo {p.codigo_interno or ''} · {p.nombre}\n"
                             + (f"Precio detal {pesos(p.precio_detal)}" if p.precio_detal
                                else "⚠ Creado con costo y precio en cero: antes de venderlo hay que ponerle precio de compra y de venta")
                             + (" · bodega virtual" if p.virtual else "") + (f" · stock inicial {cant(stock_ini)}" if stock_ini > 0 else ""))
        else:
            cambios = _diferencias_producto(antes, _foto_producto(p))
            if not cambios:
                g.sin_aviso = True        # guardó sin cambiar nada: no molesta a nadie
            g.aviso_texto = f"{p.codigo_interno or p.codigo} · {p.nombre}\n" + "\n".join(cambios)
        flash(f"Repuesto guardado: {p.codigo} · {p.nombre}. Busca arriba el siguiente para editarlo.", "ok")
        if f.get("otro"):
            return redirect(url_for("producto_form"))
        if not nuevo:                 # al editar se queda en la ficha con el buscador arriba
            return redirect(url_for("producto_form", pid=p.id, guardado=1))
        return redirect(url_for("producto_detalle", pid=p.id))
    return render_template("producto_form.html", p=p, categorias=Categoria.query.order_by(Categoria.nombre).all(),
                           unidades=UNIDADES, f={})


@app.route("/productos/<int:pid>")
@requiere("cajero", "bodega")
def producto_detalle(pid):
    p = get_or_404(Producto, pid)
    from models import CambioReferencia, CAMPOS_REFERENCIA, CambioPrecio, CAMPOS_PRECIO
    g.hist_precio = (CambioPrecio.query.filter_by(producto_id=p.id)
                     .order_by(CambioPrecio.fecha.desc(), CambioPrecio.id.desc()).limit(50).all())
    g.campos_precio = CAMPOS_PRECIO
    g.hist_ref = (CambioReferencia.query.filter_by(producto_id=p.id)
                  .order_by(CambioReferencia.fecha.desc(), CambioReferencia.id.desc()).limit(50).all())
    g.campos_ref = CAMPOS_REFERENCIA
    movs = Movimiento.query.filter_by(producto_id=p.id).order_by(Movimiento.fecha.desc(), Movimiento.id.desc()).limit(300).all()
    hoy = ahora().date()
    ini, fin = rango_dt(hoy - timedelta(days=89), hoy)
    vendidos_90 = -sum(m.cantidad for m in movs if m.tipo == "venta" and ini <= m.fecha < fin)
    return render_template("producto_detalle.html", p=p, movs=movs, vendidos_90=vendidos_90,
                           reservado=reservado_por_producto().get(p.id, 0),
                           pendientes=services.pendientes_por_surtir(p.id), toma_ok=services.verificados_toma([p.id]).get(p.id))


@app.route("/productos/<int:pid>/costo", methods=["POST"])
@requiere("admin")
def producto_corregir_costo(pid):
    p = get_or_404(Producto, pid)
    try:
        folios = services.corregir_costo(p, current_user, n(request.form.get("costo")))
        msg = f"Costo de «{p.nombre}» corregido a {pesos(p.costo_ref)}." + (
            f" Ventas corregidas: {', '.join(folios)}." if folios else " Ninguna venta tenía el costo anterior.")
        avisar_cambio("Inventario", "Costo de un repuesto corregido", msg, url_for("producto_detalle", pid=p.id))
        db.session.commit()
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("producto_detalle", pid=pid))


@app.route("/productos/<int:pid>/kardex")
@requiere("cajero", "bodega")
def producto_kardex(pid):
    """Kardex individual: todos los movimientos de un repuesto, sin límite de fechas, con factura, proveedor y cliente."""
    p = get_or_404(Producto, pid)
    movs = (Movimiento.query.filter_by(producto_id=p.id)
            .order_by(Movimiento.fecha.desc(), Movimiento.id.desc()).all())
    ids_c = {m.doc_id for m in movs if m.doc_tipo == "compra" and m.doc_id}
    ids_v = {m.doc_id for m in movs if m.doc_tipo == "venta" and m.doc_id}
    compras_ = {c.id: c for c in Compra.query.filter(Compra.id.in_(ids_c)).all()} if ids_c else {}
    ventas_ = {v.id: v for v in Venta.query.filter(Venta.id.in_(ids_v)).all()} if ids_v else {}
    entra = sum(m.cantidad for m in movs if m.cantidad > 0)
    sale = -sum(m.cantidad for m in movs if m.cantidad < 0)
    return render_template("producto_kardex.html", p=p, movs=movs, compras=compras_, ventas=ventas_, entra=entra, sale=sale,
                           pendientes=services.pendientes_por_surtir(p.id), toma_ok=services.verificados_toma([p.id]).get(p.id))


def _resumen_por_surtir(items=None):
    items = services.pendientes_por_surtir() if items is None else items
    resumen = {}
    for it in items:
        r = resumen.setdefault(it.producto_id, {"p": it.producto, "cantidad": 0.0, "ventas": 0, "costo": 0.0})
        r["cantidad"] += it.por_surtir
        r["ventas"] += 1
        r["costo"] += it.por_surtir * (it.costo_estimado or 0)
    return sorted(resumen.values(), key=lambda r: r["p"].nombre)


@app.route("/inventario/por-surtir")
@requiere("cajero", "bodega")
def por_surtir():
    """Ventas de la bodega virtual que todavía hay que comprar para entregar."""
    items = services.pendientes_por_surtir()
    resumen = _resumen_por_surtir(items)
    return render_template("por_surtir.html", items=items, resumen=resumen,
                           total_costo=sum(r["costo"] for r in resumen))


@app.route("/productos/<int:pid>/unidades", methods=["POST"])
@requiere("bodega")
def producto_unidades(pid):
    """Pasar de juego/caja a unidades sueltas sin cambiar el valor de la compra ni del inventario."""
    p = get_or_404(Producto, pid)
    try:
        antes, valor = cant(p.stock), pesos(p.valor_inventario)
        services.pasar_a_unidades(p, n(request.form.get("por_juego")), current_user)
        avisar_cambio("Inventario", f"{p.nombre}: paso de juego a unidades",
                      f"{antes} juego(s) → {cant(p.stock)} unidades a {pesos(p.costo_promedio)}. Valor {valor} (igual).",
                      url_for("producto_detalle", pid=p.id))
        db.session.commit()
        flash(f"Listo: {antes} juego(s) quedaron como {cant(p.stock)} unidades a {pesos(p.costo_promedio)} cada una. "
              f"El valor de la compra no cambió. Revisa que el precio de venta ({pesos(p.precio_detal)}) sea por unidad.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("producto_detalle", pid=pid))


@app.route("/productos/<int:pid>/dividir", methods=["GET", "POST"])
@requiere("bodega")
def producto_dividir(pid):
    """Desarme: dividir un repuesto en otros (ej. COMBO FAROLA → CARENAJE + FAROLA) repartiendo su costo."""
    p = get_or_404(Producto, pid)
    if request.method == "POST":
        f = request.form
        ids, cants, costos = f.getlist("parte_producto"), f.getlist("parte_cantidad"), f.getlist("parte_costo")
        partes = []
        for i in range(max(len(ids), len(cants), len(costos))):
            prod = db.session.get(Producto, int(ids[i])) if i < len(ids) and ids[i].isdigit() else None
            q = n(cants[i]) if i < len(cants) else 0
            c = n(costos[i]) if i < len(costos) else 0
            if prod is not None or q or c:
                partes.append((prod, q, c))
        try:
            d = services.desarmar(current_user, p, n(f.get("cantidad")), partes, f.get("nota"))
            avisar_cambio("Inventario", f"Desarme {d.folio}: {p.nombre}",
                          "Se dividió en " + ", ".join(f"{cant(it.cantidad)} {it.producto.nombre} ({pesos(it.costo_total)})" for it in d.partes),
                          url_for("desarme_detalle", did=d.id))
            db.session.commit()
            flash(f"Desarme {d.folio} registrado: salió {cant(d.cantidad)} {p.nombre} y entraron " +
                  ", ".join(f"{cant(it.cantidad)} {it.producto.nombre}" for it in d.partes) + ".", "ok")
            return redirect(url_for("desarme_detalle", did=d.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    return render_template("producto_dividir.html", p=p)


@app.route("/desarmes/<int:did>")
@requiere("bodega")
def desarme_detalle(did):
    from models import Desarme
    return render_template("desarme_detalle.html", d=get_or_404(Desarme, did))


@app.route("/desarmes/<int:did>/anular", methods=["POST"])
@requiere("admin")
def desarme_anular(did):
    from models import Desarme
    d = get_or_404(Desarme, did)
    try:
        services.anular_desarme(d, current_user)
        avisar_cambio("Inventario", f"Desarme {d.folio} anulado", d.producto.nombre, url_for("desarme_detalle", did=d.id))
        db.session.commit()
        flash(f"Desarme {d.folio} anulado: el inventario volvió a como estaba.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("desarme_detalle", did=did))


@app.route("/productos/<int:pid>/eliminar", methods=["POST"])
@requiere("admin")
def producto_eliminar(pid):
    """Borra un repuesto que nunca tuvo movimientos (ej. creado por error en una venta de arrastre que no se guardó).
    Si ya tiene compras, ventas, ajustes o kardex no se puede borrar: queda inactivo."""
    import models as M
    p = get_or_404(Producto, pid)
    usos = sum(q.filter_by(producto_id=p.id).count() for q in (M.Movimiento.query, M.CompraItem.query, M.VentaItem.query,
                                                                M.AjusteItem.query, M.CotizacionItem.query, M.PedidoItem.query,
                                                                M.DevolucionCompraItem.query))
    nombre = f"{p.codigo_interno or p.codigo} · {p.nombre}"
    if usos or (p.stock or 0) > 0:
        p.activo = False
        db.session.commit()
        flash(f"«{nombre}» tiene movimientos o stock: no se puede borrar, quedó inactivo (Repuestos → Inactivos).", "warn")
        return redirect(url_for("producto_detalle", pid=p.id))
    try:
        M.CambioReferencia.query.filter_by(producto_id=p.id).delete()
        M.CambioPrecio.query.filter_by(producto_id=p.id).delete()
        db.session.delete(p)
        avisar_cambio("Repuestos", f"Repuesto borrado: {nombre}", "No tenía movimientos.", url_for("productos"))
        db.session.commit()
        flash(f"Repuesto «{nombre}» borrado.", "ok")
    except IntegrityError:
        db.session.rollback()
        p = get_or_404(Producto, pid)
        p.activo = False
        db.session.commit()
        flash(f"«{nombre}» está usado en otros registros: quedó inactivo en vez de borrarse.", "warn")
        return redirect(url_for("producto_detalle", pid=pid))
    return redirect(url_for("productos"))


@app.route("/productos/<int:pid>/foto/borrar", methods=["POST"])
@requiere("bodega")
def producto_foto_borrar(pid):
    p = get_or_404(Producto, pid)
    p.imagen = None
    p.imagen_mini = None
    p.imagen_v = 0
    p.imagen_lote = "manual"   # la quitaron a mano: la foto de catálogo no vuelve a ponerse
    db.session.commit()
    flash("Foto eliminada.", "ok")
    return redirect(url_for("producto_form", pid=pid))


@app.route("/productos/plantilla")
@requiere("bodega")
def productos_plantilla():
    import exportar
    return send_file(exportar.plantilla(current_user.ve_costos), as_attachment=True, download_name="plantilla_repuestos.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/productos/plantilla.csv")
@requiere("bodega")
def productos_plantilla_csv():
    return Response(importador.plantilla_csv(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=plantilla_repuestos.csv"})


@app.route("/productos/importar")
@requiere("bodega")
def productos_importar():
    cargas = CargaMasiva.query.order_by(CargaMasiva.id.desc()).limit(15).all()
    return render_template("importar.html", cargas=cargas, tam_lote=importador.TAM_LOTE)


@app.route("/productos/imagenes-zip", methods=["POST"])
@requiere("bodega")
def productos_imagenes_zip():
    archivo = request.files.get("zip")
    if not archivo or not archivo.filename.lower().endswith(".zip"):
        flash("Sube un archivo .zip con las fotos.", "err")
        return redirect(url_for("productos_importar"))
    try:
        r = importador.cargar_imagenes_zip(archivo, procesar_imagen, bool(request.form.get("solo_sin_foto")))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
        return redirect(url_for("productos_importar"))
    flash(f"Fotos cargadas: {r['fotos']} foto(s) puestas en {r['productos']} repuesto(s).", "ok")
    if r["sin_match"]:
        flash(f"Sin repuesto con ese código o referencia ({len(r['sin_match'])}): " + ", ".join(r["sin_match"][:30])
              + ("…" if len(r["sin_match"]) > 30 else ""), "err")
    if r["malas"]:
        flash("No se pudieron leer: " + ", ".join(r["malas"][:20]), "err")
    return redirect(url_for("productos_importar"))


# Fotos en ZIP por partes (para que un ZIP grande no se corte por tiempo): se guarda el ZIP un rato en el
# servidor y se procesan 10 fotos por llamada mostrando el avance.
FOTOS_LOTE = 10


def _ruta_zip(token):
    import tempfile
    if not re.fullmatch(r"[a-f0-9]{32}", token or ""):
        raise ErrorNegocio("Carga de fotos no válida. Vuelve a subir el ZIP.")
    return os.path.join(tempfile.gettempdir(), f"fotos_{token}.zip")


@app.route("/productos/fotos-zip/iniciar", methods=["POST"])
@requiere("bodega")
def fotos_zip_iniciar():
    import uuid
    archivo = request.files.get("zip")
    if not archivo or not archivo.filename.lower().endswith(".zip"):
        return jsonify(ok=False, error="Sube un archivo .zip con las fotos."), 400
    token = uuid.uuid4().hex
    ruta = _ruta_zip(token)
    archivo.save(ruta)
    try:
        total = importador.contar_imagenes_zip(ruta)
    except ErrorNegocio as e:
        os.remove(ruta)
        return jsonify(ok=False, error=" ".join(e.errores)), 400
    if not total:
        os.remove(ruta)
        return jsonify(ok=False, error="El ZIP no trae fotos JPG, PNG o WEBP."), 400
    return jsonify(ok=True, token=token, total=total, lote=FOTOS_LOTE)


@app.route("/productos/fotos-zip/lote", methods=["POST"])
@requiere("bodega")
def fotos_zip_lote():
    d = request.get_json(silent=True) or {}
    try:
        ruta = _ruta_zip(d.get("token"))
        if not os.path.exists(ruta):
            raise ErrorNegocio("El ZIP ya no está en el servidor. Vuelve a subirlo.")
        desde = max(int(d.get("desde") or 0), 0)
        with open(ruta, "rb") as fh:
            r = importador.cargar_imagenes_zip(fh, procesar_imagen, bool(d.get("solo_sin_foto")), desde, FOTOS_LOTE)
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, error=" ".join(e.errores)), 400
    fin = desde + FOTOS_LOTE >= r["total"]
    if fin:
        avisar_cambio("Repuestos", f"Subió fotos de repuestos por ZIP ({r['total']} fotos en el archivo)", "", "/productos")
        db.session.commit()
        try:
            os.remove(ruta)
        except OSError:
            pass
    return jsonify(ok=True, fin=fin, siguiente=desde + FOTOS_LOTE, **r)


@app.route("/productos/carga/leer-excel", methods=["POST"])
@requiere("bodega")
def carga_leer_excel():
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename.lower().endswith(".xlsx"):
        return jsonify(ok=False, error="Sube un archivo .xlsx o .csv."), 400
    try:
        encabezados, filas = importador.leer_excel(archivo)
    except ErrorNegocio as e:
        return jsonify(ok=False, error=" ".join(e.errores)), 400
    return jsonify(ok=True, encabezados=encabezados, filas=filas)


def _json_carga():
    datos = request.get_json(silent=True) or {}
    carga = db.session.get(CargaMasiva, int(datos.get("carga_id") or 0))
    if not carga:
        abort(404)
    return datos, carga


@app.route("/productos/carga/iniciar", methods=["POST"])
@requiere("bodega")
def carga_iniciar():
    datos = request.get_json(silent=True) or {}
    carga = importador.iniciar_carga(str(datos.get("archivo") or ""), current_user.id)
    db.session.commit()
    return jsonify(ok=True, carga_id=carga.id, consecutivo=carga.consecutivo)


@app.route("/productos/carga/lote", methods=["POST"])
@requiere("bodega")
def carga_lote():
    datos = request.get_json(silent=True) or {}
    carga = db.session.query(CargaMasiva).filter_by(id=int(datos.get("carga_id") or 0)).with_for_update().first()
    if not carga:
        return jsonify(ok=False, error="La carga no existe; vuelve a empezar."), 404
    g.carga_precio = (carga.id, carga.consecutivo)   # para el historial de precios
    try:
        r = importador.procesar_lote(carga, datos.get("filas") or [], int(datos.get("indice") or 0),
                                     current_user.id)
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, error=" ".join(e.errores)), 400
    return jsonify(ok=True, **r)


@app.route("/productos/carga/finalizar", methods=["POST"])
@requiere("bodega")
def carga_finalizar():
    datos, carga = _json_carga()
    r = importador.finalizar_carga(carga)
    try:
        avisar_cambio("Repuestos", f"Carga por Excel {carga.consecutivo}: {carga.creados} nuevos, {carga.actualizados} actualizados",
                      f"Archivo: {carga.archivo or '—'}", url_for("carga_detalle", cid=carga.id))
    except Exception:
        pass
    db.session.commit()
    return jsonify(ok=True, url=url_for("carga_detalle", cid=carga.id), **r)


@app.route("/productos/cargas/<int:cid>")
@requiere("bodega")
def carga_detalle(cid):
    from models import CambioPrecio, CAMPOS_PRECIO
    c = get_or_404(CargaMasiva, cid)
    from sqlalchemy.orm import joinedload
    cambios = (CambioPrecio.query.options(joinedload(CambioPrecio.producto))
               .filter(CambioPrecio.carga_id == c.id, CambioPrecio.antes.isnot(None)).order_by(CambioPrecio.id).all())
    primero = db.session.query(db.func.min(CambioPrecio.fecha)).scalar()
    return render_template("carga_detalle.html", c=c, cambios=cambios, campos=CAMPOS_PRECIO,
                           sin_historial=not cambios and (primero is None or c.fecha < primero))


@app.route("/productos/cargas/<int:cid>/rechazados.csv")
@requiere("bodega")
def carga_rechazados(cid):
    c = get_or_404(CargaMasiva, cid)
    return Response(importador.rechazados_csv(c), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={c.consecutivo}-rechazados.csv"})


@app.route("/categorias", methods=["POST"])
@requiere("bodega")
def categorias():
    accion = request.form.get("accion")
    if accion == "crear":
        nombre = (request.form.get("nombre") or "").strip()[:80]
        if nombre and not Categoria.query.filter(Categoria.nombre.ilike(nombre)).first():
            db.session.add(Categoria(nombre=nombre))
            db.session.commit()
            flash("Categoría creada.", "ok")
    elif accion == "renombrar":
        c = db.session.get(Categoria, int(request.form.get("id") or 0))
        nombre = (request.form.get("nombre") or "").strip()[:80]
        if c and nombre:
            c.nombre = nombre
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash("Ya existe una categoría con ese nombre.", "err")
    elif accion == "borrar":
        c = db.session.get(Categoria, int(request.form.get("id") or 0))
        if c:
            if Producto.query.filter_by(categoria_id=c.id).first():
                flash("No se puede borrar: hay repuestos en esa categoría.", "err")
            else:
                db.session.delete(c)
                db.session.commit()
    return redirect(request.form.get("volver") or url_for("configuracion") + "#categorias")


@app.route("/kardex")
@requiere("bodega")
def kardex():
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    q = Movimiento.query.filter(Movimiento.fecha >= ini, Movimiento.fecha < fin)
    if request.args.get("tipo") in TIPOS_MOV:
        q = q.filter(Movimiento.tipo == request.args["tipo"])
    texto = (request.args.get("q") or "").strip()
    if texto:
        # todas las palabras, en cualquier orden: código (interno, de barras, equivalencias), nombre, marca, moto,
        # documento (V-00149), tipo de movimiento o usuario
        q = q.join(Producto, Producto.id == Movimiento.producto_id).outerjoin(Usuario, Usuario.id == Movimiento.usuario_id)
        for w in normalizar(texto).split()[:8]:
            conds = [Producto.busqueda.contains(w, autoescape=True),
                     Movimiento.documento.icontains(w, autoescape=True),
                     Usuario.nombre.icontains(w, autoescape=True)]
            tipos_w = [k for k, v in TIPOS_MOV.items() if w in normalizar(v)]
            if tipos_w and len(w) >= 3:
                conds.append(Movimiento.tipo.in_(tipos_w))
            q = q.filter(or_(*conds))
    total = q.count()
    movs = q.order_by(Movimiento.fecha.desc(), Movimiento.id.desc()).limit(800).all()
    primera = db.session.query(db.func.min(Movimiento.fecha)).scalar() if texto else None
    todas = {"q": texto, "tipo": request.args.get("tipo") or "", "desde": primera.date().isoformat(),
             "hasta": ahora().date().isoformat()} if primera and (primera < ini or fin <= ahora()) else None
    return render_template("kardex.html", movs=movs, desde=desde, hasta=hasta, tipos=TIPOS_MOV, q=texto, total=total, todas=todas)


# =============================================================== compras
def items_desde_form(prefijo_costo="costo"):
    ids = request.form.getlist("producto_id")
    cants = request.form.getlist("cantidad")
    costos = request.form.getlist(prefijo_costo)
    out = []
    for i, pid in enumerate(ids):
        if not pid:
            continue
        out.append({"producto_id": pid, "cantidad": n(cants[i] if i < len(cants) else 0),
                    prefijo_costo: n(costos[i] if i < len(costos) else 0)})
    return out


def precarga_producto():
    p = db.session.get(Producto, request.args.get("p", type=int) or 0)
    return producto_json(p, ver_costo=True) if p else None


def carga_compras():
    """Trae de una vez lo que muestran los listados de compras (ítems, repuestos, pagos…): sin esto se hacía una
    consulta por cada compra y por cada repuesto, y con las conexiones ocupadas se trababa toda la app."""
    from models import CompraItem
    from sqlalchemy.orm import selectinload as sel
    return (sel(Compra.items).selectinload(CompraItem.producto), sel(Compra.pagos), sel(Compra.devoluciones),
            sel(Compra.proveedor), sel(Compra.socio))


@app.route("/compras")
@requiere("bodega")
def compras():
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    q = Compra.query
    if request.args.get("f") == "porpagar":
        q = q.filter(Compra.anulada.is_(False), Compra.pagado < Compra.total)
    else:
        q = q.filter(Compra.fecha >= ini, Compra.fecha < fin)
    from models import CompraItem
    texto = (request.args.get("q") or "").strip()
    palabras = normalizar(texto).split()[:8]

    def en_encabezado(w):
        """La palabra está en la factura, el proveedor, el socio, la nota o es el número de la compra (C-00131, c131, 131)."""
        c = [Compra.factura.icontains(w, autoescape=True), Compra.nota.icontains(w, autoescape=True),
             Compra.proveedor.has(Proveedor.nombre.icontains(w, autoescape=True))]
        num = re.fullmatch(r"(?:c-?)?0*(\d{1,8})", w)
        if num:
            c.append(Compra.numero == int(num.group(1)))
        return or_(*c)

    if palabras:
        # o todo está en el encabezado, o hay un repuesto que tiene las palabras (se puede combinar: «duke pastilla»)
        q = q.filter(or_(and_(*[en_encabezado(w) for w in palabras]),
                         Compra.items.any(CompraItem.producto.has(
                             and_(*[or_(Producto.busqueda.contains(w, autoescape=True), en_encabezado(w)) for w in palabras])))))
    n_total = q.count()
    lista = q.options(*carga_compras()).order_by(Compra.fecha.desc()).limit(400).all()
    # ítems que coinciden: la compra se abre sola y se resaltan
    hallados = {it.id for c in lista for it in c.items
                if it.producto and any(w in (it.producto.busqueda or "") for w in palabras if len(w) > 1)
                and all(w in (it.producto.busqueda or "") or w in normalizar(
                    f"{c.factura or ''} {c.nota or ''} {c.proveedor.nombre if c.proveedor else ''} c-{c.numero:05d} c{c.numero}") for w in palabras)} if palabras else set()
    todas = None
    if palabras and request.args.get("f") != "porpagar":
        primera = db.session.query(db.func.min(Compra.fecha)).scalar()
        if primera and (primera < ini or fin <= ahora()):
            todas = {"q": texto, "desde": primera.date().isoformat(), "hasta": ahora().date().isoformat()}
    por_pagar = sum(c.saldo for c in Compra.query.filter(Compra.anulada.is_(False), Compra.pagado < Compra.total).all())
    return render_template("compras.html", compras=lista, desde=desde, hasta=hasta, por_pagar=por_pagar,
                           q=texto, todas=todas, hallados=hallados, n_total=n_total,
                           total=sum(c.total for c in lista if not c.anulada))


@app.route("/compras/nueva", methods=["GET", "POST"])
@requiere("bodega")
def compra_nueva():
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    proveedores = Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all()
    if request.method == "POST":
        f = request.form
        prov = db.session.get(Proveedor, int(f.get("proveedor_id") or 0)) if (f.get("proveedor_id") or "").isdigit() else None
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
        items = items_desde_form()
        creditos = f.getlist("credito_linea")
        for i, it in enumerate(items):
            it["credito"] = i < len(creditos) and creditos[i] == "1"
        socio_pago = db.session.get(Socio, int(f.get("socio_pago") or 0)) if (f.get("socio_pago") or "").isdigit() else None
        if socio_pago:   # la pagó un socio: al proveedor no se le debe nada, todo queda por pagarle al socio
            for it in items:
                it["credito"] = True
        # Con pagos o con líneas a crédito va por el camino mixto: si todo es crédito, el formulario no manda
        # ningún pago y antes caía en «contado» y pagaba la compra completa en efectivo.
        if socio_pago:
            pago = {"pagos": []}
        elif f.getlist("pago_medio") or any(it["credito"] for it in items):
            vals, cajas = f.getlist("pago_valor"), f.getlist("pago_caja")
            pago = {"pagos": [{"medio": db.session.get(MedioPago, int(mid)) if mid.isdigit() else None,
                               "valor": n(vals[i] if i < len(vals) else 0),
                               "desde_caja": i < len(cajas) and cajas[i] == "1"}
                              for i, mid in enumerate(f.getlist("pago_medio"))]}
        else:
            pago = {"modo": f.get("modo"), "medio": medio, "desde_caja": bool(f.get("desde_caja"))}
        try:
            c = registrar_compra(current_user, prov, items, f.get("factura"), f.get("nota"),
                                 fecha_form(f.get("fecha")), pago,
                                 int(n(f.get("plazo"), 30)), actualizar_precios=bool(f.get("actualizar_precios")))
            cambios = list(c.precios_cambiados)
            if socio_pago:
                services.compra_pagada_por_socio(c, socio_pago, f.get("socio_medio"))
            db.session.commit()
            g.aviso_texto = (f"Proveedor: {c.proveedor.nombre if c.proveedor else '—'} · factura {c.factura or '—'} · total {pesos(c.total)}"
                             + (f" · la pagó el socio {c.socio.nombre}" + (f" por {c.socio_medio}" if c.socio_medio else "") + ": se le debe a él"
                                if c.socio else (" · a crédito" if (c.total or 0) - (getattr(c, 'pagado', 0) or 0) > 0.5 else "")) + "\n"
                             + "\n".join(f"{cant(it.cantidad)} × {it.producto.nombre[:50]} a {pesos(it.costo_unitario)}" for it in c.items[:12])
                             + (f"\n… y {len(c.items) - 12} más" if len(c.items) > 12 else ""))
            flash(f"Compra C-{c.numero:05d} registrada: el stock y el costo promedio quedaron actualizados."
                  + (f" Queda como deuda con {c.socio.nombre} por {pesos(c.saldo)}." if c.socio else ""), "ok")
            if cambios:
                flash("Precio detal actualizado: " + " · ".join(f"{p.codigo} {p.nombre[:30]} {pesos(a)} → {pesos(b)}" for p, a, b in cambios[:15])
                      + (f" y {len(cambios) - 15} más" if len(cambios) > 15 else ""), "ok")
            if f.get("desde_surtir"):
                pend = len(services.pendientes_por_surtir())
                flash(f"Las ventas por surtir de esta compra quedaron entregadas. {'Quedan ' + str(pend) + ' repuesto(s) por surtir.' if pend else 'Ya no queda nada por surtir. 👌'}", "ok")
                return redirect(url_for("por_surtir"))
            return redirect(url_for("compra_detalle", cid=c.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    pre, pre_lineas, prov_sel = precarga_producto(), [], None
    if request.args.get("surtir"):
        # desde «Por surtir»: carga las unidades pendientes y el costo estimado (uno o todos los repuestos)
        solo = request.args.get("p", type=int)
        filas = [r for r in _resumen_por_surtir() if not solo or r["p"].id == solo]
        pre = None
        pre_lineas = [{"p": producto_json(r["p"], ver_costo=True), "q": r["cantidad"],
                       "c": round(r["costo"] / r["cantidad"]) if r["cantidad"] else 0} for r in filas]
        lugares = {(r["p"].donde_comprar or "").strip().lower() for r in filas}
        if len(lugares) == 1 and next(iter(lugares)):
            prov_sel = next((pv.id for pv in proveedores if pv.nombre.strip().lower() == next(iter(lugares))), None)
    return render_template("compra_form.html", medios=medios, proveedores=proveedores, turno=turno_abierto(),
                           socios=Socio.query.filter_by(activo=True).order_by(Socio.nombre).all(),
                           hoy=ahora().date(), pre=pre, pre_lineas=pre_lineas, prov_sel=prov_sel, pk_credito=True,
                           desde_surtir=bool(request.args.get("surtir")))


@app.route("/compras/verificar")
@requiere("cajero")
def compras_verificar():
    """Buscar una factura de compra para verificar la mercancía que llegó."""
    q = (request.args.get("q") or "").strip()
    res = []
    if q:
        filtro = [Compra.factura.ilike(f"%{q}%")]
        digitos = re.sub(r"\D", "", q)
        if digitos:
            filtro.append(Compra.numero == int(digitos))
        res = (Compra.query.options(*carga_compras()).outerjoin(Proveedor).filter(Compra.anulada.is_(False))
               .filter(db.or_(*filtro, Proveedor.nombre.ilike(f"%{q}%")))
               .order_by(Compra.fecha.desc()).limit(30).all())
        if len(res) == 1:
            return redirect(url_for("compra_verificar", cid=res[0].id))
    recientes = [] if q else Compra.query.options(*carga_compras()).filter(Compra.anulada.is_(False)).order_by(Compra.fecha.desc()).limit(15).all()
    return render_template("compras_verificar.html", q=q, res=res, recientes=recientes)


@app.route("/compras/<int:cid>/verificar", methods=["GET", "POST"])
@requiere("cajero")
def compra_verificar(cid):
    c = get_or_404(Compra, cid)
    if request.method == "POST":
        datos = {}
        for it in c.items:
            v = (request.form.get(f"rec_{it.id}") or "").strip()
            if v != "":
                datos[str(it.id)] = max(n(v), 0)
        c.verif_datos = json.dumps(datos)
        c.verif_fecha = ahora()
        c.verif_por_id = current_user.id
        c.verif_nota = (request.form.get("nota") or "").strip()[:300] or None
        dif = c.verif_diferencias
        sin = sum(1 for _, _, r in c.verificacion if r is None)
        db.session.commit()
        if dif or sin:
            try:
                avisar_cambio("Compras", f"Verificación de la compra C-{c.numero:05d}"
                              + (f" (factura {c.factura})" if c.factura else "") + f": {len(dif)} diferencia(s)",
                              "\n".join(f"{it.producto.nombre[:50]}: facturado {cant(f)}, llegó {cant(r)}" for it, f, r in dif[:15])
                              + (f"\n{sin} repuesto(s) sin contar" if sin else "") + (f"\nNota: {c.verif_nota}" if c.verif_nota else ""),
                              url_for("compra_verificar", cid=c.id))
                db.session.commit()
            except Exception:
                db.session.rollback()
        flash("Verificación guardada: " + ("todo llegó completo ✓" if not dif and not sin
              else f"{len(dif)} diferencia(s)" + (f" y {sin} sin contar" if sin else "")) + ".", "ok" if not dif else "err")
        return redirect(url_for("compra_verificar", cid=c.id))
    return render_template("compra_verificar.html", c=c)


@app.route("/compras/<int:cid>")
@requiere("bodega")
def compra_detalle(cid):
    c = get_or_404(Compra, cid)
    from models import MOTIVOS_DEV_COMPRA
    # nota con apuntes automáticos («Venta de arrastre V-00043 · VARIOS»): la venta va en su propia franja
    venta_arr, otras = None, []
    m = re.match(r"Venta de arrastre V-(\d+)(?: · (.*))?$", (c.nota or "").strip())
    if m:
        venta_arr = Venta.query.filter_by(numero=int(m.group(1))).first()
    if venta_arr is None and c.nota:
        otras.append(c.nota)
    otras_prov = []
    if c.a_favor > 0.5:
        otras_prov = [x for x in Compra.query.filter(Compra.anulada.is_(False), Compra.id != c.id,
                                                     Compra.proveedor_id == c.proveedor_id).order_by(Compra.fecha).all()
                      if x.saldo > 0.5 and x.socio_id == c.socio_id]
    from models import Adjunto
    adj_cot = Adjunto.query.filter_by(entidad="compra", ref_id=c.id).order_by(Adjunto.id.desc()).first()
    return render_template("compra_detalle.html", c=c, factura_exacta=services.costos_de_factura(c), adj_cot=adj_cot, venta_arr=venta_arr, notas_otras=otras, otras_prov=otras_prov, medios=MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all(),
                           turno=turno_abierto(), motivos_dev=MOTIVOS_DEV_COMPRA,
                           socios=Socio.query.filter_by(activo=True).order_by(Socio.nombre).all())


@app.route("/compras/<int:cid>/total-factura", methods=["POST"])
@requiere("admin", "bodega")
def compra_total_factura(cid):
    """Vuelve al total exacto de la factura cuando una edición lo movió unos pesos por el redondeo."""
    c = get_or_404(Compra, cid)
    r = services.costos_de_factura(c)
    if not r:
        flash("El total de esta compra ya está igual al de la factura.", "info")
        return redirect(url_for("compra_detalle", cid=cid))
    try:
        antes = c.total
        services.editar_compra(c, current_user, c.proveedor, r[0], c.factura, c.nota, c.fecha, c.vence)
        avisar_cambio("Compras", f"Compra C-{c.numero:05d}: total de la factura recuperado", f"{pesos(antes)} → {pesos(c.total)}",
                      url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(f"Compra C-{c.numero:05d}: el total volvió a {pesos(c.total)}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/compras/<int:cid>/pago", methods=["POST"])
@requiere("bodega")
def compra_pago(cid):
    c = get_or_404(Compra, cid)
    medio = db.session.get(MedioPago, int(request.form.get("medio_id") or 0))
    try:
        if medio is None:
            raise ErrorNegocio("Elige el medio de pago.")
        sop = leer_soporte(request.files.get("soporte"))
        fuente = request.form.get("fuente") or ("caja" if request.form.get("desde_caja") else "sin")
        if fuente == "mayor":
            services.pagar_desde_caja_mayor(current_user, "proveedor", n(request.form.get("valor")), medio, compra=c)
        else:
            if fuente == "caja" and turno_abierto() is None:
                raise ErrorNegocio("No hay caja abierta: elige la caja mayor o abre la caja.")
            pagar_compra(c, current_user, n(request.form.get("valor")), medio, fuente == "caja")
        services._asignar_a_items(c, round(n(request.form.get("valor"))))
        poner_soporte(c.pagos[-1], sop)
        db.session.commit()
        flash((f"Pago a {c.socio.nombre} (socio) registrado" if c.socio else "Pago al proveedor registrado") + (" con su soporte." if sop else "."), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/ventas/<int:vid>/contraentrega-no-recibida", methods=["POST"])
@requiere("admin")
def venta_ce_no_recibida(vid):
    v = get_or_404(Venta, vid)
    f = request.form
    try:
        res = services.contraentrega_no_recibida(v, current_user, f.get("motivo"), n(f.get("flete")) or None, f.get("pago"),
                                                 db.session.get(MedioPago, int(f.get("medio_id") or 0)))
        g.aviso_texto = res
        db.session.commit()
        flash(res, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("venta_detalle", vid=vid))


@app.route("/ventas/<int:vid>/devuelta", methods=["POST"])
@requiere("cajero")
def venta_devuelta(vid):
    """La cajera confirma que entregó la devuelta (o dice cuánto entregó de verdad)."""
    v = get_or_404(Venta, vid)
    d = request.get_json(silent=True) or request.form
    if not (v.cambio or 0) > 0:
        return jsonify(ok=False, errores=["Esta venta no tiene devuelta."]), 400
    entregado = n(d.get("entregado")) if d.get("entregado") not in (None, "") else None
    v.devuelta_ok, v.devuelta_fecha, v.devuelta_por_id = True, ahora(), current_user.id
    v.devuelta_entregada = entregado if entregado is not None and abs(entregado - v.cambio) > 0.5 else None
    v.devuelta_nota = (d.get("nota") or "").strip()[:200] or None
    if v.devuelta_entregada is not None:
        dif = v.devuelta_entregada - v.cambio
        db.session.add(Mensaje(tipo="alerta", para="admin", url=url_for("venta_detalle", vid=v.id), autor_id=current_user.id,
                               titulo=f"Devuelta distinta en {v.folio}"[:160],
                               texto=(f"{current_user.nombre} dice que entregó {pesos(v.devuelta_entregada)} de devuelta y debía entregar "
                                      f"{pesos(v.cambio)}: {'sobran' if dif < 0 else 'faltan'} {pesos(abs(dif))} en el cajón."
                                      + (f" Nota: {v.devuelta_nota}" if v.devuelta_nota else ""))[:500]))
    db.session.commit()
    return jsonify(ok=True)


@app.route("/compras/<int:cid>/proveedor", methods=["POST"])
@requiere("bodega")
def compra_cambiar_proveedor(cid):
    c = get_or_404(Compra, cid)
    f = request.form
    try:
        nuevo = db.session.get(Proveedor, int(f.get("proveedor_id"))) if (f.get("proveedor_id") or "").isdigit() else None
        nombre = re.sub(r"\s+", " ", (f.get("nuevo_nombre") or "").strip()).upper()[:140]
        if nombre:
            lim = lambda x: re.sub(r"[^0-9a-z]", "", normalizar(x or ""))
            nuevo = next((p for p in Proveedor.query.all() if lim(p.nombre) == lim(nombre)), None)
            if nuevo is None:
                nuevo = Proveedor(nombre=nombre)
                db.session.add(nuevo)
                db.session.flush()
            nuevo.activo = True
        res = services.cambiar_proveedor_compra(c, nuevo, current_user)
        avisar_cambio("Compras", "Proveedor de compra cambiado", res, url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(res, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("compra_detalle", cid=cid))


@app.route("/compras/cruzar", methods=["GET", "POST"])
@requiere("bodega")
def compra_cruzar():
    """Subir el PDF de la cotización / factura del proveedor: queda guardado como cotización pendiente por aprobar."""
    import cotizacion_pdf as cp, json, io
    from models import CotizacionProv as Cotizacion
    proveedores = Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all()
    if request.method == "POST":
        prov = db.session.get(Proveedor, int(request.form.get("proveedor_id") or 0)) if (request.form.get("proveedor_id") or "").isdigit() else None
        archivo = request.files.get("archivo")
        if prov is None or not archivo or not archivo.filename.lower().endswith(".pdf"):
            flash("Elige el proveedor y sube el PDF de la cotización o factura.", "err")
            return redirect(url_for("compra_cruzar"))
        crudo = archivo.read()
        datos = cp.leer_pdf(io.BytesIO(crudo))
        if not datos or not datos["lineas"]:
            flash("No pude leer líneas de repuestos en ese PDF. Si es una foto o un escaneo, regístralo a mano.", "err")
            return redirect(url_for("compra_cruzar"))
        if datos.get("numero"):
            ya = Cotizacion.query.filter(Cotizacion.proveedor_id == prov.id, Cotizacion.numero == datos["numero"],
                                         Cotizacion.estado != "descartada").first()
            if ya:
                flash(f"La cotización {ya.numero} de {prov.nombre} ya se había subido"
                      + (f" y se cargó como compra C-{ya.compra.numero:05d}." if ya.estado == "aprobada" else ": sigue pendiente, aquí está."), "warn")
                return redirect(url_for("cotprov_ver", qid=ya.id))
        filas, _ = cp.cruzar(datos, prov)
        elegidos = {f["i"]: f["sug"][0][0].id for f in filas if f["sug"] and f["sug"][0][1] >= 0.6}
        q = Cotizacion(proveedor_id=prov.id, numero=datos.get("numero"), fecha_doc=datos.get("fecha"), total=datos.get("total") or 0,
                       datos=json.dumps(datos), elegidos=json.dumps(elegidos), pdf=crudo, pdf_nombre=archivo.filename[:160],
                       creado_por_id=current_user.id)
        db.session.add(q)
        db.session.commit()
        return redirect(url_for("cotprov_ver", qid=q.id))
    from models import CotizacionProv as Cotizacion
    pendientes = Cotizacion.query.filter_by(estado="pendiente").order_by(Cotizacion.creado.desc()).all()
    recientes = Cotizacion.query.filter(Cotizacion.estado != "pendiente").order_by(Cotizacion.creado.desc()).limit(8).all()
    tiger = next((p for p in proveedores if "TIGER" in (p.nombre or "").upper()), None)
    return render_template("compra_cruce.html", proveedores=proveedores, prov_sel=tiger.id if tiger else None, q=None,
                           pendientes=pendientes, recientes=recientes)


@app.route("/compras/cotizaciones/<int:qid>")
@requiere("bodega")
def cotprov_ver(qid):
    import cotizacion_pdf as cp, json
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    datos = json.loads(q.datos or "{}")
    filas, _ = cp.cruzar(datos, q.proveedor)
    mapa = q.mapa
    extra = {p.id: p for p in Producto.query.filter(Producto.id.in_(list(mapa.values()) or [0])).all()}
    for f in filas:
        pid = mapa.get(f["i"])
        f["elegido"] = extra.get(pid)
        f["sug"] = [(p, sc) for p, sc in f["sug"] if p.id != pid]
    medios = [m for m in MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all() if "contraentrega" not in m.nombre.lower()]
    return render_template("compra_cruce.html", q=q, prov=q.proveedor, datos=datos, filas=filas, medios=medios, turno=turno_abierto())


@app.route("/compras/cotizaciones/<int:qid>/elegir", methods=["POST"])
@requiere("bodega")
def cotprov_elegir(qid):
    """Guarda al instante el repuesto elegido para una línea (para que no se pierda al salir)."""
    import json
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    if q.estado != "pendiente":
        return jsonify(ok=False, error="Esta cotización ya no está pendiente."), 400
    d = request.get_json(silent=True) or {}
    mapa = {str(k): v for k, v in q.mapa.items()}
    i = str(int(d.get("i", -1)))
    if d.get("producto_id"):
        mapa[i] = int(d["producto_id"])
    else:
        mapa.pop(i, None)
    q.elegidos, q.actualizado = json.dumps(mapa), ahora()
    db.session.commit()
    hechas, total = q.avance
    return jsonify(ok=True, hechas=hechas, total=total)


@app.route("/compras/cotizaciones/<int:qid>/valor", methods=["POST"])
@requiere("bodega")
def cotprov_valor(qid):
    """Edita la cantidad y el valor unitario de una línea de la cotización (se guarda al instante)."""
    import json, cotizacion_pdf as cp
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    if q.estado != "pendiente":
        return jsonify(ok=False, error="Esta cotización ya no está pendiente."), 400
    d = request.get_json(silent=True) or {}
    datos = json.loads(q.datos or "{}")
    lineas = datos.get("lineas", [])
    i = int(d.get("i", -1))
    if not 0 <= i < len(lineas):
        return jsonify(ok=False, error="Línea no encontrada."), 400
    l = lineas[i]
    cant_n, costo_n = n(d.get("cantidad")), round(n(d.get("costo")))
    if cant_n <= 0 or costo_n <= 0:
        return jsonify(ok=False, error="La cantidad y el valor deben ser mayores a 0."), 400
    l.setdefault("orig_cantidad", l.get("cantidad"))
    l.setdefault("orig_costo", cp.costo_linea(l))
    l["cantidad"], l["costo_u"] = cant_n, costo_n
    datos["total"] = round(sum((x.get("cantidad") or 0) * cp.costo_linea(x) for x in lineas))
    q.datos, q.total, q.actualizado = json.dumps(datos, ensure_ascii=False), datos["total"], ahora()
    db.session.commit()
    return jsonify(ok=True, total=datos["total"], sub=round(cant_n * costo_n),
                   editado=(round(l["orig_costo"]) != costo_n or float(l["orig_cantidad"] or 0) != cant_n),
                   orig=f'{cant(l["orig_cantidad"])} × {pesos(l["orig_costo"])}')


@app.route("/compras/cotizaciones/<int:qid>/crear-faltantes", methods=["POST"])
@requiere("bodega")
def cotprov_crear_faltantes(qid):
    """Crea como repuestos nuevos todas las líneas que no se han emparejado, tal cual vienen en la factura:
    nombre del proveedor, código del proveedor, código interno siguiente de la app y precio por la regla de ganancia."""
    import json, cotizacion_pdf as cp
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    if q.estado != "pendiente":
        flash("Esta cotización ya no está pendiente.", "warn")
        return redirect(url_for("cotprov_ver", qid=qid))
    cfg, mapa, creados, nuevos_por_clave = config(), {str(k): v for k, v in q.mapa.items()}, [], {}
    for i, l in enumerate(q.lineas):
        if str(i) in mapa:
            continue
        k = cp.clave(l.get("codigo"), l.get("nombre"))
        if k in nuevos_por_clave:           # la misma referencia repetida en la factura → un solo repuesto
            mapa[str(i)] = nuevos_por_clave[k]
            continue
        costo = cp.costo_linea(l)
        cod = (l.get("codigo") or "").strip()[:60] or None
        if cod and Producto.query.filter(Producto.codigo.ilike(cod)).first():
            cod = None
        pr = Producto(nombre=(l.get("nombre") or "REPUESTO").strip().upper()[:160], codigo=cod, stock=0, activo=True,
                      donde_comprar=q.proveedor.nombre[:120])
        pr.precio_detal = pr.precio_por_regla(cfg, costo) or 0
        with db.session.no_autoflush:
            asignar_codigo_interno(pr)
            if not pr.codigo:
                pr.codigo = pr.codigo_interno
                if Producto.query.filter(Producto.codigo.ilike(pr.codigo)).first():
                    pr.codigo = f"MS-{pr.codigo_interno}"
        pr.actualizar_busqueda()
        db.session.add(pr)
        db.session.flush()
        mapa[str(i)] = nuevos_por_clave[k] = pr.id
        creados.append(pr)
    q.elegidos, q.actualizado = json.dumps(mapa), ahora()
    db.session.commit()
    if creados:
        flash(f"Se crearon {len(creados)} repuesto(s) nuevo(s) con los códigos internos {creados[0].codigo_interno} a "
              f"{creados[-1].codigo_interno}. Ya puedes aprobar la cotización.", "ok")
    else:
        flash("No había líneas sin repuesto.", "ok")
    return redirect(url_for("cotprov_ver", qid=qid))


@app.route("/compras/cotizaciones/<int:qid>/descartar", methods=["POST"])
@requiere("bodega")
def cotprov_descartar(qid):
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    if q.estado == "pendiente":
        q.estado, q.cerrado, q.cerrado_por_id = "descartada", ahora(), current_user.id
        db.session.commit()
        flash(f"Cotización {q.numero or ''} de {q.proveedor.nombre} descartada (no se cargó nada).", "ok")
    return redirect(url_for("compra_cruzar"))


@app.route("/compras/cotizaciones/<int:qid>/pdf")
@requiere("bodega")
def cotprov_pdf(qid):
    from models import CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    resp = make_response(q.pdf or b"")
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f'inline; filename="{(q.pdf_nombre or "cotizacion.pdf").replace(chr(34), "")}"'
    return resp


@app.route("/compras/cotizaciones/<int:qid>/aprobar", methods=["POST"])
@requiere("bodega")
def cotprov_aprobar(qid):
    """Aprueba la cotización emparejada: todo entra como UNA compra nueva al inventario, con un solo medio de pago."""
    import cotizacion_pdf as cp
    from models import ProveedorRef, CotizacionProv as Cotizacion
    q = get_or_404(Cotizacion, qid)
    if q.estado != "pendiente":
        flash("Esta cotización ya no está pendiente.", "warn")
        return redirect(url_for("cotprov_ver", qid=qid))
    f, prov, mapa = request.form, q.proveedor, q.mapa
    items, aprendidas = [], 0
    try:
        faltan = []
        for i, l in enumerate(q.lineas):
            pid = mapa.get(i)
            if pid is None or db.session.get(Producto, pid) is None:
                faltan.append(f"{i + 1}. {l['nombre']}")
                continue
            costo = cp.costo_linea(l)
            k = cp.clave(l["codigo"], l["nombre"])
            ref = db.session.query(ProveedorRef).filter_by(proveedor_id=prov.id, clave=k).first()
            if ref is None:
                db.session.add(ProveedorRef(proveedor_id=prov.id, clave=k, texto=f"{l['codigo']} {l['nombre']}"[:200], producto_id=pid))
                aprendidas += 1
            elif ref.producto_id != pid:
                ref.producto_id, ref.actualizado = pid, ahora()
                aprendidas += 1
            items.append({"producto_id": pid, "cantidad": l["cantidad"], "costo": costo})
        if faltan:
            raise ErrorNegocio(["Faltan repuestos por emparejar:"] + faltan[:10])
        forma = f.get("forma") or "credito"
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
        if forma == "contado" and medio is None:
            raise ErrorNegocio("Elige el medio con que se pagó.")
        num = (q.numero or "").strip()
        c = registrar_compra(current_user, prov, items, f"COT-{num}" if num else "", f"Cotización {num} cargada desde el PDF del proveedor.",
                             fecha_form(q.fecha_doc), {"modo": "credito"}, int(n(f.get("plazo"), 15)))
        db.session.flush()
        if forma == "contado":
            if f.get("fuente") == "caja" and (medio.es_efectivo or config().bancos_directo is False):
                if not turno_abierto():
                    raise ErrorNegocio("La caja del día está cerrada: elige «Caja mayor» o abre la caja.")
                services.pagar_compra(c, current_user, c.total, medio, True)
            else:
                services.pagar_desde_caja_mayor(current_user, "proveedor", c.total, medio, compra=c)
            for it in c.items:
                it.credito = False
            c.vence = None
        if q.pdf:
            services.adjuntar("compra", c.id, q.pdf, "application/pdf", q.pdf_nombre or f"cotizacion-{num}.pdf")
        q.estado, q.compra_id, q.cerrado, q.cerrado_por_id = "aprobada", c.id, ahora(), current_user.id
        avisar_cambio("Compras", "Compra cargada desde cotización", f"C-{c.numero:05d} · {prov.nombre} · {pesos(c.total)}", url_for("compra_detalle", cid=c.id))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
        return redirect(url_for("cotprov_ver", qid=qid))
    flash(f"Compra C-{c.numero:05d} cargada al inventario: {len(items)} repuesto(s) por {pesos(c.total)} · "
          + ("pagada." if forma == "contado" else f"a crédito, vence el {c.vence.strftime('%d/%m/%Y')}.")
          + (f" {aprendidas} nombre(s) del proveedor aprendidos para la próxima." if aprendidas else ""), "ok")
    return redirect(url_for("compra_detalle", cid=c.id))


@app.route("/compras/<int:cid>/aplicar-a-favor", methods=["POST"])
@requiere("admin")
def compra_aplicar_a_favor(cid):
    c = get_or_404(Compra, cid)
    try:
        dest = db.session.get(Compra, int(request.form.get("destino") or 0))
        if dest is None:
            raise ErrorNegocio("Elige la compra a la que pasas el saldo a favor.")
        res = services.aplicar_a_favor(c, dest, current_user, n(request.form.get("valor")) or None)
        avisar_cambio("Compras", "Saldo a favor aplicado", res, url_for("compra_detalle", cid=dest.id))
        db.session.commit()
        flash(res, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/compras/<int:cid>/pago-socio", methods=["POST"])
@requiere("admin")
def compra_pago_socio(cid):
    c = get_or_404(Compra, cid)
    try:
        so = db.session.get(Socio, int(request.form.get("socio_id") or 0))
        services.compra_pasar_a_socio(c, so, request.form.get("socio_medio"))
        db.session.commit()
        flash(f"Compra C-{c.numero:05d}: {c.proveedor.nombre if c.proveedor else 'el proveedor'} queda pagado"
              f" y el negocio le debe {pesos(c.saldo)} a {c.socio.nombre}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/compras/<int:cid>/socio-aporte", methods=["POST"])
@requiere("admin")
def compra_socio_aporte(cid):
    c = get_or_404(Compra, cid)
    try:
        inv = services.compra_socio_a_aporte(c, current_user)
        db.session.commit()
        g.aviso_modulo = "Inversión inicial"
        flash(f"{c.socio.nombre} dejó {pesos(inv.valor)} de la compra C-{c.numero:05d} como aporte: quedó en Inversión inicial y ya no se le debe.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/compras/pago/<int:pid>/medio", methods=["POST"])
@requiere("admin")
def compra_pago_medio(pid):
    """Solo administrador: cambiar el medio de pago de una compra o pasarla a crédito."""
    pg = get_or_404(PagoCompra, pid)
    cid = pg.compra_id
    val = request.form.get("medio_id") or ""
    try:
        if val == "credito":
            medio = None
        else:
            medio = db.session.get(MedioPago, int(val)) if val.isdigit() else None
            if medio is None:
                raise ErrorNegocio("Elige el nuevo medio de pago.")
        msg = services.cambiar_pago_compra(pg, current_user, medio)
        db.session.commit()
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("compra_detalle", cid=cid))


@app.route("/compras/pago/<int:pid>/soporte")
@requiere("bodega")
def compra_pago_soporte(pid):
    pg = get_or_404(PagoCompra, pid)
    if not pg.soporte_mime:
        abort(404)
    ext = "pdf" if pg.soporte_mime == "application/pdf" else "jpg"
    nombre = pg.soporte_nombre if pg.soporte_nombre and pg.soporte_nombre.lower().endswith("." + ext) \
        else f"soporte_pago_C{pg.compra_id}_{pg.id}.{ext}"
    return send_file(BytesIO(pg.soporte), mimetype=pg.soporte_mime, download_name=nombre)


@app.route("/compras/pago/<int:pid>/soporte", methods=["POST"])
@requiere("bodega")
def compra_pago_soporte_subir(pid):
    """Sube (o cambia) el soporte de un pago ya registrado."""
    pg = get_or_404(PagoCompra, pid)
    try:
        sop = leer_soporte(request.files.get("soporte"))
        if not sop:
            raise ErrorNegocio("Elige la foto o el PDF del soporte.")
        poner_soporte(pg, sop)
        db.session.commit()
        flash("Soporte del pago guardado.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=pg.compra_id))


@app.route("/compras/<int:cid>/devolver", methods=["POST"])
@requiere("bodega")
def compra_devolver(cid):
    from models import MedioPago as _MP
    c = get_or_404(Compra, cid)
    f = request.form
    cantidades = {k[4:]: n(v) for k, v in f.items() if k.startswith("dev_") and n(v) > 0}
    medio = db.session.get(_MP, int(f.get("medio_id") or 0)) if f.get("reembolso") else None
    try:
        d = services.devolver_a_proveedor(c, current_user, cantidades, f.get("motivo"), f.get("nota"), medio)
        db.session.commit()
        msg = f"Devolución {d.folio} registrada por {pesos(d.total)}."
        if d.descontado:
            msg += f" Se descontaron {pesos(d.descontado)} de lo que se le debe al proveedor."
        if d.reembolso:
            msg += f" Entraron {pesos(d.reembolso)} a la caja como reembolso."
        elif d.total - d.descontado > 0:
            msg += f" Quedan {pesos(d.total - d.descontado)} a favor con el proveedor."
        flash(msg, "ok")
        session["imprimir"] = url_for("dev_compra_ticket", did=d.id)
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/compras/devolucion/<int:did>/ticket")
@requiere("bodega")
def dev_compra_ticket(did):
    from models import DevolucionCompra
    d = get_or_404(DevolucionCompra, did)
    return render_template("ticket_dev_compra.html", d=d, c=d.compra, auto=request.args.get("imprimir") == "1")


@app.route("/compras/<int:cid>/editar", methods=["GET", "POST"])
@requiere("admin")
def compra_editar(cid):
    c = get_or_404(Compra, cid)
    if c.anulada or c.devoluciones:
        flash("Esta compra no se puede editar (está anulada o tiene devoluciones al proveedor).", "err")
        return redirect(url_for("compra_detalle", cid=cid))
    proveedores = Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all()
    if c.proveedor and c.proveedor not in proveedores:
        proveedores.append(c.proveedor)
    if request.method == "POST":
        f = request.form
        prov = db.session.get(Proveedor, int(f.get("proveedor_id") or 0)) if (f.get("proveedor_id") or "").isdigit() else None
        try:
            vence = datetime.strptime(f.get("vence"), "%Y-%m-%d").date() if f.get("vence") else None
        except ValueError:
            vence = c.vence
        try:
            cambios = services.editar_compra(c, current_user, prov, items_desde_form(), f.get("factura"), f.get("nota"),
                                             fecha_form(f.get("fecha")), vence)
            db.session.commit()
            g.aviso_texto = (f"Compra C-{c.numero:05d} editada por {current_user.nombre}\n"
                             + ("\n".join(cambios[:15]) if cambios else "Sin cambios en repuestos ni valores."))
            flash(f"Compra C-{c.numero:05d} actualizada." + (" Stock y costo promedio recalculados." if cambios else ""), "ok")
            if c.saldo > 0.5:
                flash(f"Queda por pagar al proveedor {pesos(c.saldo)}.", "info")
            elif c.a_favor > 0.5:
                flash(f"Se le pagó de más al proveedor: quedan {pesos(c.a_favor)} a favor.", "info")
            return redirect(url_for("compra_detalle", cid=c.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    lineas = [{"p": producto_json(it.producto, ver_costo=True), "q": it.cantidad, "c": it.costo_unitario}
              for it in c.items if it.producto]
    return render_template("compra_form.html", c=c, proveedores=proveedores, medios=[], turno=None,
                           hoy=ahora().date(), pre=None, pre_lineas=lineas)


@app.route("/compras/<int:cid>/anular", methods=["POST"])
@requiere("admin")
def compra_anular(cid):
    c = get_or_404(Compra, cid)
    try:
        anular_compra(c, current_user)
        db.session.commit()
        flash("Compra anulada; el stock y el costo promedio se recalcularon.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("compra_detalle", cid=cid))


@app.route("/proveedores")
@requiere("bodega")
def proveedores():
    lista = Proveedor.query.filter_by(activo=True).order_by(Proveedor.nombre).all()
    saldos = defaultdict(float)
    for c in Compra.query.filter(Compra.anulada.is_(False), Compra.pagado < Compra.total).all():
        saldos[c.proveedor_id] += c.saldo
    return render_template("proveedores.html", proveedores=lista, saldos=saldos)


@app.route("/api/proveedores", methods=["POST"])
@requiere("bodega")
def api_proveedor_nuevo():
    """Crea un proveedor desde la pantalla de compra, sin salir de ella."""
    d = request.get_json(silent=True) or {}
    nombre = re.sub(r"\s+", " ", (d.get("nombre") or "").strip()).upper()[:140]
    if len(nombre) < 2:
        return jsonify(ok=False, error="Escribe el nombre del proveedor."), 400
    nit = (d.get("nit") or "").strip()[:30] or None
    lim = lambda s: re.sub(r"[^0-9a-z]", "", normalizar(s or ""))
    for p in Proveedor.query.all():
        if (nit and p.nit and lim(p.nit) == lim(nit)) or lim(p.nombre) == lim(nombre):
            if not p.activo:
                p.activo = True
                db.session.commit()
            return jsonify(ok=True, existia=True, proveedor={"id": p.id, "nombre": p.nombre})
    p = Proveedor(nombre=nombre, nit=nit, telefono=(d.get("telefono") or "").strip()[:40] or None,
                  ciudad=(d.get("ciudad") or "").strip()[:80] or None, contacto=(d.get("contacto") or "").strip()[:120] or None)
    db.session.add(p)
    db.session.commit()
    return jsonify(ok=True, existia=False, proveedor={"id": p.id, "nombre": p.nombre})


@app.route("/proveedores/nuevo", methods=["GET", "POST"])
@app.route("/proveedores/<int:pid>/editar", methods=["GET", "POST"])
@requiere("bodega")
def proveedor_form(pid=None):
    p = get_or_404(Proveedor, pid) if pid else Proveedor()
    if request.method == "POST":
        f = request.form
        p.nombre = (f.get("nombre") or "").strip()[:140]
        for campo, largo in (("nit", 30), ("telefono", 40), ("contacto", 120), ("ciudad", 80), ("notas", 300)):
            setattr(p, campo, (f.get(campo) or "").strip()[:largo] or None)
        if f.get("archivar"):
            p.activo = False
        if len(p.nombre) < 2:
            flash("Escribe el nombre del proveedor.", "err")
        else:
            db.session.add(p)
            db.session.commit()
            flash("Proveedor guardado.", "ok")
            return redirect(request.args.get("volver") or url_for("proveedores"))
    return render_template("proveedor_form.html", p=p)


# ================================================================ ajustes
@app.route("/ajustes")
@requiere("bodega")
def ajustes():
    lista = Ajuste.query.order_by(Ajuste.fecha.desc()).limit(300).all()
    return render_template("ajustes.html", ajustes=lista)


@app.route("/ajustes/nuevo", methods=["GET", "POST"])
@requiere("bodega")
def ajuste_nuevo():
    if request.method == "POST":
        try:
            a = registrar_ajuste(current_user, request.form.get("motivo"), items_desde_form(), request.form.get("nota"))
            db.session.commit()
            flash(f"Ajuste A-{a.numero:05d} registrado.", "ok")
            return redirect(url_for("ajuste_detalle", aid=a.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    return render_template("ajuste_form.html", motivos={k: m for k, m in MOTIVOS_AJUSTE.items() if not k.startswith("toma_")}, pre=precarga_producto())


@app.route("/ajustes/<int:aid>")
@requiere("bodega")
def ajuste_detalle(aid):
    from models import TomaItem
    motivos = {i.producto_id: i.motivo for i in TomaItem.query.filter(TomaItem.ajuste_id == aid, TomaItem.motivo.isnot(None)).all()}
    return render_template("ajuste_detalle.html", a=get_or_404(Ajuste, aid), motivos=motivos)


@app.route("/ajustes/<int:aid>/anular", methods=["POST"])
@requiere("admin")
def ajuste_anular(aid):
    a = get_or_404(Ajuste, aid)
    try:
        anular_ajuste(a, current_user)
        db.session.commit()
        flash("Ajuste anulado.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("ajuste_detalle", aid=aid))


# ============================================================ toma física de inventario
def _items_toma(t):
    from models import TomaItem
    items = (TomaItem.query.options(db.joinedload(TomaItem.producto).joinedload(Producto.categoria), db.joinedload(TomaItem.ajuste))
             .filter_by(toma_id=t.id).all())
    return sorted(items, key=lambda i: ((i.producto.categoria.nombre if i.producto.categoria else "zz").lower(), i.producto.nombre.lower()))


def _pdf_toma(titulo, sub, filas, nombre, valores=False, ciega=False):
    buf = exportar.toma_fisica_pdf(titulo, sub, filas, config(), os.path.join(app.static_folder, "logo.webp"), valores, ciega)
    return send_file(buf, mimetype="application/pdf", download_name=nombre)


@app.route("/toma-fisica", methods=["GET", "POST"])
@requiere("bodega")
def tomas():
    from models import TomaFisica, TomaItem
    if request.method == "POST":
        try:
            cid = request.form.get("categoria") or ""
            t = services.crear_toma(current_user, db.session.get(Categoria, int(cid)) if cid.isdigit() else None,
                                    bool(request.form.get("agotados")), bool(request.form.get("ciega")))
            db.session.commit()
            return redirect(url_for("toma_detalle", tid=t.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
            return redirect(url_for("tomas"))
    lista = TomaFisica.query.order_by(TomaFisica.id.desc()).limit(50).all()
    con_dif = db.func.count(db.case((db.func.abs(TomaItem.fisico - db.func.coalesce(TomaItem.sistema, 0)) > 0.0005, 1)))
    avance = {tid: (tot, con, difs) for tid, tot, con, difs in
              db.session.query(TomaItem.toma_id, db.func.count(TomaItem.id), db.func.count(TomaItem.fisico), con_dif)
              .filter(TomaItem.toma_id.in_([t.id for t in lista] or [0])).group_by(TomaItem.toma_id).all()}
    # categorías ya contadas en los últimos 60 días: {id: (toma, texto de las novedades)} de la más reciente. Novedad =
    # hubo diferencias o se terminó con repuestos sin contar (sale en amarillo); sin novedades sale en verde
    categorias = Categoria.query.order_by(Categoria.nombre).all()
    nombres = {c.id: c.nombre for c in categorias}
    contadas = {}
    recientes = {t.id: t for t in lista if t.estado != "descartada" and t.fecha >= ahora() - timedelta(days=60)}
    for tid, cid, tot, con, difs in (db.session.query(TomaItem.toma_id, Producto.categoria_id, db.func.count(TomaItem.id),
                                                      db.func.count(TomaItem.fisico), con_dif)
                               .join(Producto, Producto.id == TomaItem.producto_id).filter(TomaItem.toma_id.in_(list(recientes) or [0]))
                               .group_by(TomaItem.toma_id, Producto.categoria_id).order_by(TomaItem.toma_id).all()):
        # un repuesto agregado de otra categoría no la da por contada: la toma debe ser de esa categoría o de todo
        t = recientes[tid]
        if cid in nombres and con and (tot == con or t.estado != "abierta") and (recientes[tid].alcance or "").rsplit(" · ", 1)[0] in ("Todo el inventario", nombres[cid]):
            contadas[cid] = (t, " y ".join([f"{difs} con diferencia"] * bool(difs) + [f"{tot - con} sin contar"] * (tot > con)))
    # cuántos repuestos hay por contar en cada categoría: (con existencias, incluyendo agotados); las vacías no se muestran
    cuantos = {cid: (con, tot) for cid, con, tot in services.productos_contables().with_entities(
        Producto.categoria_id, db.func.count(db.case((Producto.stock > 0, 1))), db.func.count(Producto.id)).group_by(Producto.categoria_id).all()}
    return render_template("tomas.html", cuantos=cuantos, contadas=contadas, tomas=lista, avance=avance, categorias=categorias)


@app.route("/toma-fisica/existencias.pdf")
@requiere("bodega")
def existencias_pdf():
    """Listado de lo que hay en el local según el sistema, con casilla en blanco para anotar el físico."""
    ps = (Producto.query.options(db.joinedload(Producto.categoria))
          .filter(Producto.activo.is_(True), Producto.virtual.is_(False), Producto.stock > 0,
                  or_(Producto.servicio.is_(None), Producto.servicio.is_(False)),
                  or_(Producto.origen.is_(None), Producto.origen != "sin_control")).all())
    cid = request.args.get("categoria") or ""
    if cid.isdigit():
        ps = [p for p in ps if p.categoria_id == int(cid)]
    ps.sort(key=lambda p: ((p.categoria.nombre if p.categoria else "zz").lower(), p.nombre.lower()))
    ciega = request.args.get("ciega") == "1"
    return _pdf_toma("PLANILLA DE CONTEO CIEGO" if ciega else "LISTADO DE EXISTENCIAS",
                     f"{ahora():%d/%m/%Y %I:%M %p} · {len(ps)} repuestos · {current_user.nombre}",
                     [(p, p.stock, None, None) for p in ps], f"{'conteo_ciego' if ciega else 'existencias'}_{ahora():%Y%m%d}.pdf", ciega=ciega)


def _ve_sistema(t):
    """En una toma ciega abierta nadie ve el sistema, salvo el administrador que lo pide (para revisar y ajustar)."""
    return not t.ciega or t.estado != "abierta" or (current_user.puede("admin") and request.args.get("ver") == "1")


@app.route("/toma-fisica/<int:tid>")
@requiere("bodega")
def toma_detalle(tid):
    from models import TomaFisica
    t = get_or_404(TomaFisica, tid)
    items = _items_toma(t)
    ids = {i.ajuste_id for i in items if i.ajuste_id} | {x for x in (t.ajuste_sobra_id, t.ajuste_falta_id) if x}
    docs = Ajuste.query.filter(Ajuste.id.in_(ids)).order_by(Ajuste.id).all() if ids else []
    equipo = _usuarios_toma(t)
    return render_template("toma_detalle.html", ver=_ve_sistema(t), equipo=equipo, invitados=[u for u in equipo if u.id in t.invitados_ids], t=t, items=items, docs=docs, puede=t.puede_contar(current_user), normalizar=normalizar)


@app.route("/toma-fisica/<int:tid>/pdf")
@requiere("bodega")
def toma_pdf(tid):
    from models import TomaFisica
    t = get_or_404(TomaFisica, tid)
    ciega = not _ve_sistema(t)
    solo = request.args.get("solo") == "diferencias" and not ciega
    recontar = request.args.get("solo") == "recontar" and ciega
    items = [i for i in _items_toma(t) if (not solo or i.diferencia) and (not recontar or i.diferencia and not i.ajustado)]
    filas = [(i.producto, i.sistema if i.fisico is not None else i.producto.stock, i.fisico, i.diferencia, i.motivo) for i in items]
    if ciega:       # planilla para contar: sin sistema ni diferencias; el reconteo sale con el primer conteo en blanco
        filas = [(p, None, None if recontar else fis, None) for p, _, fis, *_ in filas]
    titulo = "RECONTEO DE LA" if recontar else "DIFERENCIAS DE LA" if solo else "CONTEO CIEGO ·" if ciega else ""
    return _pdf_toma(f"{titulo} TOMA FÍSICA {t.folio}".strip(),
                     f"{t.fecha:%d/%m/%Y %I:%M %p} · {t.alcance} · {t.estado} · {len(items)} repuestos", filas,
                     f"{t.folio}{'_diferencias' if solo else '_reconteo' if recontar else ''}.pdf", solo and current_user.ve_costos, ciega)


def _usuarios_toma(t):
    """Usuarios activos que pueden entrar a la toma física, sin quien la inició."""
    return [u for u in Usuario.query.filter_by(activo=True).order_by(Usuario.nombre).all()
            if u.puede("bodega") and u.id != t.usuario_id]


@app.route("/toma-fisica/<int:tid>/invitar", methods=["POST"])
@requiere("bodega")
def toma_invitar(tid):
    from models import TomaFisica
    t = get_or_404(TomaFisica, tid)
    ids = {int(x) for x in request.form.getlist("u") if x.isdigit()}
    try:
        elegidos = [u for u in _usuarios_toma(t) if u.id in ids]
        services.invitar_a_toma(current_user, tid, elegidos)
        db.session.commit()
        flash("Ahora también pueden contar: " + ", ".join(u.nombre for u in elegidos) + "." if elegidos
              else "Ahora solo tú puedes contar en esta toma.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("toma_detalle", tid=tid))


@app.route("/toma-fisica/<int:tid>/contar", methods=["POST"])
@requiere("bodega")
def toma_contar(tid):
    d = request.get_json(silent=True) or {}
    try:
        it = services.contar_toma(current_user, tid, int(d.get("item") or 0), d.get("fisico"))
        sis = it.sistema if it.fisico is not None else (it.producto.stock or 0)
        db.session.commit()
        if it.toma.ciega and not (d.get("ver") and current_user.puede("admin")):     # conteo ciego: solo se dice si hay que volver a contarlo
            return jsonify(ok=True, fisico=it.fisico, recontar=bool(it.diferencia))
        return jsonify(ok=True, sistema=sis, fisico=it.fisico, dif=it.diferencia)
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400


@app.route("/toma-fisica/<int:tid>/motivo", methods=["POST"])
@requiere("bodega")
def toma_motivo(tid):
    d = request.get_json(silent=True) or {}
    try:
        it = services.motivo_toma(current_user, tid, int(d.get("item") or 0), d.get("motivo"))
        db.session.commit()
        return jsonify(ok=True, motivo=it.motivo or "")
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400


@app.route("/toma-fisica/<int:tid>/agregar", methods=["POST"])
@requiere("bodega")
def toma_agregar(tid):
    """Agrega un repuesto a la toma. Si es de otra categoría, primero pregunta si se pasa a la que se está contando."""
    from models import TomaFisica
    d = request.get_json(silent=True) or {}
    try:
        t, p = get_or_404(TomaFisica, tid), get_or_404(Producto, int(d.get("producto") or 0))
        cat, antes = services.categoria_de_toma(t), p.categoria.nombre if p.categoria else None
        pasar = d.get("pasar_categoria")          # sin respuesta todavía = None
        if pasar is None and cat is not None and p.categoria_id != cat.id and t.puede_contar(current_user) and not p.servicio:
            return jsonify(ok=False, preguntar=True, actual=antes, nueva=cat.nombre,
                           errores=["Este repuesto es de otra categoría. Recarga la página para elegir."])
        it = services.agregar_a_toma(current_user, tid, p, pasar is True)
        if pasar is True and antes != cat.nombre:
            avisar_cambio("Repuestos", f"{p.codigo_interno or p.codigo} {p.nombre}",
                          f"Categoría: {antes or 'sin categoría'} → {cat.nombre} (toma física {t.folio})", url_for("producto_detalle", pid=p.id))
        db.session.commit()
        return jsonify(ok=True, item=it.id)
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400


@app.route("/toma-fisica/<int:tid>/nombre", methods=["POST"])
@requiere("bodega")
def toma_nombre(tid):
    d = request.get_json(silent=True) or {}
    try:
        p, antes = services.nombre_en_toma(current_user, tid, int(d.get("item") or 0), d.get("nombre"))
        if p.nombre != antes:
            avisar_cambio("Repuestos", f"{p.codigo_interno or p.codigo} {p.nombre}", f"Nombre: {antes} → {p.nombre} (toma física)",
                          url_for("producto_detalle", pid=p.id))
        db.session.commit()
        return jsonify(ok=True, nombre=p.nombre)
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400


@app.route("/toma-fisica/<int:tid>/cerrar", methods=["POST"])
@requiere("admin")
def toma_cerrar(tid):
    """Hace los ajustes de la toma (egreso por faltantes o ingreso por sobrantes), la termina o la descarta."""
    accion = request.form.get("accion")
    try:
        if accion in ("egreso", "ingreso"):
            a = services.ajustar_toma(current_user, tid, accion)
            msg = f"{a.motivo_nombre} A-{a.numero:05d}: {len(a.items)} repuesto(s)."
            avisar_cambio("Toma física", f"Ajuste A-{a.numero:05d}", msg, url_for("ajuste_detalle", aid=a.id))
            db.session.commit()
            flash(msg, "ok")
            return redirect(url_for("toma_detalle", tid=tid, ver=1))
        if request.form.get("accion") == "descartar":
            t = services.descartar_toma(current_user, tid)
            msg = f"Toma física {t.folio} descartada: el inventario no cambió."
        else:
            t = services.terminar_toma(current_user, tid)
            msg = f"Toma física {t.folio} terminada."
        avisar_cambio("Toma física", t.folio, msg, url_for("toma_detalle", tid=tid))
        db.session.commit()
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("toma_detalle", tid=tid, ver=1))


# ============================================================ empleados
@app.route("/empleados")
@requiere("admin")
def empleados():
    return render_template("empleados.html", empleados=Empleado.query.order_by(Empleado.activo.desc(), Empleado.nombre).all())


@app.route("/empleados/nuevo", methods=["GET", "POST"])
@app.route("/empleados/<int:eid>/editar", methods=["GET", "POST"])
@requiere("admin")
def empleado_form(eid=None):
    e = get_or_404(Empleado, eid) if eid else Empleado(tipo_pago="fijo", aux_transporte=True, activo=True,
                                                       salario=config().smmlv)
    if request.method == "POST":
        f = request.form
        e.nombre = (f.get("nombre") or "").strip()[:140]
        e.documento = (f.get("documento") or "").strip()[:30] or None
        e.cargo = (f.get("cargo") or "").strip()[:80] or None
        e.telefono = (f.get("telefono") or "").strip()[:40] or None
        e.tipo_pago = f.get("tipo_pago") if f.get("tipo_pago") in TIPOS_PAGO_EMP else "fijo"
        e.salario = max(n(f.get("salario")), 0)
        e.comision_pct = min(max(pct(f.get("comision_pct")), 0), 100)
        e.aux_transporte = bool(f.get("aux_transporte"))
        e.usuario_id = int(f.get("usuario_id")) if (f.get("usuario_id") or "").isdigit() else None
        e.fecha_ingreso = _fecha(f.get("fecha_ingreso"))
        e.activo = bool(f.get("activo")) if eid else True
        if len(e.nombre) < 2:
            flash("Escribe el nombre.", "err")
        elif e.tipo_pago in ("comision", "mixto") and not e.usuario_id:
            flash("Para pagar comisión enlaza el usuario con el que vende en el POS.", "err")
        else:
            db.session.add(e)
            db.session.commit()
            flash("Empleado guardado.", "ok")
            return redirect(url_for("empleados"))
    return render_template("empleado_form.html", e=e, usuarios=Usuario.query.filter_by(activo=True).all(),
                           tipos=TIPOS_PAGO_EMP)


@app.route("/nomina")
@requiere("admin")
def nominas():
    lista = PagoNomina.query.order_by(PagoNomina.fecha_pago.desc(), PagoNomina.id.desc()).limit(300).all()
    return render_template("nominas.html", nominas=lista)


@app.route("/nomina/nueva", methods=["GET", "POST"])
@requiere("admin")
def nomina_nueva():
    cfg = config()
    hoy = ahora().date()
    f = request.form if request.method == "POST" else request.args
    emp = db.session.get(Empleado, int(f.get("empleado_id"))) if (f.get("empleado_id") or "").isdigit() else None
    desde = _fecha(f.get("desde"), hoy.replace(day=1) if hoy.day <= 15 else hoy.replace(day=16))
    hasta = _fecha(f.get("hasta"), hoy)
    dias = int(n(f.get("dias"), min((hasta - desde).days + 1, 30)))
    valores = {k: n(f.get(k)) for k in ("horas_extra", "bonificaciones", "otras_deducciones")}
    marcado = request.method == "POST" or "_c" in f
    ss = bool(f.get("seguridad_social")) if marcado else True
    pr = bool(f.get("prestaciones")) if marcado else True
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    if request.method == "POST":
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0))
        try:
            pago = nom.registrar(emp, cfg, desde, hasta, _fecha(f.get("fecha_pago"), hoy), dias,
                                 deducciones_detalle=f.get("deducciones_detalle"), seguridad_social=ss,
                                 prestaciones=pr, medio=medio, desde_caja=bool(f.get("desde_caja")),
                                 nota=f.get("nota"), usuario_id=current_user.id, **valores)
            db.session.commit()
            flash("Nómina registrada.", "ok")
            return redirect(url_for("nomina_detalle", nid=pago.id))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    calc = None
    if emp:
        calc = nom.calcular(emp, cfg, dias, nom.ventas_del_periodo(emp, desde, hasta), seguridad_social=ss,
                            prestaciones=pr, **valores)
    return render_template("nomina_form.html", empleados=Empleado.query.filter_by(activo=True).order_by(Empleado.nombre).all(),
                           emp=emp, desde=desde, hasta=hasta, dias=dias, valores=valores, calc=calc, ss=ss, pr=pr,
                           medios=medios, turno=turno_abierto(), hoy=hoy, f=f)


@app.route("/nomina/<int:nid>")
@requiere("admin")
def nomina_detalle(nid):
    return render_template("nomina_detalle.html", p=get_or_404(PagoNomina, nid))


@app.route("/nomina/<int:nid>/anular", methods=["POST"])
@requiere("admin")
def nomina_anular(nid):
    p = get_or_404(PagoNomina, nid)
    try:
        nom.anular(p, current_user.id)
        db.session.commit()
        flash("Nómina anulada.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("nomina_detalle", nid=nid))


# ================================================================ gastos
@app.route("/gastos", methods=["GET", "POST"])
@requiere("admin")
def gastos():
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    if request.method == "POST":
        f = request.form
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0))
        try:
            valor = round(n(f.get("valor")))
            desc = (f.get("descripcion") or "").strip()
            if valor <= 0:
                raise ErrorNegocio("Escribe el valor del gasto.")
            if len(desc) < 3:
                raise ErrorNegocio("Escribe la descripción.")
            if f.get("categoria") not in CATEGORIAS_GASTO:
                raise ErrorNegocio("Elige la categoría.")
            g = Gasto(fecha=fecha_form(f.get("fecha")), categoria=f["categoria"], descripcion=desc[:200], valor=valor,
                      medio=medio, usuario_id=current_user.id)
            db.session.add(g)
            db.session.flush()
            if f.get("desde_caja") and medio:
                g.mov_caja_id = mov_caja("egreso", valor, medio, f"Gasto: {desc[:150]}", "gasto", g.id, current_user.id).id
            db.session.commit()
            flash("Gasto registrado.", "ok")
            return redirect(url_for("gastos"))
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    lista = Gasto.query.filter(Gasto.fecha >= ini, Gasto.fecha < fin).order_by(Gasto.fecha.desc()).all()
    return render_template("gastos.html", fijos=invmod.fijos_del_mes(), fijos_todos=GastoFijo.query.filter_by(activo=True).order_by(GastoFijo.nombre).all(),
                           gastos=lista, categorias=CATEGORIAS_GASTO, medios=medios, desde=desde,
                           adj=__import__("models").adjuntos_de("gasto", [g.id for g in lista]),
                           hasta=hasta, total=sum(g.valor for g in lista if not g.anulado), turno=turno_abierto(),
                           hoy=ahora().date())


# ------------------------------------------------------------- gastos reportados por WhatsApp (pendientes de aprobar)
def _parse_valor(txt):
    """«$ 64.200,00» → 64200 ; «15mil» → 15000 ; «120.000» → 120000"""
    t = (txt or "").lower().replace("$", "").replace(" ", "")
    m = re.search(r"(\d+(?:[.,]\d{3})*(?:,\d{1,2})?)(mil|k)?", t)
    if not m:
        return 0
    num = m.group(1)
    if re.search(r",\d{1,2}$", num):
        num = num.rsplit(",", 1)[0]
    num = num.replace(".", "").replace(",", "")
    v = float(num or 0)
    return v * 1000 if m.group(2) else v


@app.route("/gastos/pendientes", methods=["GET", "POST"])
@requiere("admin")
def gastos_pendientes():
    from models import GastoPendiente
    if request.method == "POST":
        f = request.form
        nuevos = repetidos = 0
        try:
            filas = []
            if (f.get("pegado") or "").strip():   # varias líneas pegadas: «15.000 almuerzo»
                for linea in f["pegado"].splitlines():
                    if linea.strip():
                        filas.append({"texto": linea.strip(), "valor": _parse_valor(linea), "origen": "pegado"})
            else:
                fr = None
                if f.get("fecha_reporte"):
                    try:
                        fr = datetime.strptime(f["fecha_reporte"][:16], "%Y-%m-%dT%H:%M")
                    except ValueError:
                        fr = None
                filas.append({"tipo": f.get("tipo"), "texto": f.get("texto"), "valor": _parse_valor(f.get("valor")), "reportado_por": f.get("reportado_por"),
                              "beneficiario": f.get("beneficiario"), "medio_txt": f.get("medio_txt"), "referencia": f.get("referencia"),
                              "fecha_reporte": fr, "origen": f.get("origen") or "whatsapp"})
            sop = leer_soporte(request.files.get("soporte")) if not (f.get("pegado") or "").strip() else None
            for d in filas:
                gp, estado = services.nuevo_gasto_pendiente(current_user, d)
                nuevos += estado == "nuevo"
                repetidos += estado == "repetido"
                if gp is not None and sop:
                    services.adjuntar("pendiente", gp.id, sop[0], sop[1], sop[2])
            db.session.commit()
            que = "pago(s) de clientes" if f.get("tipo") == "ingreso" else "gasto(s)"
            flash(f"{nuevos} {que} quedaron pendientes por aprobar." + (f" {repetidos} ya estaban registrados y no se repitieron." if repetidos else ""), "ok")
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
        return redirect(url_for("gastos_pendientes"))
    pendientes = GastoPendiente.query.filter_by(estado="pendiente").order_by(GastoPendiente.fecha_reporte, GastoPendiente.id).all()
    revisados = GastoPendiente.query.filter(GastoPendiente.estado != "pendiente").order_by(GastoPendiente.revisado_fecha.desc()).limit(30).all()
    compras = [c for c in Compra.query.filter_by(anulada=False).order_by(Compra.fecha.desc()).limit(300).all() if c.saldo > 0.5]
    def sugerir(gp):   # compra del proveedor que se parece al beneficiario del comprobante
        txt = normalizar(f"{gp.beneficiario or ''} {gp.texto or ''}")
        for c in compras:
            if c.proveedor and any(len(w) > 3 and w in txt for w in normalizar(c.proveedor.nombre).split()):
                return c.id
        return None
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all()
    def medio_sug(gp):
        if getattr(gp, "medio_id", None):
            return gp.medio_id
        t = normalizar(gp.medio_txt or gp.texto or "")
        for m in medios:
            if normalizar(m.nombre).split()[0] in t:
                return m.id
        return None
    socios = Socio.query.filter_by(activo=True).order_by(Socio.nombre).all()
    def socio_sug(gp):   # el socio que reportó (por nombre) suele ser quien lo pagó
        t = normalizar(gp.reportado_por or "")
        for so in socios:
            if t and normalizar(so.nombre).split()[0] in t:
                return so.id
        return None
    cartera = [v for v in Venta.query.filter(Venta.estado.notin_(("anulada", "pagada"))).order_by(Venta.fecha.desc()).limit(600).all()
               if v.saldo > 0.5]
    _ids_cart = {v.id for v in cartera}
    for _g in pendientes:
        if getattr(_g, "venta_id", None) and _g.venta_id not in _ids_cart:
            _v = db.session.get(Venta, _g.venta_id)
            if _v is not None:
                cartera.append(_v)
                _ids_cart.add(_v.id)
    def venta_sug(gp):   # la venta a crédito del cliente que pagó (por nombre) o con ese mismo saldo
        if getattr(gp, "venta_id", None):
            return gp.venta_id
        txt = normalizar(f"{gp.beneficiario or ''} {gp.texto or ''}")
        por_nombre = [v for v in cartera if v.cliente_nombre and any(len(w) > 3 and w in txt for w in normalizar(v.cliente_nombre).split())]
        exactas = [v for v in (por_nombre or cartera) if abs(v.saldo - (gp.valor or 0)) < 1]
        return (exactas or por_nombre or [None])[0].id if (exactas or por_nombre) else None
    from models import adjuntos_de
    adj = adjuntos_de("pendiente", [g.id for g in pendientes] + [g.id for g in revisados])
    from models import Adjunto
    adjs = {}
    for a in Adjunto.query.with_entities(Adjunto.id, Adjunto.ref_id).filter(Adjunto.entidad == "pendiente",
                                                                          Adjunto.ref_id.in_([g.id for g in pendientes] or [0])).order_by(Adjunto.id):
        adjs.setdefault(a.ref_id, []).append(a.id)
    ingresos = [g for g in pendientes if g.es_ingreso]
    pendientes = [g for g in pendientes if not g.es_ingreso]
    return render_template("gastos_pendientes.html", pendientes=pendientes, revisados=revisados, compras=compras,
                           ingresos=ingresos, cartera=cartera, adj=adj, adjs=adjs, sug_venta={g.id: venta_sug(g) for g in ingresos},
                           duplicados={g.id: services.posibles_duplicados_ingreso(g) for g in ingresos},
                           dup_gasto={g.id: services.posibles_duplicados_gasto(g) for g in pendientes},
                           socios=socios, sug_socio={g.id: socio_sug(g) for g in pendientes}, categorias_inv=CATEGORIAS_INVERSION,
                           conjuntos=[c for (c,) in db.session.query(Inversion.conjunto).filter(Inversion.conjunto.isnot(None), Inversion.anulado.is_(False)).distinct().order_by(Inversion.conjunto)],
                           sug_compra={g.id: sugerir(g) for g in pendientes}, sug_medio={g.id: medio_sug(g) for g in pendientes + ingresos},
                           categorias=CATEGORIAS_GASTO, medios=medios, turno=turno_abierto(),
                           saldos_mayor=services.saldos_caja_mayor())


@app.route("/gastos/pendientes/<int:gid>/aprobar", methods=["POST"])
@requiere("admin")
def gasto_pendiente_aprobar(gid):
    from models import GastoPendiente
    gp = get_or_404(GastoPendiente, gid)
    f = request.form
    try:
        clase = f.get("clase")
        compra = db.session.get(Compra, int(f.get("compra_id") or 0)) if clase == "proveedor" else None
        socio = db.session.get(Socio, int(f.get("socio_id") or 0)) if clase == "inversion" and f.get("socio_id") else None
        res = services.aprobar_gasto_pendiente(gp, current_user, clase, n(f.get("valor")),
                                               db.session.get(MedioPago, int(f.get("medio_id") or 0)), f.get("fuente"),
                                               categoria=f.get("categoria"),
                                               descripcion=f.get("concepto_inv") if clase == "inversion" else f.get("descripcion"),
                                               compra=compra, categoria_inv=f.get("categoria_inv"), socio=socio,
                                               conjunto=f.get("conjunto"))
        if clase == "inversion":
            g.aviso_modulo = "Inversión inicial"
        db.session.commit()
        flash(f"Aprobado: {res}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("gastos_pendientes"))


@app.route("/adjunto/<int:aid>")
@requiere("cajero")
def adjunto_ver(aid):
    from models import Adjunto
    ad = get_or_404(Adjunto, aid)
    if ad.entidad == "pendiente" and not current_user.puede("admin"):
        abort(404)
    resp = make_response(ad.datos or b"")
    resp.headers["Content-Type"] = ad.mime or "application/octet-stream"
    resp.headers["Content-Disposition"] = f'inline; filename="{(ad.nombre or "comprobante").replace(chr(34), "")}"'
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/gastos/pendientes/<int:gid>/adjunto", methods=["POST"])
@requiere("admin")
def gasto_pendiente_adjunto(gid):
    from models import GastoPendiente
    gp = get_or_404(GastoPendiente, gid)
    try:
        sop = leer_soporte(request.files.get("soporte"))
        if not sop:
            raise ErrorNegocio("Elige la foto o el PDF del comprobante.")
        services.adjuntar("pendiente", gp.id, *sop)
        db.session.commit()
        flash("Comprobante adjuntado.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("gastos_pendientes") + f"#gp-{gid}")


@app.route("/gastos/pendientes/<int:gid>/aprobar-ingreso", methods=["POST"])
@requiere("admin")
def ingreso_pendiente_aprobar(gid):
    from models import GastoPendiente
    gp = get_or_404(GastoPendiente, gid)
    f = request.form
    try:
        res = services.aprobar_ingreso_pendiente(gp, current_user, db.session.get(Venta, int(f.get("venta_id") or 0)),
                                                 n(f.get("valor")), db.session.get(MedioPago, int(f.get("medio_id") or 0)),
                                                 f.get("referencia"))
        g.aviso_modulo = "Cartera"
        db.session.commit()
        flash(f"Aprobado: {res}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("gastos_pendientes"))


@app.route("/gastos/pendientes/<int:gid>/rechazar", methods=["POST"])
@requiere("admin")
def gasto_pendiente_rechazar(gid):
    from models import GastoPendiente
    gp = get_or_404(GastoPendiente, gid)
    try:
        services.rechazar_gasto_pendiente(gp, current_user, request.form.get("motivo"))
        db.session.commit()
        flash(f"Gasto reportado de {pesos(gp.valor)} rechazado ({gp.resultado}).", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("gastos_pendientes"))


# ------------------------------------------------------------- gastos fijos (se repiten cada mes)
@app.route("/gastos/fijos", methods=["POST"])
@requiere("admin")
def gastos_fijos_guardar():
    f = request.form
    gf = get_or_404(GastoFijo, int(f["id"])) if f.get("id") else GastoFijo()
    if f.get("accion") == "desactivar" and gf.id:
        gf.activo = False
        db.session.commit()
        flash(f"«{gf.nombre}» ya no se repite.", "ok")
        return redirect(url_for("gastos"))
    nombre = (f.get("nombre") or "").strip()[:120]
    valor = round(n(f.get("valor")))
    if len(nombre) < 3 or valor <= 0 or f.get("categoria") not in CATEGORIAS_GASTO:
        flash("Escribe el nombre, el valor y la categoría del gasto fijo.", "err")
        return redirect(url_for("gastos"))
    gf.nombre, gf.valor, gf.categoria = nombre, valor, f["categoria"]
    gf.dia = min(max(int(n(f.get("dia"), 1)), 1), 31)
    gf.medio_id = int(f.get("medio_id") or 0) or None
    gf.desde = _fecha(f.get("desde")) or gf.desde or ahora().date().replace(day=1)
    gf.nota = (f.get("nota") or "").strip()[:200] or None
    gf.activo = True
    db.session.add(gf)
    db.session.commit()
    flash(f"Gasto fijo «{gf.nombre}» guardado: {pesos(gf.valor)} cada mes, el día {gf.dia}.", "ok")
    return redirect(url_for("gastos"))


@app.route("/gastos/fijos/<int:fid>/pagar", methods=["POST"])
@requiere("admin")
def gasto_fijo_pagar(fid):
    gf = get_or_404(GastoFijo, fid)
    f = request.form
    hoy = ahora().date()
    per = invmod.periodo_de(hoy)
    try:
        if Gasto.query.filter_by(gasto_fijo_id=gf.id, periodo=per, anulado=False).first():
            raise ErrorNegocio(f"«{gf.nombre}» ya está pagado este mes.")
        valor = round(n(f.get("valor"), gf.valor))
        if valor <= 0:
            raise ErrorNegocio("Escribe el valor pagado.")
        medio = db.session.get(MedioPago, int(f.get("medio_id") or gf.medio_id or 0))
        mes = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
               "noviembre", "diciembre"][hoy.month]
        g = Gasto(fecha=fecha_form(f.get("fecha")), categoria=gf.categoria, descripcion=f"{gf.nombre} · {mes} {hoy.year}"[:200],
                  valor=valor, medio=medio, usuario_id=current_user.id, gasto_fijo_id=gf.id, periodo=per)
        db.session.add(g)
        db.session.flush()
        if f.get("desde_caja") and medio:
            g.mov_caja_id = mov_caja("egreso", valor, medio, f"Gasto: {g.descripcion[:150]}", "gasto", g.id, current_user.id).id
        db.session.commit()
        flash(f"Pagado: {g.descripcion} por {pesos(valor)}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("gastos"))


# ------------------------------------------------------------- inversión inicial (fundación)
@app.route("/inversion")
@requiere("admin")
def inversion():
    cfg = config()
    neta = rpt.resumen(cfg.fecha_apertura, ahora().date())["neta"] if cfg.fecha_apertura else None
    r = invmod.resumen_fundacion(cfg, neta)
    return render_template("inversion.html", r=r, categorias=CATEGORIAS_INVERSION, tipos=TIPOS_INVERSION,
                           hoy=ahora().date(), medios=[m.nombre for m in MedioPago.query.order_by(MedioPago.orden)])


def _partes_conjuntas(f, valor):
    """Reparto de un pago o aporte conjunto: casillas parte_<socio_id>. Devuelve [(socio, valor)] o un mensaje de error."""
    partes = []
    for k, v in f.items():
        if k.startswith("parte_"):
            x = round(n(v))
            if x > 0:
                so = db.session.get(Socio, int(k[6:]))
                if so:
                    partes.append((so, x))
    if len(partes) < 2:
        return "En un aporte conjunto escribe la parte de al menos dos socios."
    if abs(sum(x for _, x in partes) - valor) > 1:
        return f"Las partes suman {pesos(sum(x for _, x in partes))} y el valor es {pesos(valor)}: deben ser iguales."
    return partes


@app.route("/inversion/registro", methods=["POST"])
@requiere("admin")
def inversion_registro():
    f = request.form
    i = get_or_404(Inversion, int(f["id"])) if f.get("id") else Inversion(usuario_id=current_user.id)
    concepto = (f.get("concepto") or "").strip()[:200]
    valor = round(n(f.get("valor")))
    if len(concepto) < 3 or valor <= 0 or f.get("categoria") not in CATEGORIAS_INVERSION:
        flash("Escribe el concepto, el valor y la categoría.", "err")
        return redirect(url_for("inversion"))
    i.concepto, i.valor, i.categoria = concepto, valor, f["categoria"]
    i.tipo = f.get("tipo") if f.get("tipo") in TIPOS_INVERSION else CATEGORIAS_INVERSION[i.categoria]
    i.fecha = _fecha(f.get("fecha")) or ahora().date()
    if f.get("socio_id") == "varios":
        partes = _partes_conjuntas(f, valor)
        if isinstance(partes, str):
            flash(partes, "err")
            return redirect(url_for("inversion"))
        i.socio_id = None
        i.pagos = [InversionPago(socio=so, valor=x) for so, x in partes]
    else:
        i.socio_id = int(f.get("socio_id") or 0) or None
        i.pagos = []
    i.proveedor = (f.get("proveedor") or "").strip()[:120] or None
    i.medio = (f.get("medio") or "").strip()[:60] or None
    i.nota = (f.get("nota") or "").strip()[:300] or None
    i.conjunto = nombre_conjunto(f.get("conjunto"))
    nuevos = []
    for arch in request.files.getlist("soporte"):
        if not arch or not arch.filename:
            continue
        datos = arch.read()
        nombre = os.path.basename(arch.filename)[:160]
        if arch.filename.lower().endswith(".pdf"):
            if len(datos) > 5 * 1024 * 1024:
                flash(f"El PDF «{nombre}» pasa de 5 MB: no se guardó.", "err")
                continue
            nuevos.append(InversionSoporte(nombre=nombre, mime="application/pdf", datos=datos))
        else:
            try:
                nuevos.append(InversionSoporte(nombre=nombre, mime="image/jpeg", datos=procesar_imagen(BytesIO(datos), 1600)))
            except ErrorNegocio:
                flash(f"No pude leer «{nombre}». Usa fotos (JPG, PNG) o PDF.", "err")
    i.soportes.extend(nuevos)
    editado = bool(i.id)
    db.session.add(i)
    db.session.commit()
    flash(f"{'Actualizado' if editado else 'Registrado'}: {i.concepto} por {pesos(i.valor)}.", "ok")
    return redirect(url_for("inversion"))


@app.route("/inversion/<int:iid>/anular", methods=["POST"])
@requiere("admin")
def inversion_anular(iid):
    i = get_or_404(Inversion, iid)
    i.anulado = True
    db.session.commit()
    flash(f"Se quitó «{i.concepto}» de la inversión inicial.", "ok")
    return redirect(url_for("inversion"))


@app.route("/inversion/<int:iid>/soporte")
@requiere("admin")
def inversion_soporte(iid):
    """Primer soporte del registro (para enlaces viejos y el Excel)."""
    i = get_or_404(Inversion, iid)
    if i.soportes:
        return redirect(url_for("inversion_soporte_ver", sid=i.soportes[0].id))
    if not i.soporte:
        abort(404)
    ext = "pdf" if i.soporte_mime == "application/pdf" else "jpg"
    return send_file(BytesIO(i.soporte), mimetype=i.soporte_mime, download_name=f"soporte_{i.id}.{ext}")


@app.route("/inversion/soporte/<int:sid>")
@requiere("admin")
def inversion_soporte_ver(sid):
    s = get_or_404(InversionSoporte, sid)
    ext = "pdf" if s.mime == "application/pdf" else "jpg"
    nombre = s.nombre if s.nombre and s.nombre.lower().endswith("." + ext) else f"soporte_{s.inversion_id}_{s.id}.{ext}"
    return send_file(BytesIO(s.datos), mimetype=s.mime, download_name=nombre)


@app.route("/inversion/soporte/<int:sid>/quitar", methods=["POST"])
@requiere("admin")
def inversion_soporte_quitar(sid):
    s = get_or_404(InversionSoporte, sid)
    db.session.delete(s)
    db.session.commit()
    flash("Soporte quitado.", "ok")
    return redirect(url_for("inversion"))


@app.route("/inversion/aporte", methods=["POST"])
@requiere("admin")
def inversion_aporte():
    f = request.form
    if f.get("anular"):
        a = get_or_404(AporteSocio, int(f["anular"]))
        a.anulado = True
        db.session.commit()
        flash(f"Aporte {a.folio} de {a.socio.nombre if a.socio else 'socio'} por {pesos(a.valor)} anulado.", "ok")
        return redirect(url_for("inversion"))
    valor = round(n(f.get("valor")))
    if f.get("socio_id") == "varios" and not f.get("id"):   # aporte conjunto: una parte (y un recibo) por socio
        partes = _partes_conjuntas(f, valor) if valor > 0 else "Escribe el valor del aporte."
        if isinstance(partes, str):
            flash(partes, "err")
            return redirect(url_for("inversion"))
        grupo = secrets.token_hex(6)
        hechos = []
        for so, x in partes:
            ap = AporteSocio(fecha=_fecha(f.get("fecha")) or ahora().date(), socio=so, valor=x, grupo=grupo,
                             medio=(f.get("medio") or "").strip()[:60] or None, numero=_siguiente("sig_aporte"),
                             nota=(f.get("nota") or "").strip()[:200] or None, usuario_id=current_user.id)
            db.session.add(ap)
            hechos.append(ap)
        db.session.commit()
        flash(f"Aporte conjunto por {pesos(valor)} registrado: " + ", ".join(f"{a.folio} {a.socio.nombre} {pesos(a.valor)}" for a in hechos)
              + ". Cada socio tiene su recibo.", "ok")
        return redirect(url_for("aporte_recibo", aid=hechos[0].id))
    socio = db.session.get(Socio, int(f.get("socio_id") or 0) if (f.get("socio_id") or "").isdigit() else 0)
    if not socio or valor <= 0:
        flash("Elige el socio y escribe el valor del aporte.", "err")
        return redirect(url_for("inversion"))
    if f.get("id"):   # editar un aporte (conserva su número de recibo)
        ap = get_or_404(AporteSocio, int(f["id"]))
        ap.socio, ap.valor = socio, valor
        ap.fecha = _fecha(f.get("fecha")) or ap.fecha
        ap.medio = (f.get("medio") or "").strip()[:60] or None
        ap.nota = (f.get("nota") or "").strip()[:200] or None
        db.session.commit()
        flash(f"Aporte {ap.folio} actualizado: {socio.nombre} · {pesos(valor)}. El recibo ya muestra los datos nuevos.", "ok")
        return redirect(url_for("aporte_recibo", aid=ap.id))
    ap = AporteSocio(fecha=_fecha(f.get("fecha")) or ahora().date(), socio=socio, valor=valor,
                     medio=(f.get("medio") or "").strip()[:60] or None, numero=_siguiente("sig_aporte"),
                     nota=(f.get("nota") or "").strip()[:200] or None, usuario_id=current_user.id)
    db.session.add(ap)
    db.session.commit()
    flash(f"Aporte {ap.folio} de {socio.nombre} por {pesos(valor)} registrado.", "ok")
    return redirect(url_for("aporte_recibo", aid=ap.id))


def _datos_aporte(ap):
    r = invmod.resumen_fundacion(config())
    fila = next((x for x in r["por_socio"] if x["socio"].id == ap.socio_id), None)
    return (fila["total"] if fila else ap.valor), (fila["pct"] if fila else 0)


def _filtros_aportes():
    socio_id = int(request.args.get("socio") or 0) or None
    return _fecha(request.args.get("desde")), _fecha(request.args.get("hasta")), socio_id


@app.route("/inversion/aportes/reporte")
@requiere("admin")
def aportes_reporte():
    desde, hasta, socio_id = _filtros_aportes()
    r = invmod.reporte_aportes(config(), desde, hasta, socio_id)
    return render_template("aportes_reporte.html", r=r, socios=Socio.query.order_by(Socio.nombre).all(),
                           desde=desde, hasta=hasta, socio_id=socio_id)


@app.route("/inversion/aportes/reporte.<fmt>")
@requiere("admin")
def aportes_reporte_archivo(fmt):
    desde, hasta, socio_id = _filtros_aportes()
    return _archivo_aportes(fmt, desde, hasta, socio_id)


def _archivo_aportes(fmt, desde=None, hasta=None, socio_id=None):
    cfg = config()
    r = invmod.reporte_aportes(cfg, desde, hasta, socio_id)
    nombre = f"Aportes_socios_{ahora().date():%Y%m%d}"
    if fmt == "pdf":
        sencillo = request.args.get("modo") == "sencillo"
        buf = exportar.aportes_pdf(r, cfg, os.path.join(app.root_path, "static", "logo.webp"), sencillo=sencillo)
        return send_file(buf, mimetype="application/pdf", download_name=f"{nombre}{'_listado' if sencillo else ''}.pdf",
                         as_attachment=request.args.get("descargar") == "1")
    if fmt == "xlsx":
        sencillo = request.args.get("modo") == "sencillo"
        return send_file(exportar.aportes_excel(r, cfg, sencillo=sencillo), as_attachment=True,
                         download_name=f"{nombre}{'_listado' if sencillo else ''}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    abort(404)


@app.route("/inversion/aporte/<int:aid>/recibo")
@requiere("admin")
def aporte_recibo(aid):
    ap = get_or_404(AporteSocio, aid)
    total, pct = _datos_aporte(ap)
    tel = re.sub(r"\D", "", ap.socio.telefono or "")
    if len(tel) == 10:
        tel = "57" + tel
    return render_template("aporte_recibo.html", ap=ap, total=total, pct=pct, tel=tel, letras=invmod.en_letras(ap.valor))


@app.route("/inversion/aporte/<int:aid>/recibo.png")
@requiere("admin")
def aporte_recibo_png(aid):
    ap = get_or_404(AporteSocio, aid)
    total, pct = _datos_aporte(ap)
    base = os.path.join(app.root_path, "static")
    png = invmod.recibo_aporte_png(ap, config(), total, pct, os.path.join(base, "logo.webp"), os.path.join(base, "fonts"))
    r = send_file(BytesIO(png), mimetype="image/png", download_name=f"Recibo_{ap.folio}.png",
                  as_attachment=request.args.get("descargar") == "1")
    r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/inversion/aporte/<int:aid>/ticket")
@requiere("admin")
def aporte_ticket(aid):
    ap = get_or_404(AporteSocio, aid)
    total, pct = _datos_aporte(ap)
    return render_template("ticket_aporte.html", ap=ap, total=total, pct=pct, letras=invmod.en_letras(ap.valor),
                           auto=request.args.get("imprimir") == "1")


@app.route("/inversion/socio", methods=["POST"])
@requiere("admin")
def inversion_socio():
    f = request.form
    s = get_or_404(Socio, int(f["id"])) if f.get("id") else Socio()
    nombre = (f.get("nombre") or "").strip()[:120]
    if len(nombre) < 3:
        flash("Escribe el nombre del socio.", "err")
        return redirect(url_for("inversion"))
    s.nombre = nombre
    s.documento = (f.get("documento") or "").strip()[:30] or None
    s.telefono = (f.get("telefono") or "").strip()[:30] or None
    s.pareja = (f.get("pareja") or "").strip()[:80] or None
    s.activo = not f.get("retirado")
    db.session.add(s)
    db.session.commit()
    flash(f"Socio {s.nombre} guardado.", "ok")
    return redirect(url_for("inversion"))


@app.route("/inversion/apertura", methods=["POST"])
@requiere("admin")
def inversion_apertura():
    cfg = config()
    cfg.fecha_apertura = _fecha(request.form.get("fecha_apertura"))
    db.session.commit()
    flash("Fecha de apertura guardada.", "ok")
    return redirect(url_for("inversion"))


@app.route("/inversion/excel")
@requiere("admin")
def inversion_excel():
    return _archivo_inversion_excel()


def _archivo_inversion_excel():
    cfg = config()
    neta = rpt.resumen(cfg.fecha_apertura, ahora().date())["neta"] if cfg.fecha_apertura else None
    buf = exportar.inversion_excel(invmod.resumen_fundacion(cfg, neta), cfg, url_for("inversion_soporte", iid=0, _external=True))
    return send_file(buf, as_attachment=True, download_name=f"inversion_inicial_{ahora().date():%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/gastos/<int:gid>/anular", methods=["POST"])
@requiere("admin")
def gasto_anular(gid):
    g = get_or_404(Gasto, gid)
    if not g.anulado:
        try:
            anular_mov_caja(g.mov_caja_id, current_user.id, f"Reverso gasto: {g.descripcion[:150]}")
            services.anular_salida_mayor_de_gasto(g.id)   # si se pagó desde la caja mayor, la plata vuelve allá
            g.anulado = True
            db.session.commit()
            flash("Gasto anulado.", "ok")
        except ErrorNegocio as e:
            db.session.rollback()
            errores_flash(e)
    return redirect(url_for("gastos"))


# ============================================================== reportes
@app.route("/reportes/inventario")
@requiere("bodega")
def indicadores_inventario():
    hoy = ahora().date()
    desde = _fecha(request.args.get("desde"), hoy - timedelta(days=89))
    hasta = _fecha(request.args.get("hasta"), hoy)
    return render_template("indicadores.html", r=rpt.indicadores(desde, hasta), desde=desde, hasta=hasta,
                           abc_texto=exportar.ABC_TEXTO, abc_nota=exportar.ABC_NOTA)


@app.route("/reportes/inventario.<fmt>")
@requiere("bodega")
def indicadores_inventario_exportar(fmt):
    hoy = ahora().date()
    desde = _fecha(request.args.get("desde"), hoy - timedelta(days=89))
    hasta = _fecha(request.args.get("hasta"), hoy)
    r = rpt.indicadores(desde, hasta)
    nombre = f"Indicadores_inventario_{desde:%Y%m%d}_{hasta:%Y%m%d}"
    if fmt == "xlsx":
        return send_file(exportar.indicadores_excel(r, desde, hasta, config()), as_attachment=True, download_name=nombre + ".xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if fmt == "pdf":
        buf = exportar.indicadores_pdf(r, desde, hasta, config(), os.path.join(app.root_path, "static", "logo.webp"), current_user.nombre)
        return send_file(buf, mimetype="application/pdf", download_name=nombre + ".pdf", as_attachment=request.args.get("descargar") == "1")
    abort(404)


@app.route("/reportes")
@requiere("admin")
def reportes():
    desde, hasta = periodo()
    r = rpt.resumen(desde, hasta)
    prods = Producto.query.filter_by(activo=True).all()
    por_cat = defaultdict(float)
    for p in prods:
        por_cat[p.categoria.nombre if p.categoria else "Sin categoría"] += p.valor_inventario
    ini, fin = rango_dt(desde, hasta)
    por_vendedor = defaultdict(lambda: [0, 0.0, 0.0])
    for v in r["ventas"]:
        vend = v.vendedor or v.usuario
        k = vend.nombre if vend else "—"
        por_vendedor[k][0] += 1
        por_vendedor[k][1] += v.neto
        por_vendedor[k][2] += v.ganancia
    serie = [(d.strftime("%d/%m"), round(v), round(u)) for d, v, u in r["serie"]]
    return render_template("reportes.html", serie=serie, r=r, desde=desde, hasta=hasta, top=rpt.top_productos(desde, hasta, 20),
                           quietos=rpt.sin_movimiento(), valor_inv=sum(p.valor_inventario for p in prods),
                           por_cat=sorted(por_cat.items(), key=lambda x: -x[1]),
                           por_vendedor=sorted(por_vendedor.items(), key=lambda x: -x[1][1]),
                           tienda=sum(v.neto for v in r["ventas"] if v.origen == "tienda"),
                           preventa=sum(v.neto for v in r["ventas"] if v.origen == "preventa"))


@app.route("/reportes/diario")
@requiere("admin")
def reporte_diario():
    hoy = ahora().date()
    dia = min(_fecha(request.args.get("dia"), hoy), hoy)
    d = rpt.resumen_dia(dia)
    return render_template("reporte_diario.html", d=d, anterior=(dia - timedelta(days=1)).isoformat(),
                           siguiente_dia=(dia + timedelta(days=1)).isoformat() if dia < hoy else None,
                           texto=rpt.texto_dia(d, config().nombre))


@app.route("/reportes/movimientos")
@requiere("admin")
def reporte_movimientos():
    desde, hasta = _rango_movimientos()
    plata, kardex = rpt.movimientos(desde, hasta)
    return render_template("reporte_movimientos.html", plata=plata, kardex=kardex, desde=desde, hasta=hasta)


@app.route("/reportes/movimientos.xlsx")
@requiere("admin")
def movimientos_excel():
    desde, hasta = _rango_movimientos()
    return send_file(rpt.excel_movimientos(desde, hasta, config()), as_attachment=True,
                     download_name=f"movimientos_{desde:%Y%m%d}_{hasta:%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _rango_movimientos():
    hoy = ahora().date()
    desde = _fecha(request.args.get("desde"), hoy)
    hasta = _fecha(request.args.get("hasta"), hoy)
    return min(desde, hasta), max(desde, hasta)


@app.route("/reportes/excel")
@requiere("admin")
def reportes_excel():
    desde, hasta = periodo()
    return send_file(rpt.excel(desde, hasta, config()), as_attachment=True,
                     download_name=f"reporte_{desde:%Y%m%d}_{hasta:%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ============================================================== usuarios
@app.route("/usuarios")
@requiere("admin")
def usuarios():
    return render_template("usuarios.html", usuarios=Usuario.query.order_by(Usuario.activo.desc(), Usuario.nombre).all())


@app.route("/usuarios/nuevo", methods=["GET", "POST"])
@app.route("/usuarios/<int:uid>/editar", methods=["GET", "POST"])
@requiere("admin")
def usuario_form(uid=None):
    u = get_or_404(Usuario, uid) if uid else Usuario(rol="cajero", activo=True)
    if request.method == "POST":
        f = request.form
        u.nombre = (f.get("nombre") or "").strip()[:120]
        u.usuario = (f.get("usuario") or "").strip().lower()[:60]
        rol = f.get("rol") if f.get("rol") in ROLES else "cajero"
        activo = bool(f.get("activo")) if uid else True
        clave = f.get("clave") or ""
        errores = []
        if len(u.nombre) < 2 or len(u.usuario) < 3:
            errores.append("Escribe el nombre y un usuario de al menos 3 letras.")
        with db.session.no_autoflush:
            duplicado = Usuario.query.filter(Usuario.usuario == u.usuario, Usuario.id != (u.id or 0)).first()
        if duplicado:
            errores.append("Ese usuario ya existe.")
        if not uid and len(clave) < 6:
            errores.append("La clave debe tener al menos 6 caracteres.")
        if uid and clave and len(clave) < 6:
            errores.append("La clave debe tener al menos 6 caracteres.")
        if u.id == current_user.id and (rol not in ("admin", "desarrollador") or not activo):
            errores.append("No puedes quitarte a ti mismo el rol de administrador ni desactivarte.")
        if errores:
            for m in errores:
                flash(m, "err")
            db.session.rollback()
        else:
            u.rol, u.activo = rol, activo
            u.caja_facil = bool(f.get("caja_facil"))
            if clave:
                u.set_password(clave)
            db.session.add(u)
            db.session.commit()
            flash("Usuario guardado.", "ok")
            return redirect(url_for("usuarios"))
    return render_template("usuario_form.html", u=u)


# ========================================================= configuración
@app.route("/socios/<token>")
def socios_reporte(token):
    """Reporte de solo consulta para los socios: enlace secreto, sin usuario ni clave."""
    import socios as rep_socios
    cfg = config()
    if not (cfg.socios_activo and cfg.socios_token and secrets.compare_digest(token, cfg.socios_token)):
        abort(404)
    d = rep_socios.datos(cfg, request.args.get("p", "hoy"), request.args.get("desde"), request.args.get("hasta"))
    try:
        cfg.socios_visitas = (cfg.socios_visitas or 0) + 1
        cfg.socios_ultima = ahora()
        db.session.commit()
    except Exception:
        db.session.rollback()
    resp = Response(render_template("socios_reporte.html", d=d, token=token, PERIODOS=rep_socios.PERIODOS))
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _token_socios_ok(token):
    cfg = config()
    if not (cfg.socios_activo and cfg.socios_token and secrets.compare_digest(token, cfg.socios_token)):
        abort(404)


@app.route("/socios/<token>/aportes.<fmt>")
def socios_aportes_archivo(token, fmt):
    """Los mismos PDF y Excel del reporte de aportes, para el enlace de socios (sin usuario)."""
    _token_socios_ok(token)
    resp = _archivo_aportes(fmt)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/socios/<token>/inversion.xlsx")
def socios_inversion_excel(token):
    _token_socios_ok(token)
    resp = _archivo_inversion_excel()
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/configuracion", methods=["GET", "POST"])
@requiere("admin")
def configuracion():
    cfg = config()
    if request.method == "POST":
        f = request.form
        sec = f.get("seccion")
        if sec == "negocio":
            cfg.nombre = (f.get("nombre") or "").strip()[:120] or "Moto Speed"
            for campo, largo in (("eslogan", 160), ("nit", 30), ("direccion", 200), ("ciudad", 80), ("telefono", 40),
                                 ("email", 120), ("mensaje_recibo", 300)):
                setattr(cfg, campo, (f.get(campo) or "").strip()[:largo] or None)
            cfg.whatsapp = "".join(ch for ch in (f.get("whatsapp") or "") if ch.isdigit())[:15] or None
            cfg.ancho_ticket = 58 if f.get("ancho_ticket") == "58" else 80
            coords = leer_coordenadas(f.get("ubicacion"))
            if coords:
                cfg.lat, cfg.lng = coords
            elif not (f.get("ubicacion") or "").strip():
                cfg.lat = cfg.lng = None
            logo = request.files.get("logo")
            if logo and logo.filename:
                try:
                    cfg.logo = procesar_imagen(logo, 500)
                    cfg.logo_mime = "image/jpeg"
                    cfg.logo_v = (cfg.logo_v or 0) + 1
                except ErrorNegocio as e:
                    errores_flash(e)
            if f.get("quitar_logo"):
                cfg.logo = None
                cfg.logo_v = (cfg.logo_v or 0) + 1
        elif sec == "guia":
            for campo, largo in (("guia_prefijo", 12), ("guia_codigo", 40), ("guia_transportadora", 60), ("guia_servicio", 60),
                                 ("guia_rem_nombre", 120), ("guia_rem_doc", 30), ("guia_rem_tel", 40), ("guia_rem_ciudad", 80),
                                 ("guia_rem_dir", 200)):
                setattr(cfg, campo, (f.get(campo) or "").strip()[:largo].upper() or "")
            if (f.get("sig_guia") or "").isdigit():
                cfg.sig_guia = max(int(f.get("sig_guia")), 1)
        elif sec == "ventas":
            cfg.cobra_iva = bool(f.get("cobra_iva"))
            cfg.iva_defecto = pct(f.get("iva_defecto"), 19)
            cfg.permitir_sin_stock = bool(f.get("permitir_sin_stock"))
            cfg.margen_detal = pct(f.get("margen_detal"), 35)
            cfg.margen_mayor = pct(f.get("margen_mayor"), 20)
            cfg.margen_taller = pct(f.get("margen_taller"), 25)
        elif sec == "tienda":
            arch = request.files.get("sello_pagos")
            if f.get("quitar_sello"):
                cfg.sello_pagos, cfg.sello_pagos_mime = None, None
                cfg.sello_pagos_v = (cfg.sello_pagos_v or 0) + 1
            elif arch and arch.filename:
                datos_img = arch.read()
                mime = (arch.mimetype or "").lower()
                if mime not in ("image/png", "image/jpeg", "image/webp", "image/svg+xml") or len(datos_img) > 3_000_000:
                    flash("El sello de medios de pago debe ser una imagen PNG, JPG, WEBP o SVG de máximo 3 MB.", "err")
                    return redirect(url_for("configuracion") + "#tienda")
                cfg.sello_pagos, cfg.sello_pagos_mime = datos_img, mime
                cfg.sello_pagos_v = (cfg.sello_pagos_v or 0) + 1
            cfg.tienda_activa = bool(f.get("tienda_activa"))
            cfg.tienda_muestra_agotados = bool(f.get("tienda_muestra_agotados"))
            cfg.tienda_mensaje = (f.get("tienda_mensaje") or "").strip()[:300] or None
            cfg.tienda_envio = (f.get("tienda_envio") or "").strip()[:300] or None
            cfg.reserva_horas = max(int(n(f.get("reserva_horas"), 48)), 1)
            for campo in ("horario_lv", "horario_sab", "horario_dom"):
                setattr(cfg, campo, limpiar_horario(f.get(campo)))
            for campo in ("facebook_url", "instagram_url"):
                url = (f.get(campo) or "").strip()[:200]
                if url and not url.startswith(("http://", "https://")):
                    url = "https://" + url
                setattr(cfg, campo, url or None)
        elif sec == "socios":
            accion = f.get("accion")
            if accion == "nuevo" or (accion == "activar" and not cfg.socios_token):
                cfg.socios_token = secrets.token_urlsafe(24)
                cfg.socios_activo = True
            elif accion == "activar":
                cfg.socios_activo = True
            elif accion == "desactivar":
                cfg.socios_activo = False
            db.session.commit()
            flash({"nuevo": "Enlace nuevo generado: el anterior ya no funciona. Compártelo otra vez con los socios.",
                   "activar": "Enlace para socios activado.", "desactivar": "Enlace para socios desactivado: ya nadie puede abrirlo."}
                  .get(accion, "Listo."), "ok")
            return redirect(url_for("configuracion") + "#socios")
        elif sec == "fe":
            cfg.fe_activa = bool(f.get("fe_activa"))
            try:
                cfg.fe_desde = datetime.strptime(f.get("fe_desde") or "", "%Y-%m-%d").date()
            except ValueError:
                cfg.fe_desde = cfg.fe_desde or (ahora().date() if cfg.fe_activa else None)
            cfg.fe_url = (f.get("fe_url") or "").strip()[:200] or None
            cfg.fe_modo = "todas" if f.get("fe_modo") == "todas" else "pedido"
            cfg.fe_uvt = n(f.get("fe_uvt"), cfg.fe_uvt or 52374)
            cfg.fe_tope_uvt = n(f.get("fe_tope_uvt"), cfg.fe_tope_uvt or 3500)
            cfg.fe_aviso_pct = pct(f.get("fe_aviso_pct"), cfg.fe_aviso_pct or 80)
        elif sec == "nomina":
            cfg.smmlv = n(f.get("smmlv"), cfg.smmlv)
            cfg.aux_transporte = n(f.get("aux_transporte"), cfg.aux_transporte)
            cfg.nom_arl_pct = pct(f.get("nom_arl_pct"), cfg.nom_arl_pct)
            cfg.nom_salud_empleador = bool(f.get("nom_salud_empleador"))
        elif sec == "medio":
            mid = f.get("id")
            m = db.session.get(MedioPago, int(mid)) if (mid or "").isdigit() else MedioPago()
            nombre = (f.get("nombre") or "").strip()[:60]
            if not nombre:
                flash("Escribe el nombre del medio de pago.", "err")
                return redirect(url_for("configuracion") + "#medios")
            m.nombre = nombre
            if not m.es_efectivo or m.id is None:
                m.tipo = f.get("tipo") if f.get("tipo") in TIPOS_MEDIO and f.get("tipo") != "efectivo" else "transferencia"
            m.detalle = (f.get("detalle") or "").strip()[:160] or None
            m.orden = int(n(f.get("orden"), 10))
            if "gmf" in f:
                m.gmf = 0 if m.es_efectivo else max(min(n(f.get("gmf"), 0), 50), 0)
            m.activo = True if m.es_efectivo else bool(f.get("activo"))
            db.session.add(m)
            db.session.commit()
            flash("Medio de pago guardado.", "ok")
            return redirect(url_for("configuracion") + "#medios")
        db.session.commit()
        flash("Configuración guardada.", "ok")
        return redirect(url_for("configuracion") + "#" + (sec or ""))
    wompi_info = {"activo": wompi.activo(), "prueba": wompi.es_prueba(), "publica": bool(wompi.llave_publica()),
                  "integridad": bool(os.getenv("WOMPI_INTEGRITY_SECRET")), "eventos": bool(os.getenv("WOMPI_EVENTS_SECRET")),
                  "privada": bool(os.getenv("WOMPI_PRIVATE_KEY")), "url_eventos": url_for("wompi_eventos", _external=True),
                  "cobros": CobroWompi.query.order_by(CobroWompi.id.desc()).limit(15).all()}
    return render_template("configuracion.html", wompi_info=wompi_info, ESTADOS_WOMPI=wompi.ESTADOS, METODOS_WOMPI=wompi.METODOS,
                           medios=MedioPago.query.order_by(MedioPago.orden, MedioPago.id).all(),
                           categorias=Categoria.query.order_by(Categoria.nombre).all(),
                           conteo_cat={c: n_ for c, n_ in db.session.query(Producto.categoria_id, db.func.count(Producto.id))
                                       .group_by(Producto.categoria_id).all()})


# ============================================================== preventa
def leer_coordenadas(texto):
    """Saca lat,lng de «7.89, -72.50», de un enlace largo de Google Maps (@lat,lng o q=lat,lng)."""
    import re
    t = (texto or "").strip()
    if not t:
        return None
    for patron in (r"@(-?\d{1,2}\.\d+),\s*(-?\d{1,3}\.\d+)", r"[?&](?:q|query|ll|destination)=(-?\d{1,2}\.\d+),\s*(-?\d{1,3}\.\d+)",
                   r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)", r"^(-?\d{1,2}\.\d+)\s*[,;]\s*(-?\d{1,3}\.\d+)$"):
        m = re.search(patron, t)
        if m:
            lat, lng = float(m.group(1)), float(m.group(2))
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return lat, lng
    return None


def maps_lugar(c):
    return "https://www.google.com/maps/search/?api=1&query=" + quote(c.destino_maps) if c.destino_maps else ""


def maps_llegar(c):
    return ("https://www.google.com/maps/dir/?api=1&travelmode=driving&destination=" + quote(c.destino_maps)
            if c.destino_maps else "")


def origen_local():
    cfg = config()
    if cfg.lat is not None and cfg.lng is not None:
        return f"{cfg.lat:.6f},{cfg.lng:.6f}"
    return ", ".join(x for x in (cfg.direccion, cfg.ciudad) if x)


def maps_tramos(clientes, desde_local=True):
    """Google Maps admite hasta 9 paradas intermedias por enlace: se parte la ruta en tramos."""
    paradas = [c.destino_maps for c in clientes if c.destino_maps]
    if not paradas:
        return []
    tramos, origen = [], (origen_local() if desde_local else "")
    for i in range(0, len(paradas), 10):
        grupo = paradas[i:i + 10]
        url = "https://www.google.com/maps/dir/?api=1&travelmode=driving"
        if origen:
            url += "&origin=" + quote(origen)
        url += "&destination=" + quote(grupo[-1])
        if len(grupo) > 1:
            url += "&waypoints=" + quote("|".join(grupo[:-1]))
        tramos.append({"url": url, "desde": i + 1, "hasta": i + len(grupo)})
        origen = grupo[-1]
    return tramos


def distancia(a, b):
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 12742 * asin(sqrt(h))


def ordenar_por_cercania(clientes):
    """Vecino más cercano desde el local: sencillo y suficiente para una ruta de barrio."""
    cfg = config()
    con = [c for c in clientes if c.tiene_ubicacion]
    sin = [c for c in clientes if not c.tiene_ubicacion]
    actual = (cfg.lat, cfg.lng) if cfg.lat is not None else ((con[0].lat, con[0].lng) if con else None)
    orden = []
    while con:
        sig = min(con, key=lambda c: distancia(actual, (c.lat, c.lng)))
        orden.append(sig)
        con.remove(sig)
        actual = (sig.lat, sig.lng)
    return orden + sin


def ruta_json(clientes):
    return [{"id": c.id, "n": i + 1, "nombre": c.nombre, "lat": c.lat, "lng": c.lng} for i, c in enumerate(clientes)
            if c.tiene_ubicacion]


def rutas_de(usuario):
    q = Ruta.query.filter_by(activa=True)
    if not usuario.puede("admin"):
        q = q.filter(Ruta.usuario_id == usuario.id)
    return q.order_by(Ruta.dia.is_(None), Ruta.dia, Ruta.nombre).all()


@app.route("/preventa")
@requiere("preventista")
def mi_ruta():
    rutas = rutas_de(current_user)
    hoy = ahora()
    ruta = None
    if request.args.get("ruta", type=int):
        ruta = next((r for r in rutas if r.id == request.args.get("ruta", type=int)), None)
    if ruta is None:
        ruta = next((r for r in rutas if r.dia == hoy.weekday()), None) or (rutas[0] if rutas else None)
    clientes = ruta.clientes_orden() if ruta else []
    ini = datetime.combine(hoy.date(), datetime.min.time())
    visitas_hoy = {}
    for v in Visita.query.filter(Visita.fecha >= ini, Visita.usuario_id == current_user.id).order_by(Visita.fecha).all():
        visitas_hoy[v.cliente_id] = v
    saldos = defaultdict(float)
    for v in Venta.query.filter(Venta.estado == "credito", Venta.cliente_id.in_([c.id for c in clientes] or [0])).all():
        saldos[v.cliente_id] += v.saldo
    ultima = {}
    for cid, f in (db.session.query(Venta.cliente_id, db.func.max(Venta.fecha))
                   .filter(Venta.estado != "anulada", Venta.cliente_id.in_([c.id for c in clientes] or [0]))
                   .group_by(Venta.cliente_id).all()):
        ultima[cid] = (hoy - f).days
    pendientes = [c for c in clientes if c.id not in visitas_hoy]
    return render_template("preventa_ruta.html", rutas=rutas, ruta=ruta, clientes=clientes, visitas=visitas_hoy,
                           saldos=saldos, ultima=ultima, tramos=maps_tramos(pendientes), tramos_todo=maps_tramos(clientes),
                           lugar=maps_lugar, llegar=maps_llegar, wa=wa_link, resultados=RESULTADOS_VISITA,
                           puntos=ruta_json(clientes), hoy=hoy, DIAS=DIAS,
                           pedidos_hoy=Pedido.query.filter(Pedido.vendedor_id == current_user.id, Pedido.fecha >= ini)
                           .filter(Pedido.estado != "cancelado").all())


@app.route("/preventa/visita", methods=["POST"])
@requiere("preventista")
def preventa_visita():
    c = get_or_404(Cliente, int(request.form.get("cliente_id") or 0))
    try:
        registrar_visita(current_user, c, request.form.get("resultado"), request.form.get("nota"),
                         pct(request.form.get("lat"), None), pct(request.form.get("lng"), None))
        db.session.commit()
        flash(f"Visita a {c.nombre} registrada.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("mi_ruta", ruta=request.form.get("ruta_id")) + f"#c{c.id}")


@app.route("/preventa/cliente/<int:cid>/ubicacion", methods=["POST"])
@requiere("preventista")
def preventa_ubicacion(cid):
    c = get_or_404(Cliente, cid)
    d = request.get_json(silent=True) or {}
    try:
        lat, lng = float(d.get("lat")), float(d.get("lng"))
    except (TypeError, ValueError):
        return jsonify(ok=False, errores=["No llegó la ubicación."]), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify(ok=False, errores=["Ubicación inválida."]), 400
    c.lat, c.lng = lat, lng
    db.session.commit()
    return jsonify(ok=True)


@app.route("/preventa/cliente/<int:cid>/pedido")
@requiere("preventista")
def preventa_pedido_form(cid):
    c = get_or_404(Cliente, cid)
    ruta_id = request.args.get("ruta", type=int)
    return render_template("preventa_pedido.html", c=c, ruta_id=ruta_id, saldo=saldo_cliente(c))


@app.route("/preventa/productos")
@requiere("preventista")
def preventa_productos():
    lista = request.args.get("lista") if request.args.get("lista") in LISTAS_PRECIO else "detal"
    reservado = reservado_por_producto()
    out = []
    for p in buscar_productos(request.args.get("q"), 30):
        d = producto_json(p, reservado)
        d["precio"] = p.precio(lista)
        d["disp"] = p.disponible(reservado)
        out.append(d)
    return jsonify(out)


@app.route("/preventa/pedido", methods=["POST"])
@requiere("preventista")
def preventa_pedido():
    d = request.get_json(silent=True) or {}
    c = db.session.get(Cliente, int(d.get("cliente_id") or 0))
    try:
        ped = crear_pedido_preventa(current_user, c, d.get("items"), d.get("nota"), d.get("lat"), d.get("lng"))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return jsonify(ok=True, folio=ped.folio, total=ped.total,
                   url=url_for("mi_ruta", ruta=d.get("ruta_id")) + f"#c{c.id}",
                   wa=wa_link(c.telefono, f"Hola {c.nombre}, te saluda {current_user.nombre} de {config().nombre}. "
                                          f"Tu pedido {ped.folio} por {pesos(ped.total)} quedó registrado. ¡Gracias!")
                   if c.telefono else "")


@app.route("/preventa/mis-pedidos")
@requiere("preventista")
def preventa_mis_pedidos():
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    q = Pedido.query.filter(Pedido.origen == "preventa", Pedido.fecha >= ini, Pedido.fecha < fin)
    if not current_user.puede("admin"):
        q = q.filter(Pedido.vendedor_id == current_user.id)
    lista = q.order_by(Pedido.fecha.desc()).all()
    return render_template("preventa_mis_pedidos.html", pedidos=lista, desde=desde, hasta=hasta,
                           total=sum(p.total for p in lista if p.estado != "cancelado"),
                           confirmado=sum(p.total for p in lista if p.estado == "confirmado"))


@app.route("/preventa/cliente-nuevo", methods=["GET", "POST"])
@requiere("preventista")
def preventa_cliente_nuevo():
    rutas = rutas_de(current_user)
    if request.method == "POST":
        f = request.form
        nombre = (f.get("nombre") or "").strip()
        doc = (f.get("documento") or "").strip()[:30] or None
        if len(nombre) < 2:
            flash("Escribe el nombre del local o del cliente.", "err")
        elif doc and Cliente.query.filter_by(documento=doc).first():
            flash("Ya existe un cliente con ese documento.", "err")
        else:
            ruta_id = int(f.get("ruta_id")) if (f.get("ruta_id") or "").isdigit() else None
            if ruta_id and ruta_id not in [r.id for r in rutas]:
                ruta_id = None
            c = Cliente(nombre=nombre[:140], documento=doc, telefono=(f.get("telefono") or "").strip()[:40] or None,
                        direccion=(f.get("direccion") or "").strip()[:200] or None,
                        barrio=(f.get("barrio") or "").strip()[:80] or None,
                        lista=f.get("lista") if f.get("lista") in LISTAS_PRECIO else "taller",
                        notas=(f.get("notas") or "").strip()[:300] or None, ruta_id=ruta_id,
                        orden_ruta=(db.session.query(db.func.max(Cliente.orden_ruta)).filter(Cliente.ruta_id == ruta_id)
                                    .scalar() or 0) + 1 if ruta_id else 0)
            coords = leer_coordenadas(f.get("ubicacion"))
            if coords:
                c.lat, c.lng = coords
            db.session.add(c)
            db.session.commit()
            flash(f"{c.nombre} quedó registrado{' en la ruta' if ruta_id else ''}.", "ok")
            return redirect(url_for("mi_ruta", ruta=ruta_id) if ruta_id else url_for("mi_ruta"))
    return render_template("preventa_cliente.html", rutas=rutas)


# ------------------------------------------------------------ rutas (admin)
@app.route("/rutas")
@requiere("admin")
def rutas():
    lista = Ruta.query.order_by(Ruta.activa.desc(), Ruta.dia.is_(None), Ruta.dia, Ruta.nombre).all()
    return render_template("rutas.html", rutas=lista, sin_ruta=Cliente.query.filter_by(activo=True, ruta_id=None).count())


@app.route("/rutas/nueva", methods=["GET", "POST"])
@app.route("/rutas/<int:rid>/editar", methods=["GET", "POST"])
@requiere("admin")
def ruta_form(rid=None):
    r = get_or_404(Ruta, rid) if rid else Ruta(activa=True)
    if request.method == "POST":
        f = request.form
        r.nombre = (f.get("nombre") or "").strip()[:80]
        r.dia = int(f.get("dia")) if (f.get("dia") or "").isdigit() and int(f.get("dia")) < 7 else None
        r.usuario_id = int(f.get("usuario_id")) if (f.get("usuario_id") or "").isdigit() else None
        r.notas = (f.get("notas") or "").strip()[:300] or None
        r.activa = bool(f.get("activa")) if rid else True
        if len(r.nombre) < 2:
            flash("Escribe el nombre de la ruta (ej. Ruta Norte).", "err")
        else:
            db.session.add(r)
            db.session.commit()
            flash("Ruta guardada.", "ok")
            return redirect(url_for("ruta_detalle", rid=r.id))
    return render_template("ruta_form.html", r=r, DIAS=DIAS,
                           preventistas=Usuario.query.filter(Usuario.activo.is_(True),
                                                             Usuario.rol.in_(["preventista", "admin", "desarrollador"])).all())


@app.route("/rutas/<int:rid>")
@requiere("admin")
def ruta_detalle(rid):
    r = get_or_404(Ruta, rid)
    clientes = r.clientes_orden()
    hoy = ahora()
    hace30 = hoy - timedelta(days=30)
    ventas30 = defaultdict(float)
    for v in Venta.query.filter(Venta.fecha >= hace30, Venta.estado != "anulada",
                                Venta.cliente_id.in_([c.id for c in clientes] or [0])).all():
        ventas30[v.cliente_id] += v.neto
    disponibles = Cliente.query.filter(Cliente.activo.is_(True), or_(Cliente.ruta_id.is_(None), Cliente.ruta_id != r.id)) \
        .order_by(Cliente.nombre).all()
    return render_template("ruta_detalle.html", r=r, clientes=clientes, ventas30=ventas30, disponibles=disponibles,
                           tramos=maps_tramos(clientes), lugar=maps_lugar, puntos=ruta_json(clientes),
                           sin_ubicacion=sum(1 for c in clientes if not c.destino_maps))


@app.route("/rutas/<int:rid>/clientes", methods=["POST"])
@requiere("admin")
def ruta_clientes(rid):
    r = get_or_404(Ruta, rid)
    accion = request.form.get("accion")
    clientes = r.clientes_orden()
    if accion == "agregar":
        ids = [int(x) for x in request.form.getlist("cliente_id") if x.isdigit()]
        n_ = len(clientes)
        for c in Cliente.query.filter(Cliente.id.in_(ids or [0])).all():
            n_ += 1
            c.ruta_id, c.orden_ruta = r.id, n_
        flash(f"{len(ids)} cliente(s) agregados a la ruta.", "ok")
    elif accion in ("subir", "bajar", "quitar"):
        cid = int(request.form.get("cid") or 0)
        idx = next((i for i, c in enumerate(clientes) if c.id == cid), None)
        if idx is not None:
            if accion == "quitar":
                clientes[idx].ruta_id = None
                clientes.pop(idx)
            else:
                j = idx - 1 if accion == "subir" else idx + 1
                if 0 <= j < len(clientes):
                    clientes[idx], clientes[j] = clientes[j], clientes[idx]
        for i, c in enumerate(clientes, 1):
            c.orden_ruta = i
    elif accion == "cercania":
        for i, c in enumerate(ordenar_por_cercania(clientes), 1):
            c.orden_ruta = i
        flash("Ruta ordenada por cercanía desde el local. Los clientes sin ubicación quedaron al final.", "ok")
    db.session.commit()
    return redirect(url_for("ruta_detalle", rid=rid) + "#paradas")


@app.route("/preventa/reporte")
@requiere("admin")
def preventa_reporte():
    desde, hasta = periodo()
    ini, fin = rango_dt(desde, hasta)
    visitas = Visita.query.filter(Visita.fecha >= ini, Visita.fecha < fin).all()
    pedidos = Pedido.query.filter(Pedido.origen == "preventa", Pedido.fecha >= ini, Pedido.fecha < fin).all()
    ventas = Venta.query.filter(Venta.origen == "preventa", Venta.estado != "anulada", Venta.fecha >= ini,
                                Venta.fecha < fin).all()
    por = defaultdict(lambda: {"visitas": 0, "con_pedido": 0, "pedidos": 0, "valor_pedidos": 0.0, "ventas": 0.0,
                               "utilidad": 0.0, "motivos": defaultdict(int)})
    for v in visitas:
        d = por[v.usuario.nombre if v.usuario else "—"]
        d["visitas"] += 1
        d["con_pedido"] += v.resultado == "pedido"
        d["motivos"][v.resultado] += 1
    for p in pedidos:
        if p.estado != "cancelado":
            d = por[p.vendedor.nombre if p.vendedor else "—"]
            d["pedidos"] += 1
            d["valor_pedidos"] += p.total
    for v in ventas:
        d = por[v.vendedor.nombre if v.vendedor else "—"]
        d["ventas"] += v.neto
        d["utilidad"] += v.ganancia
    por_ruta = defaultdict(lambda: {"visitas": 0, "pedidos": 0, "valor": 0.0})
    for v in visitas:
        k = v.ruta.nombre if v.ruta else "Sin ruta"
        por_ruta[k]["visitas"] += 1
        por_ruta[k]["pedidos"] += v.resultado == "pedido"
    for p in pedidos:
        if p.estado != "cancelado":
            k = p.cliente.ruta.nombre if p.cliente and p.cliente.ruta else "Sin ruta"
            por_ruta[k]["valor"] += p.total
    # clientes de ruta que no compran hace más de 30 días
    hoy = ahora()
    en_ruta = Cliente.query.filter(Cliente.activo.is_(True), Cliente.ruta_id.isnot(None)).all()
    ultima = dict(db.session.query(Venta.cliente_id, db.func.max(Venta.fecha)).filter(Venta.estado != "anulada")
                  .group_by(Venta.cliente_id).all())
    dormidos = sorted([(c, (hoy - ultima[c.id]).days if c.id in ultima else None) for c in en_ruta
                       if c.id not in ultima or (hoy - ultima[c.id]).days > 30],
                      key=lambda x: -(x[1] if x[1] is not None else 9999))[:40]
    return render_template("preventa_reporte.html", desde=desde, hasta=hasta, por=sorted(por.items()),
                           por_ruta=sorted(por_ruta.items()), dormidos=dormidos, resultados=RESULTADOS_VISITA,
                           total_visitas=len(visitas), total_pedidos=sum(1 for p in pedidos if p.estado != "cancelado"),
                           total_ventas=sum(v.neto for v in ventas))


# ========================================================= tienda pública
def limpiar_horario(txt):
    """«8-18», «8:00 - 18:00» o «08:00-18:00» → «08:00-18:00». Vacío o ilegible = cerrado (None)."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*", txt or "")
    if not m:
        return None
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
    if not (0 <= h1 <= 23 and 0 <= h2 <= 24 and m1 < 60 and m2 < 60) or (h1, m1) >= (h2, m2):
        return None
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def _hora_ampm(hhmm):
    h, m = map(int, hhmm.split(":"))
    suf = "a.m." if h < 12 else "p.m."
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suf}" if m else f"{h12} {suf}"


def horario_tienda():
    """Horario para la portada: filas legibles y si el local está abierto en este momento (hora de Colombia)."""
    cfg = config()
    tramos = [("Lunes a viernes", cfg.horario_lv, range(0, 5)), ("Sábados", cfg.horario_sab, (5,)),
              ("Domingos", cfg.horario_dom, (6,))]
    filas, abierto, cierra = [], False, None
    t = ahora()
    hm = t.strftime("%H:%M")
    for etiqueta, h, dias in tramos:
        if h and "-" in h:
            ini, fin = h.split("-")
            filas.append((etiqueta, f"{_hora_ampm(ini)} – {_hora_ampm(fin)}"))
            if t.weekday() in dias and ini <= hm < fin:
                abierto, cierra = True, _hora_ampm(fin)
        else:
            filas.append((etiqueta, "Cerrado"))
    return {"filas": filas, "abierto": abierto, "cierra": cierra}


app.jinja_env.globals["horario_tienda"] = horario_tienda


def lugar_maps():
    """Texto para Google Maps: coordenadas si están; si no, la dirección limpia («No.» → «#», sin «Local 2»)."""
    cfg = config()
    if cfg.lat and cfg.lng:
        return f"{cfg.lat},{cfg.lng}"
    d = re.sub(r"\s+", " ", cfg.direccion or "").strip()
    if not d:
        return ""
    d = re.sub(r"\s+(?:No\.?|N°|Nº|#)\s*", " # ", d, flags=re.I)
    d = re.sub(r"\s*(?:local|loc\.?|lc)\s*\w+", "", d, flags=re.I)
    ciudad = (cfg.ciudad or "").strip()
    if ciudad and normalizar(ciudad) not in normalizar(d):
        d += ", " + ciudad
    return d + ", Norte de Santander, Colombia"


app.jinja_env.globals["lugar_maps"] = lugar_maps


def precio_tienda(p):
    return p.precio_detal


# ======================================================================= caja fácil (cajero / vendedor)
MOTIVO_A_CATEGORIA = {"servicio": "Servicios externos", "enderezada": "Servicios externos", "torno": "Servicios externos",
                      "soldadura": "Servicios externos", "almuerzo": "Alimentación", "comida": "Alimentación", "tinto": "Aseo y cafetería", "café": "Aseo y cafetería",
                      "domicilio": "Transporte y domicilios", "transporte": "Transporte y domicilios", "pasaje": "Transporte y domicilios",
                      "aseo": "Aseo y cafetería", "papelería": "Papelería", "papeleria": "Papelería", "mensajería": "Mensajería",
                      "herramienta": "Herramienta menor", "arreglo": "Mantenimiento menor", "mantenimiento": "Mantenimiento menor"}
PROVEEDOR_CALLE = "Compra en la calle"


def partes_mov(m):
    """Separa motivo, nota y quién de un ingreso extra o una salida de caja menor (para el formulario de edición)."""
    quien = m.beneficiario or ""
    if (m.categoria or "").startswith("Ingreso extra"):
        motivo = m.categoria.replace("Ingreso extra · ", "", 1)
        resto = (m.concepto or "").replace(f"Ingreso extra · {motivo}", "", 1)
        if quien and resto.endswith(f" · {quien}"):
            resto = resto[: -len(f" · {quien}")]
        nota = resto[2:] if resto.startswith(": ") else resto.strip()
    else:
        txt = m.concepto or ""
        for pref in ("Caja menor · ",):
            if txt.startswith(pref):
                txt = txt[len(pref):]
        if (m.categoria or "") and txt.startswith(m.categoria.replace("Caja menor · ", "") + ": "):
            txt = txt.split(": ", 1)[1]
        motivo, _, nota = txt.partition(": ")
    return {"motivo": motivo.strip(), "nota": nota.strip(), "quien": quien}


def sin_control_turno(t):
    """Plata de las ventas «sin control» de una caja (su propio cuadre): efectivo, BOLD y lo demás."""
    from models import PagoVenta, VentaItem
    ef, bold = services.efectivo(), medio_bold()
    ids = [x[0] for x in db.session.query(VentaItem.venta_id).join(Producto, Producto.id == VentaItem.producto_id)
           .join(Venta, Venta.id == VentaItem.venta_id)
           .filter(Producto.origen == "sin_control", Venta.turno_id == t.id).distinct().all()]
    res = {"ventas": 0, "total": 0, "efectivo": 0, "bold": 0, "otros": 0, "credito": 0, "ids": ids}
    if not ids:
        return res
    for v in Venta.query.filter(Venta.id.in_(ids)).all():
        if v.anulada:
            continue
        res["ventas"] += 1
        res["total"] += round(v.total or 0)
        res["credito"] += round(max((v.total or 0) - (v.pagado or 0), 0))
    for pg in PagoVenta.query.filter(PagoVenta.venta_id.in_(ids), PagoVenta.turno_id == t.id, PagoVenta.anulado.is_(False)).all():
        clave = "efectivo" if pg.medio_id == ef.id else "bold" if bold and pg.medio_id == bold.id else "otros"
        res[clave] += round(pg.valor or 0)
    return res


def es_sin_control(v):
    return any(it.producto and it.producto.origen == "sin_control" for it in v.items)


def producto_sin_control(nombre, precio):
    """Repuesto oculto de «vender sin control» con ese nombre (se crea si no existe y queda activo mientras se registra)."""
    nombre = " ".join(str(nombre or "").upper().split())[:160]
    p = Producto.query.filter(Producto.origen == "sin_control", Producto.nombre == nombre).first()
    if p is None:
        p = Producto(nombre=nombre, codigo="SC-TMP-" + secrets.token_hex(4), precio_detal=precio, stock=0, costo_promedio=0,
                     ultimo_costo=0, activo=True, servicio=True, origen="sin_control")
        db.session.add(p)
        db.session.flush()
        p.codigo = f"SC-{p.id}"
        p.actualizar_busqueda()
    p.activo = True
    return p


def usa_caja_facil(usuario=None):
    """El cajero / vendedor trabaja con la caja sencilla; el administrador siempre ve la caja completa.
    El desarrollador la ve cuando activa «Ver como cajero» (y vuelve a su vista completa cuando quiera)."""
    u = usuario or current_user
    if not (u and u.is_authenticated):
        return False
    if u.rol == "desarrollador":
        return bool(session.get("vista_cajero"))
    return u.rol == "cajero" and u.caja_facil is not False and config().caja_facil is not False


@app.route("/dev/vista/<modo>")
@login_required
def dev_vista(modo):
    """Solo el desarrollador: cambia entre la vista del cajero (caja fácil) y la vista completa."""
    if not current_user.es_dev:
        abort(403)
    session["vista_cajero"] = modo == "cajero"
    flash("Estás viendo la app como el cajero (Mi caja). Para volver: ☰ Más → 🛠️ Vista completa." if modo == "cajero"
          else "Volviste a la vista completa de desarrollador.", "ok")
    return redirect(url_for("caja_facil") if modo == "cajero" else url_for("panel"))


def motivos_caja_facil():
    txt = config().caja_facil_motivos or "Almuerzo, Domicilio, Aseo, Papelería, Servicio externo, Otro"
    if txt.strip() == "Almuerzo, Domicilio, Aseo, Papelería, Otro":
        txt = "Almuerzo, Domicilio, Aseo, Papelería, Servicio externo, Otro"
    return [m.strip()[:30] for m in txt.split(",") if m.strip()][:10]


def medio_bold():
    """El medio que en la caja fácil se llama BOLD / transferencia bancaria (todas las transferencias y QR)."""
    ef = services.efectivo()
    if "ref_medios" not in g:
        g.ref_medios = MedioPago.query.order_by(MedioPago.orden, MedioPago.id).all()
    activos = [m for m in g.ref_medios
               if m.activo and not m.wompi and m.id != ef.id]
    return next((m for m in activos if "bold" in (m.nombre or "").lower()), None) \
        or next((m for m in activos if m.tipo in ("tarjeta", "transferencia")), None) or (activos[0] if activos else None)


def ingresos_caja_facil():
    txt = config().caja_facil_ingresos or "Arriendo mecánico, Recepción de paquetes, Servicio externo, Otro"
    if txt.strip() == "Arriendo mecánico, Recepción de paquetes, Otro":
        txt = "Arriendo mecánico, Recepción de paquetes, Servicio externo, Otro"
    return [m.strip()[:30] for m in txt.split(",") if m.strip()][:10]


def categoria_de_motivo(motivo):
    m = (motivo or "").strip().lower()
    for clave, cat in MOTIVO_A_CATEGORIA.items():
        if clave in m:
            return cat
    return "Otros"


def precio_sugerido(costo):
    """Costo + 30 % redondeado hacia arriba a 100."""
    import math
    return int(math.ceil((costo or 0) * 1.3 / 100.0) * 100) if costo and costo > 0 else 0


@app.route("/mi-caja/caja-mayor")
@requiere("cajero")
def caja_facil_mayor():
    """Caja mayor en modo sencillo (☰ Más): saldos y pagos a proveedores o gastos, igual de simple que Mi caja."""
    from models import MovCajaMayor, CATEGORIAS_GASTO
    saldos = services.saldos_caja_mayor()
    ef, bold = services.efectivo(), medio_bold()
    medios = [m for m in (ef, bold) if m is not None]
    caja = [{"medio": m, "saldo": saldos.get(m.id, {}).get("saldo", 0.0)} for m in medios]
    compras_pend = [c for c in Compra.query.options(db.selectinload(Compra.proveedor)).filter(Compra.anulada.is_(False), Compra.pagado < Compra.total)
                    .order_by(Compra.vence.is_(None), Compra.vence, Compra.fecha).all() if (c.saldo or 0) > 0.5]
    hoy0 = datetime.combine(ahora().date(), datetime.min.time())
    pagos = (MovCajaMayor.query.filter(MovCajaMayor.tipo == "salida", MovCajaMayor.origen.in_(("pago_compra", "gasto")),
                                       MovCajaMayor.fecha >= hoy0 - timedelta(days=6))
             .order_by(MovCajaMayor.fecha.desc(), MovCajaMayor.id.desc()).limit(40).all())
    return render_template("caja_facil_mayor.html", caja=caja, compras_pend=compras_pend, cats_gasto=CATEGORIAS_GASTO,
                           pagos=pagos, hoy=ahora().date(), hoy0=hoy0)


@app.route("/mi-caja/caja-mayor/pago", methods=["POST"])
@requiere("cajero")
def caja_facil_mayor_pago():
    f = request.form
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if (f.get("medio_id") or "").isdigit() else None
    compra = db.session.get(Compra, int(f.get("compra_id") or 0)) if (f.get("compra_id") or "").isdigit() else None
    try:
        mm = services.pagar_desde_caja_mayor(current_user, f.get("clase"), n(f.get("valor")), medio, compra=compra,
                                             categoria=f.get("categoria"), descripcion=f.get("descripcion"),
                                             beneficiario=f.get("beneficiario"))
        if not current_user.es_admin:
            avisar_cambio("Caja mayor", f"{current_user.nombre} pagó {pesos(mm.valor)} desde la caja mayor",
                          f"{mm.concepto} · {mm.medio.nombre}", url_for("caja_mayor"), current_user)
        db.session.commit()
        flash(f"✅ Pago registrado: {mm.medio.nombre} {pesos(mm.valor)} · {mm.concepto}"
              + (f". La compra queda debiendo {pesos(compra.saldo)}." if compra and compra.saldo > 0.5 else (". La compra quedó pagada." if compra else "")), "ok")
        return redirect(url_for("caja_facil_mayor", recibo=mm.id))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil_mayor") + ("#gasto" if f.get("clase") == "gasto" else "#proveedor"))


@app.route("/mi-caja/caja-mayor/<int:mid>/quitar", methods=["POST"])
@requiere("cajero")
def caja_facil_mayor_quitar(mid):
    """Quita (anula) un pago de la caja mayor hecho hoy; si es de otro día solo lo hace el administrador."""
    from models import MovCajaMayor
    mm = get_or_404(MovCajaMayor, mid)
    try:
        if mm.origen not in ("pago_compra", "gasto") or mm.tipo != "salida":
            raise ErrorNegocio("Aquí solo se quitan pagos a proveedores o gastos.")
        services.anular_caja_mayor(current_user, mm)
        if not current_user.es_admin:
            avisar_cambio("Caja mayor", f"{current_user.nombre} quitó un pago de {pesos(mm.valor)} de la caja mayor",
                          f"{mm.concepto} · {mm.medio.nombre}", url_for("caja_mayor"), current_user)
        db.session.commit()
        flash(f"Pago quitado: {mm.medio.nombre} {pesos(mm.valor)} · {mm.concepto}. La plata vuelve a la caja mayor.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    sig = request.form.get("next") or ""
    return redirect(sig if sig.startswith("/") and not sig.startswith("//") else url_for("caja_facil_mayor"))


@app.route("/mi-caja")
@requiere("cajero")
def caja_facil():
    from models import ManoObra, Turno
    cfg = config()
    t = turno_abierto()
    datos = {"turno": t, "motivos": motivos_caja_facil(), "motivos_ing": ingresos_caja_facil(), "base_meta": round(cfg.caja_base_meta or 0),
             "medios": MedioPago.query.order_by(MedioPago.orden, MedioPago.id).all(),
             "proveedor_calle": PROVEEDOR_CALLE,
             "proveedores": [x.nombre for x in Proveedor.query.filter(Proveedor.activo.isnot(False)).order_by(Proveedor.nombre).all()]}
    if t is None:
        ultima = Turno.query.filter_by(estado="cerrado").order_by(Turno.id.desc()).first()
        quedo = None
        if ultima is not None and ultima.efectivo_contado is not None:
            quedo = round(min(ultima.efectivo_contado, cfg.caja_base_meta or 0)) if cfg.caja_mayor_auto is not False \
                else round(ultima.efectivo_contado)
        datos.update(ultima=ultima, quedo=quedo)
        return render_template("caja_facil.html", **datos)
    r = services.resumen_turno(t)
    from sqlalchemy.orm import selectinload as _sel
    from models import VentaItem
    ventas = (Venta.query.options(_sel(Venta.items).selectinload(VentaItem.producto), _sel(Venta.pagos))
              .filter(Venta.turno_id == t.id).order_by(Venta.id.desc()).all())
    ef_id = services.efectivo().id
    b_ = medio_bold()
    info_v = {}
    # mano de obra del mecánico: entra a la caja junto con la venta (con sus propios movimientos), así que en la
    # lista se muestra lo cobrado al cliente = repuestos + mano de obra, y en qué medio entró cada parte
    mo_pagos = {}
    mo_ids = [m for m in ventas if (m.mano_obra or 0) > 0 and not m.anulada]
    if mo_ids:
        for mo_ in ManoObra.query.filter(ManoObra.venta_id.in_([x.id for x in mo_ids]), ManoObra.anulado.is_(False)).all():
            ids_ = [int(x) for x in (mo_.movs or "").split(",") if x.strip().isdigit()]
            for mc in (MovCaja.query.filter(MovCaja.id.in_(ids_), MovCaja.anulado.is_(False)).all() if ids_ else []):
                mo_pagos.setdefault(mo_.venta_id, []).append({"valor": mc.valor, "medio_id": mc.medio_id,
                                                              "medio": mc.medio.nombre if mc.medio else "", "pagado": mo_.pagado})
    for v in ventas:
        mop = mo_pagos.get(v.id, [])
        ms = {pg.medio_id for pg in v.pagos if not pg.anulado} | {x["medio_id"] for x in mop}
        saldo = (v.total or 0) - (v.pagado or 0)
        if v.anulada:
            tipo = "anulada"
        elif saldo > 0.5:
            tipo = "credito"
        elif len(ms) > 1:
            tipo = "mixto"
        elif ms == {ef_id}:
            tipo = "efectivo"
        elif b_ is not None and ms == {b_.id}:
            tipo = "bold"
        else:
            tipo = "otro"
        texto = " ".join([v.folio, v.cliente_nombre or "VARIOS", v.nota or ""]
                         + [f"{it.nombre} {it.codigo or ''}" for it in v.items]
                         + [pg.medio.nombre for pg in v.pagos if not pg.anulado and pg.medio])
        info_v[v.id] = {"tipo": tipo, "texto": texto, "sc": any(it.producto and it.producto.origen == "sin_control" for it in v.items),
                        "mo": mop, "cobrado": (v.total or 0) + ((v.mano_obra or 0) if not v.anulada else 0)}
    ef = services.efectivo()
    salidas = [m for m in r["movs"] if m.tipo == "egreso" and m.medio_id == ef.id and m.origen != "caja_mayor"]
    from models import MovCajaMayor
    _b = medio_bold()
    salidas_bold = (MovCajaMayor.query.filter(MovCajaMayor.tipo == "salida", MovCajaMayor.origen == "gasto", MovCajaMayor.medio_id == _b.id,
                                              MovCajaMayor.fecha >= datetime.combine(ahora().date(), datetime.min.time()))
                    .order_by(MovCajaMayor.fecha.desc()).all()) if _b else []
    salidas.sort(key=lambda m: m.id, reverse=True)
    ingresos = sorted([m for m in r["movs"] if m.tipo == "ingreso" and m.origen == "manual" and (m.categoria or "").startswith("Ingreso extra")],
                      key=lambda m: m.id, reverse=True)
    datos["info_mov"] = {m.id: partes_mov(m) for m in ingresos + salidas}
    datos["info_bold"] = {m.id: partes_saque_bold(m) for m in salidas_bold}
    mo = ManoObra.query.filter(ManoObra.pagado.is_(False), ManoObra.anulado.is_(False)).order_by(ManoObra.id).all()
    ef = services.efectivo()
    por_medio = []
    for d in r["medios"]:
        if d["medio"].id != ef.id and round(d["ingresos"]) > 0:
            por_medio.append((d["medio"].nombre, round(d["ingresos"])))
    bold = medio_bold()
    if bold is not None:
        sm = services.saldos_caja_mayor().get(bold.id, {}).get("saldo", 0) or 0
        hoy = next((d.get("neto", d["ingresos"] - d.get("egresos", 0)) for d in r["medios"] if d["medio"].id == bold.id), 0) or 0
        ing = next((d["ingresos"] for d in r["medios"] if d["medio"].id == bold.id), 0) or 0
        datos["bold_saldo"] = {"nombre": bold.nombre, "mayor": round(sm), "hoy": round(hoy), "total": round(sm + hoy),
                               "recibido_hoy": round(ing)}
    datos["sc_t"] = sin_control_turno(t)
    datos["esperado_principal"] = round((r["efectivo_esperado"] or 0) - datos["sc_t"]["efectivo"])
    compras_hoy = Compra.query.filter(Compra.fecha >= t.apertura, Compra.anulada.is_(False)).order_by(Compra.id.desc()).limit(40).all()
    datos.update(compras_hoy=compras_hoy)
    info_c = {}
    for c in compras_hoy:
        ms = {pg.medio_id for pg in c.pagos if pg.medio_id}
        if (c.saldo or 0) > 0.5:
            tipo = "credito" if not ms else "parcial"
        elif len(ms) > 1:
            tipo = "mixto"
        elif ms == {ef_id}:
            tipo = "efectivo"
        elif b_ is not None and ms == {b_.id}:
            tipo = "bold"
        else:
            tipo = "otro"
        info_c[c.id] = {"tipo": tipo, "texto": " ".join([f"C-{c.numero:05d}", c.proveedor.nombre if c.proveedor else "", c.factura or "", c.nota or ""]
                                                         + [f"{it.producto.nombre} {it.producto.codigo}" for it in c.items if it.producto])}
    datos.update(info_c=info_c)
    from models import adjuntos_de
    gasto_ids = [m.ref_id for m in salidas if m.origen == "caja_menor" and m.ref_id]
    compra_ids = [m.ref_id for m in salidas if m.origen in ("compra", "proveedor") and m.ref_id]
    datos.update(fotos_gasto=adjuntos_de("gasto", gasto_ids),
                 compras_salida={c.id: c for c in Compra.query.filter(Compra.id.in_(compra_ids)).all()} if compra_ids else {})
    try:
        import json as _json
        datos["conteo"] = _json.loads(t.conteo_guardado) if t.conteo_guardado else None
    except ValueError:
        datos["conteo"] = None
    datos.update(ingresos=ingresos, ingresos_total=round(sum(m.valor for m in ingresos)))
    datos.update(info_v=info_v)
    from models import PagoVenta
    datos["abonos_hoy"] = (PagoVenta.query.filter(PagoVenta.tipo == "abono", PagoVenta.anulado.is_(False),
                                                  db.or_(PagoVenta.turno_id == t.id,
                                                         db.and_(PagoVenta.turno_id.is_(None), PagoVenta.fecha >= t.apertura)))
                           .order_by(PagoVenta.id.desc()).all())
    datos.update(r=r, ventas=ventas, salidas=salidas, salidas_bold=salidas_bold, mo=mo, mo_total=round(sum(m.valor for m in mo)),
                 por_medio=por_medio, denominaciones=DENOMINACIONES, efectivo_id=ef.id, bold_id=bold.id if bold else 0)
    return render_template("caja_facil.html", **datos)


@app.route("/mi-caja/sin-control", methods=["POST"])
@requiere("cajero")
def caja_facil_sin_control():
    """«Vender sin control»: el cajero escribe el repuesto, la cantidad y el precio, sin mirar el inventario.
    Cada nombre queda como un repuesto «de servicio» oculto (no maneja stock ni costo) solo para el recibo y los informes."""
    d = request.get_json(silent=True) or {}
    uid = str(d.get("uid") or "").strip()[:40] or None
    if uid:
        ya = Venta.query.filter_by(uid=uid).first()
        if ya is not None:
            return _respuesta_venta(ya, repetida=True)
    try:
        lineas, errores = [], []
        for x in d.get("lineas") or []:
            nombre = " ".join(str(x.get("nombre") or "").upper().split())[:160]
            q, pr = n(x.get("cantidad")), round(n(x.get("precio")))
            if not nombre and not q and not pr:
                continue
            if len(nombre) < 2:
                errores.append("Escribe el nombre de cada repuesto.")
            if q <= 0:
                errores.append("Las cantidades deben ser mayores a 0.")
            if pr <= 0:
                errores.append("Todos los repuestos deben tener precio.")
            lineas.append((nombre, q, pr))
        if not lineas:
            errores.append("Agrega al menos un repuesto.")
        medio = d.get("medio")
        if medio not in ("efectivo", "bold", "contra"):
            errores.append("Elige cómo paga: efectivo, BOLD o contraentrega.")
        if errores:
            raise ErrorNegocio(sorted(set(errores)))
        cliente = db.session.get(Cliente, int(d["cliente_id"])) if str(d.get("cliente_id") or "").isdigit() else None
        items, temporales = [], []
        for nombre, q, pr in lineas:
            p = producto_sin_control(nombre, pr)
            temporales.append(p)
            items.append({"producto_id": p.id, "cantidad": q, "precio": pr})
        db.session.flush()
        total = sum(q * pr for _, q, pr in lineas)
        if medio == "efectivo":
            parte = round(n(d.get("bold_parte")))       # pago mixto: una parte por BOLD y el resto en efectivo
            pagos = []
            if parte > 0:
                bold = medio_bold()
                if bold is None:
                    raise ErrorNegocio("No hay un medio BOLD activo.")
                if parte >= total:
                    raise ErrorNegocio("Si todo fue por BOLD, elige BOLD.")
                pagos.append({"medio_id": bold.id, "valor": parte})
            pagos.append({"medio_id": services.efectivo().id, "valor": max(round(n(d.get("recibe"))), total - parte)})
        elif medio == "bold":
            bold = medio_bold()
            if bold is None:
                raise ErrorNegocio("No hay un medio BOLD activo.")
            pagos = [{"medio_id": bold.id, "valor": total}]
        else:
            pagos = []
        v = registrar_venta(current_user, items, pagos, cliente=cliente, cliente_nombre=d.get("cliente_nombre", ""),
                            cliente_tel=d.get("cliente_tel", ""), credito=medio == "contra",
                            nota=("Venta sin control · " + (d.get("nota") or "")).strip(" ·"))
        if medio == "contra":
            services.marcar_contraentrega(v, d.get("envio") or {}, current_user)
        for p in temporales:          # quedan ocultos: no aparecen en búsquedas, catálogo ni inventario
            p.activo = False
        if uid:
            v.uid = uid
        avisar_cambio("Ventas", f"Venta sin control {v.folio} por {pesos(v.total)}",
                      "\n".join(f"{cant(q)} × {nm} a {pesos(pr)}" for nm, q, pr in lineas[:15])
                      + f"\nPago: {dict(efectivo='Efectivo', bold='BOLD', contra='Contraentrega').get(medio)} · {v.cliente_nombre}",
                      url_for("venta_detalle", vid=v.id))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return _respuesta_venta(v)


@app.route("/mi-caja/abrir", methods=["POST"])
@requiere("cajero")
def caja_facil_abrir():
    try:
        t = abrir_turno(current_user, n(request.form.get("base")), "Abierta en Mi caja")
        db.session.commit()
        meta = config().caja_base_meta or 0
        msg = f"Caja #{t.numero} abierta con {pesos(t.base)}. ¡Buenas ventas!"
        if meta and t.base + 0.5 < meta:
            msg += f" Ojo: faltan {pesos(meta - t.base)} para la base de {pesos(meta)}; pídeselos al administrador."
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil"))


@app.route("/mi-caja/saque", methods=["POST"])
@requiere("cajero")
def caja_facil_saque():
    """«Saqué plata del cajón»: queda como salida de caja menor (se descuenta del cuadre) y el admin la ve en Egresos."""
    f = request.form
    motivo = (f.get("motivo") or "").strip()[:30]
    nota = (f.get("nota") or "").strip()[:150]
    valor = round(n(f.get("valor")))
    try:
        if turno_abierto() is None:
            raise ErrorNegocio("Primero abre la caja.")
        if not motivo:
            raise ErrorNegocio("Toca en qué se gastó la plata.")
        if valor <= 0:
            raise ErrorNegocio("Escribe cuánta plata sacaste.")
        if motivo.lower() == "otro" and len(nota) < 3:
            raise ErrorNegocio("Cuando es «Otro», escribe en qué se gastó.")
        concepto = motivo + (f": {nota}" if nota else "")
        quien = (f.get("quien") or "").strip()[:120]
        por_bold = f.get("medio") == "bold"
        if por_bold:   # lo pagado por BOLD no sale del cajón: sale de la caja mayor (donde está el saldo BOLD)
            from models import CATEGORIAS_GASTO
            bold = medio_bold()
            if bold is None:
                raise ErrorNegocio("No hay medio BOLD configurado.")
            cat = categoria_de_motivo(motivo)
            mm = services.pagar_desde_caja_mayor(current_user, "gasto", valor, bold, categoria=cat if cat in CATEGORIAS_GASTO else "Otros",
                                                 descripcion=f"{concepto} (pagado por BOLD desde Mi caja)", beneficiario=quien)
            gasto_id = mm.ref_id
        else:
            m = services.egreso_caja(current_user, "caja_menor", valor, services.efectivo(), concepto,
                                     categoria=categoria_de_motivo(motivo), beneficiario=quien)
            gasto_id = m.ref_id
        foto = request.files.get("foto")
        if foto and foto.filename and gasto_id:
            datos = foto.read()
            if datos and len(datos) <= 6 * 1024 * 1024:
                services.adjuntar("gasto", gasto_id, datos, foto.mimetype or "image/jpeg", foto.filename)
        db.session.commit()
        flash(f"Listo: se pagaron {pesos(valor)} por BOLD (sale del saldo BOLD de la caja mayor, no del cajón) por «{concepto}»." if por_bold
              else f"Listo: salieron {pesos(valor)} del cajón por «{concepto}».", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/ingreso", methods=["POST"])
@requiere("cajero")
def caja_facil_ingreso():
    """Ingresos extra (no son ventas): arriendo del mecánico, recepción de paquetes, etc."""
    f = request.form
    motivo = (f.get("motivo") or "").strip()[:30]
    nota = (f.get("nota") or "").strip()[:150]
    quien = (f.get("quien") or "").strip()[:120]
    valor = round(n(f.get("valor")))
    medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if str(f.get("medio_id") or "").isdigit() else None
    try:
        if turno_abierto() is None:
            raise ErrorNegocio("Primero abre la caja.")
        if not motivo:
            raise ErrorNegocio("Toca de qué es el ingreso.")
        if valor <= 0:
            raise ErrorNegocio("Escribe cuánta plata entró.")
        bold = medio_bold()
        if medio is None or medio.id not in (services.efectivo().id, bold.id if bold else -1):
            raise ErrorNegocio("Elige cómo entró la plata: efectivo o BOLD.")
        if motivo.lower() == "otro" and len(nota) < 3:
            raise ErrorNegocio("Cuando es «Otro», escribe de qué es el ingreso.")
        concepto = f"Ingreso extra · {motivo}" + (f": {nota}" if nota else "") + (f" · {quien}" if quien else "")
        m = mov_caja("ingreso", valor, medio, concepto[:200], "manual", None, current_user.id)
        m.categoria = f"Ingreso extra · {motivo}"[:60]
        m.beneficiario = quien or None
        db.session.commit()
        flash(f"Listo: entraron {pesos(valor)} por «{motivo}» ({medio.nombre}).", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#ingresos")


@app.route("/mi-caja/ingreso/<int:mid>/borrar", methods=["POST"])
@requiere("cajero")
def caja_facil_ingreso_borrar(mid):
    m = get_or_404(MovCaja, mid)
    t = turno_abierto()
    try:
        if t is None or m.turno_id != t.id or m.tipo != "ingreso" or not (m.categoria or "").startswith("Ingreso extra"):
            raise ErrorNegocio("Solo se pueden quitar los ingresos de la caja abierta.")
        services.reversar_mov_caja(m, current_user, "Ingreso extra corregido por el cajero en Mi caja")
        db.session.commit()
        flash(f"Se quitó el ingreso de {pesos(m.valor)}. Si era otro valor, regístralo de nuevo.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#ingresos")


@app.route("/mi-caja/ingreso/<int:mid>/editar", methods=["POST"])
@requiere("cajero")
def caja_facil_ingreso_editar(mid):
    """Corrige un ingreso extra: se reversa el anterior y se registra de nuevo con los datos corregidos."""
    m = get_or_404(MovCaja, mid)
    t = turno_abierto()
    f = request.form
    try:
        if t is None or m.turno_id != t.id or m.tipo != "ingreso" or not (m.categoria or "").startswith("Ingreso extra") or m.anulado:
            raise ErrorNegocio("Solo se pueden editar los ingresos de la caja abierta.")
        motivo = (f.get("motivo") or "").strip()[:30]
        nota = (f.get("nota") or "").strip()[:150]
        quien = (f.get("quien") or "").strip()[:120]
        valor = round(n(f.get("valor")))
        medio = db.session.get(MedioPago, int(f.get("medio_id") or 0)) if str(f.get("medio_id") or "").isdigit() else None
        bold = medio_bold()
        if not motivo or valor <= 0:
            raise ErrorNegocio("Escribe de qué es y cuánto entró.")
        if medio is None or medio.id not in (services.efectivo().id, bold.id if bold else -1):
            raise ErrorNegocio("Elige cómo entró la plata: efectivo o BOLD.")
        antes = f"{m.concepto} · {pesos(m.valor)} · {m.medio.nombre}"
        services.reversar_mov_caja(m, current_user, "Ingreso extra corregido en Mi caja")
        concepto = f"Ingreso extra · {motivo}" + (f": {nota}" if nota else "") + (f" · {quien}" if quien else "")
        m2 = mov_caja("ingreso", valor, medio, concepto[:200], "manual", None, current_user.id)
        m2.categoria = f"Ingreso extra · {motivo}"[:60]
        m2.beneficiario = quien or None
        avisar_cambio("Caja", "Ingreso extra corregido en Mi caja", f"Antes: {antes}\nAhora: {concepto} · {pesos(valor)} · {medio.nombre}",
                      url_for("caja"))
        db.session.commit()
        flash(f"Ingreso corregido: {pesos(valor)} por «{motivo}» ({medio.nombre}).", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#ingresos")


def _registrar_saque(motivo, nota, quien, valor, por_bold):
    """Registra una salida de «Saqué plata»: en efectivo sale del cajón; por BOLD sale del saldo BOLD de la caja mayor.
    Devuelve el id del gasto creado."""
    concepto = motivo + (f": {nota}" if nota else "")
    if por_bold:
        from models import CATEGORIAS_GASTO
        bold = medio_bold()
        if bold is None:
            raise ErrorNegocio("No hay medio BOLD configurado.")
        cat = categoria_de_motivo(motivo)
        mm = services.pagar_desde_caja_mayor(current_user, "gasto", valor, bold, categoria=cat if cat in CATEGORIAS_GASTO else "Otros",
                                             descripcion=f"{concepto} (pagado por BOLD desde Mi caja)", beneficiario=quien)
        return mm.ref_id
    m = services.egreso_caja(current_user, "caja_menor", valor, services.efectivo(), concepto,
                             categoria=categoria_de_motivo(motivo), beneficiario=quien)
    return m.ref_id if m is not None else None


def _datos_saque_form(f):
    motivo = (f.get("motivo") or "").strip()[:30]
    nota = (f.get("nota") or "").strip()[:150]
    quien = (f.get("quien") or "").strip()[:120]
    valor = round(n(f.get("valor")))
    if not motivo or valor <= 0:
        raise ErrorNegocio("Escribe en qué se gastó y cuánto.")
    if motivo.lower() == "otro" and len(nota) < 3:
        raise ErrorNegocio("Cuando es «Otro», escribe en qué se gastó.")
    return motivo, nota, quien, valor, f.get("medio") == "bold"


def _pasar_fotos_gasto(gasto_viejo, gasto_nuevo):
    from models import Adjunto
    if gasto_viejo and gasto_nuevo:
        Adjunto.query.filter_by(entidad="gasto", ref_id=gasto_viejo).update({"ref_id": gasto_nuevo})
    foto = request.files.get("foto")
    if foto and foto.filename and gasto_nuevo:
        datos_f = foto.read()
        if datos_f and len(datos_f) <= 6 * 1024 * 1024:
            services.adjuntar("gasto", gasto_nuevo, datos_f, foto.mimetype or "image/jpeg", foto.filename)


def partes_saque_bold(mm):
    """Motivo, nota y quién de un gasto pagado por BOLD desde Mi caja (para el formulario de edición)."""
    txt = mm.concepto or ""
    if txt.startswith("Gasto · ") and ": " in txt:
        txt = txt.split(": ", 1)[1]
    txt = txt.replace(" (pagado por BOLD desde Mi caja)", "")
    motivo, _, nota = txt.partition(": ")
    return {"motivo": motivo.strip(), "nota": nota.strip(), "quien": mm.beneficiario or ""}


@app.route("/mi-caja/saque/<int:mid>/editar", methods=["POST"])
@requiere("cajero")
def caja_facil_saque_editar(mid):
    """Corrige una salida en efectivo (caja menor): se reversa la anterior y se registra de nuevo, en efectivo o por BOLD;
    la foto se conserva."""
    m = get_or_404(MovCaja, mid)
    t = turno_abierto()
    try:
        if t is None or m.turno_id != t.id or m.origen != "caja_menor" or m.anulado:
            raise ErrorNegocio("Solo se pueden editar las salidas de la caja abierta.")
        motivo, nota, quien, valor, por_bold = _datos_saque_form(request.form)
        antes = f"{m.concepto} · {pesos(m.valor)} · Efectivo"
        gasto_viejo = m.ref_id
        services.reversar_mov_caja(m, current_user, "Salida corregida en Mi caja")
        gasto_nuevo = _registrar_saque(motivo, nota, quien, valor, por_bold)
        _pasar_fotos_gasto(gasto_viejo, gasto_nuevo)
        concepto = motivo + (f": {nota}" if nota else "")
        medio_txt = "BOLD" if por_bold else "Efectivo"
        avisar_cambio("Caja", "Gasto de caja corregido en Mi caja", f"Antes: {antes}\nAhora: {concepto} · {pesos(valor)} · {medio_txt}", url_for("caja"))
        db.session.commit()
        flash(f"Salida corregida: {pesos(valor)} por «{concepto}» ({medio_txt}"
              + (": sale del saldo BOLD de la caja mayor y el efectivo vuelve al cajón)." if por_bold else ")."), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/saque-bold/<int:mid>/editar", methods=["POST"])
@requiere("cajero")
def caja_facil_saque_bold_editar(mid):
    """Corrige un gasto de «Saqué plata» pagado por BOLD (de hoy): se anula y se registra de nuevo, por BOLD o en efectivo."""
    from models import MovCajaMayor
    mm = get_or_404(MovCajaMayor, mid)
    try:
        if mm.origen != "gasto" or mm.tipo != "salida" or mm.anulado:
            raise ErrorNegocio("Ese pago no se puede editar aquí.")
        motivo, nota, quien, valor, por_bold = _datos_saque_form(request.form)
        if not por_bold and turno_abierto() is None:
            raise ErrorNegocio("Para pasarlo a efectivo, primero abre la caja.")
        antes = f"{mm.concepto} · {pesos(mm.valor)} · {mm.medio.nombre}"
        gasto_viejo = mm.ref_id
        services.anular_caja_mayor(current_user, mm)
        gasto_nuevo = _registrar_saque(motivo, nota, quien, valor, por_bold)
        _pasar_fotos_gasto(gasto_viejo, gasto_nuevo)
        concepto = motivo + (f": {nota}" if nota else "")
        medio_txt = "BOLD" if por_bold else "Efectivo"
        avisar_cambio("Caja", "Gasto pagado por BOLD corregido en Mi caja", f"Antes: {antes}\nAhora: {concepto} · {pesos(valor)} · {medio_txt}",
                      url_for("caja_mayor"))
        db.session.commit()
        flash(f"Salida corregida: {pesos(valor)} por «{concepto}» ({medio_txt}"
              + (": el valor vuelve al saldo BOLD y sale del cajón)." if not por_bold else ")."), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/saque/<int:mid>/borrar", methods=["POST"])
@requiere("cajero")
def caja_facil_saque_borrar(mid):
    """Quita una salida mal registrada (mientras la caja siga abierta). Al administrador le llega un aviso."""
    m = get_or_404(MovCaja, mid)
    t = turno_abierto()
    try:
        if t is None or m.turno_id != t.id or m.origen != "caja_menor":
            raise ErrorNegocio("Solo se pueden corregir las salidas de la caja abierta.")
        services.reversar_mov_caja(m, current_user, (request.form.get("motivo") or "").strip() or "Corregida por el cajero en Mi caja")
        db.session.commit()
        flash(f"Se quitó la salida de {pesos(m.valor)} ({m.concepto}). Si era otro valor, regístrala de nuevo.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/mecanico", methods=["POST"])
@requiere("cajero")
def caja_facil_mecanico():
    from models import ManoObra
    ids = [m.id for m in ManoObra.query.filter(ManoObra.pagado.is_(False), ManoObra.anulado.is_(False)).all()]
    try:
        if turno_abierto() is None:
            raise ErrorNegocio("Primero abre la caja.")
        pg = services.pagar_mecanico(current_user, ids, "caja", "Pagado desde Mi caja", n(request.form.get("comision")))
        db.session.commit()
        flash(f"Le pagaste {pesos(pg.valor)} al mecánico desde el cajón."
              + (f" Comisión descontada: {pesos(pg.comision)}." if pg.comision else ""), "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/compra", methods=["POST"])
@requiere("cajero")
def caja_facil_compra():
    """«Compré un repuesto»: entra al inventario como compra normal (pagada con plata del cajón o a crédito)
    y luego se vende por el POS como cualquier repuesto."""
    from models import Proveedor
    f = request.form
    costo = round(n(f.get("costo")))
    cantidad = n(f.get("cantidad")) or 1
    precio = round(n(f.get("precio")))
    pago = f.get("pago") or "cajon"
    nombre_prov = (f.get("proveedor") or "").strip()[:140] or PROVEEDOR_CALLE
    try:
        errores = []
        if turno_abierto() is None and pago in ("cajon", "bold"):
            errores.append("Primero abre la caja.")
        if costo <= 0:
            errores.append("Escribe cuánto te costó cada uno.")
        if cantidad <= 0:
            errores.append("La cantidad debe ser mayor a 0.")
        if pago == "credito" and nombre_prov == PROVEEDOR_CALLE:
            errores.append("Si quedó debiendo, escribe a quién se le compró.")
        p = db.session.get(Producto, int(f["producto_id"])) if str(f.get("producto_id") or "").isdigit() else None
        nombre = (f.get("nombre") or "").strip()[:160]
        if p is None and len(nombre) < 3:
            errores.append("Busca el repuesto o escribe el nombre del repuesto nuevo.")
        if errores:
            raise ErrorNegocio(errores)
        nuevo = p is None
        if nuevo:
            # igual que las ventas de arrastre: código ARR-, origen «arrastre» y vuelve a la bodega virtual al agotarse
            cfg_ = config()
            p_det = precio or precio_sugerido(costo)
            p = Producto(nombre=nombre.upper(), codigo="ARR-TMP-" + secrets.token_hex(4), precio_detal=p_det, stock=0,
                         costo_promedio=0, ultimo_costo=0, activo=True, origen="arrastre", volver_virtual=True,
                         donde_comprar=nombre_prov if nombre_prov != PROVEEDOR_CALLE else None)
            for campo, pct_ in (("precio_mayor", cfg_.margen_mayor), ("precio_taller", cfg_.margen_taller)):
                base = costo * (1 + (pct_ or 0) / 100)
                paso = 100 if base < 20000 else 500
                setattr(p, campo, min(int(-(-round(base) // paso) * paso), p_det))
            db.session.add(p)
            db.session.flush()
            asignar_codigo_interno(p)
            p.codigo = f"ARR-{p.codigo_interno or p.id}"
            if Producto.query.filter(Producto.codigo == p.codigo, Producto.id != p.id).first():
                p.codigo = f"ARR-{p.id}"
            p.actualizar_busqueda()
            db.session.flush()
        prov = Proveedor.query.filter(Proveedor.nombre.ilike(nombre_prov)).first()
        if prov is None:
            prov = Proveedor(nombre=nombre_prov)
            db.session.add(prov)
            db.session.flush()
        if pago == "bold" and medio_bold() is None:
            raise ErrorNegocio("No hay un medio BOLD / transferencia activo.")
        forma = {"modo": "credito"} if pago == "credito" else \
            {"modo": "contado", "medio": medio_bold() if pago == "bold" else services.efectivo(), "desde_caja": True}
        c = services.registrar_compra(current_user, prov, [{"producto_id": p.id, "cantidad": cantidad, "costo": costo}],
                                      nota="Registrada en Mi caja", pago=forma, plazo_dias=30)
        cambio = ""
        if not nuevo and precio > 0 and abs(precio - (p.precio_detal or 0)) >= 1:
            cambio = f" · precio {pesos(p.precio_detal or 0)} → {pesos(precio)}"
            p.precio_detal = precio
        avisar_cambio("Compras", f"Compra C-{c.numero:05d} desde Mi caja",
                      f"{cant(cantidad)} × {p.nombre} a {pesos(costo)} · {prov.nombre} · "
                      + {"credito": "a crédito", "bold": "pagada por BOLD (transferencia)"}.get(pago, "pagada con plata del cajón")
                      + (" · repuesto nuevo" if nuevo else "") + cambio, url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(f"Listo: {cant(cantidad)} × {p.nombre} quedó en el inventario (código {p.codigo}), "
              f"se vende a {pesos(p.precio_detal or 0)}. Ahora véndelo en «Vender».", "ok")
        return redirect(url_for("caja_facil", vender=p.codigo, vid=p.id))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#compra")


@app.route("/mi-caja/compra/<int:cid>/editar", methods=["POST"])
@requiere("cajero")
def caja_facil_compra_editar(cid):
    """Corrige una compra hecha en el día (lo que antes eran ventas de arrastre): cantidad, costo, precio de venta,
    dónde se compró y cómo se pagó. El pago anterior se devuelve a su caja y se registra de nuevo."""
    from models import Proveedor
    c = get_or_404(Compra, cid)
    f = request.form
    try:
        if c.anulada:
            raise ErrorNegocio("La compra está anulada.")
        if turno_abierto() is None:
            raise ErrorNegocio("Primero abre la caja.")
        if len(c.items) != 1 or f.get("solo_pago"):
            pago = f.get("pago") or "cajon"
            if pago == "mayor":
                msg = _compra_a_caja_mayor(c)
                avisar_cambio("Caja mayor", f"Compra C-{c.numero:05d} pasada a la caja mayor en Mi caja", msg,
                              url_for("compra_detalle", cid=c.id))
                db.session.commit()
                flash(msg, "ok")
                return redirect(url_for("caja_facil") + "#compra")
            for pg in list(c.pagos):            # el pago anterior vuelve a su caja
                services.cambiar_pago_compra(pg, current_user, None)
            db.session.flush()
            if pago in ("cajon", "bold"):
                m_pago = medio_bold() if pago == "bold" else services.efectivo()
                if m_pago is None:
                    raise ErrorNegocio("No hay un medio BOLD / transferencia activo.")
                services.pagar_compra(c, current_user, c.saldo, m_pago, True)
            elif not c.vence:
                c.vence = c.fecha.date() + timedelta(days=30)
            avisar_cambio("Compras", f"Medio de pago de la compra C-{c.numero:05d} cambiado en Mi caja",
                          {"credito": "a crédito", "bold": "pagada por BOLD (transferencia)"}.get(pago, "pagada con plata del cajón"),
                          url_for("compra_detalle", cid=c.id))
            db.session.commit()
            flash(f"Compra C-{c.numero:05d}: medio de pago actualizado.", "ok")
            return redirect(url_for("caja_facil") + "#compra")
        it = c.items[0]
        p = it.producto
        costo, cantidad, precio = round(n(f.get("costo"))), n(f.get("cantidad")), round(n(f.get("precio")))
        pago = f.get("pago") or "cajon"
        nombre_prov = (f.get("proveedor") or "").strip()[:140] or PROVEEDOR_CALLE
        if costo <= 0 or cantidad <= 0:
            raise ErrorNegocio("Escribe la cantidad y el costo.")
        if pago == "credito" and nombre_prov == PROVEEDOR_CALLE:
            raise ErrorNegocio("Si quedó debiendo, escribe a quién se le compró.")
        prov = Proveedor.query.filter(Proveedor.nombre.ilike(nombre_prov)).first()
        if prov is None:
            prov = Proveedor(nombre=nombre_prov)
            db.session.add(prov)
            db.session.flush()
        antes = f"{cant(it.cantidad)} × {pesos(it.costo_unitario)} · {c.proveedor.nombre if c.proveedor else '—'} · " \
                + ("pagada" if c.saldo < 0.5 else "a crédito")
        for pg in list(c.pagos):            # el pago anterior vuelve a su caja
            services.cambiar_pago_compra(pg, current_user, None)
        db.session.flush()
        services.editar_compra(c, current_user, prov, [{"producto_id": p.id, "cantidad": cantidad, "costo": costo}],
                               c.factura, c.nota, None, None)
        if pago in ("cajon", "bold"):
            m_pago = medio_bold() if pago == "bold" else services.efectivo()
            if m_pago is None:
                raise ErrorNegocio("No hay un medio BOLD / transferencia activo.")
            services.pagar_compra(c, current_user, c.total, m_pago, True)
        elif pago == "mayor":
            db.session.flush()
            services.pagar_desde_caja_mayor(current_user, "proveedor", c.saldo, services.efectivo(), compra=c)
        elif not c.vence:
            c.vence = c.fecha.date() + timedelta(days=30)
        if precio > 0 and abs(precio - (p.precio_detal or 0)) >= 1:
            p.precio_detal = precio
        avisar_cambio("Compras", f"Compra C-{c.numero:05d} corregida en Mi caja",
                      f"{p.nombre}\nAntes: {antes}\nAhora: {cant(cantidad)} × {pesos(costo)} · {prov.nombre} · "
                      + {"credito": "a crédito", "bold": "pagada por BOLD (transferencia)", "mayor": "pagada desde la caja mayor"}.get(pago, "pagada con plata del cajón"),
                      url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(f"Compra C-{c.numero:05d} corregida: {cant(cantidad)} × {p.nombre} a {pesos(costo)}.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#compra")


def _compra_a_caja_mayor(c):
    """Pasa una compra a la caja mayor: los pagos que salieron de la caja del día (o de ninguna caja) se descuentan
    de la caja mayor y lo que se debía se paga desde la caja mayor en efectivo."""
    partes = []
    for pg in list(c.pagos):
        if services.fuente_pago_compra(pg) in ("ninguna", "caja"):
            partes.append(services.pago_compra_a_caja_mayor(pg, current_user))
    db.session.flush()
    if c.saldo > 0.5:
        mm = services.pagar_desde_caja_mayor(current_user, "proveedor", c.saldo, services.efectivo(), compra=c)
        partes.append(f"Pagado desde la caja mayor: {mm.medio.nombre} {pesos(mm.valor)}.")
    if not partes:
        raise ErrorNegocio(f"La compra C-{c.numero:05d} ya está pagada desde la caja mayor.")
    return " ".join(partes)


@app.route("/compras/<int:cid>/a-caja-mayor", methods=["POST"])
@requiere("cajero")
def compra_a_caja_mayor(cid):
    c = get_or_404(Compra, cid)
    try:
        if c.anulada:
            raise ErrorNegocio("La compra está anulada.")
        msg = _compra_a_caja_mayor(c)
        avisar_cambio("Caja mayor", f"Compra C-{c.numero:05d} pasada a la caja mayor", msg, url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(msg, "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(request.form.get("volver") or url_for("compra_detalle", cid=cid))


@app.route("/mi-caja/salida/<int:mid>/devolver", methods=["POST"])
@requiere("cajero")
def caja_facil_salida_devolver(mid):
    """Salida del cajón que pagó una compra que ya está anulada: la plata vuelve al cajón."""
    m = get_or_404(MovCaja, mid)
    c = db.session.get(Compra, m.ref_id) if m.origen in ("compra", "proveedor") and m.ref_id else None
    try:
        if m.tipo != "egreso" or m.anulado or c is None or not c.anulada:
            raise ErrorNegocio("Esa salida no es de una compra anulada.")
        services.anular_mov_caja(m.id, current_user.id, f"Reverso pago compra anulada C-{c.numero:05d}")
        avisar_cambio("Caja", f"Plata de la compra anulada C-{c.numero:05d} devuelta al cajón", f"{pesos(m.valor)} · {m.concepto}",
                      url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(f"Listo: {pesos(m.valor)} de la compra anulada C-{c.numero:05d} volvieron al cajón.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#salidas")


@app.route("/mi-caja/compra/<int:cid>/anular", methods=["POST"])
@requiere("cajero")
def caja_facil_compra_anular(cid):
    c = get_or_404(Compra, cid)
    try:
        anular_compra(c, current_user)
        avisar_cambio("Compras", f"Compra C-{c.numero:05d} anulada en Mi caja",
                      ", ".join(f"{cant(it.cantidad)} × {it.producto.nombre}" for it in c.items if it.producto),
                      url_for("compra_detalle", cid=c.id))
        db.session.commit()
        flash(f"Compra C-{c.numero:05d} anulada: el repuesto salió del inventario y la plata volvió al cajón.", "ok")
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
    return redirect(url_for("caja_facil") + "#compra")


@app.route("/mi-caja/cerrar", methods=["POST"])
@requiere("cajero")
def caja_facil_cerrar():
    t = turno_abierto()
    if t is None:
        flash("No hay caja abierta.", "err")
        return redirect(url_for("caja_facil"))
    denoms, total, sc_cont, sc_denoms = {}, 0, 0, {}
    for d in DENOMINACIONES:
        q = int(n(request.form.get(f"d_{d}")))
        if q > 0:
            denoms[str(d)] = q
            total += q * d
        q2 = int(n(request.form.get(f"s_{d}")))
        if q2 > 0:
            sc_denoms[str(d)] = q2
            sc_cont += q2 * d
    nota = (request.form.get("nota") or "").strip()
    sc = sin_control_turno(t)
    try:
        r0 = services.resumen_turno(t)
        esp_sc = sc["efectivo"]
        esp_pr = round((r0["efectivo_esperado"] or 0) - esp_sc)
        dif_pr, dif_sc = round(total - esp_pr), round(sc_cont - esp_sc)
        if (abs(dif_pr) >= 1 or abs(dif_sc) >= 1) and len(nota) < 3:
            raise ErrorNegocio("La caja principal o la de «sin control» no cuadra: escribe qué pasó.")
        if sc["ventas"] or sc_cont:
            nota = (nota + " · " if nota else "") + (
                f"Sin control: contado {pesos(sc_cont)} / debía {pesos(esp_sc)}"
                + (f" (dif. {pesos(dif_sc)})" if abs(dif_sc) >= 1 else " (cuadró)")
                + f" · BOLD sin control {pesos(sc['bold'])} · Principal: contado {pesos(total)} / debía {pesos(esp_pr)}"
                + (f" (dif. {pesos(dif_pr)})" if abs(dif_pr) >= 1 else " (cuadró)"))
        for k, q2 in sc_denoms.items():
            denoms[k] = denoms.get(k, 0) + q2
        cerrar_turno(t, current_user, total + sc_cont, denoms, nota[:300] or None)
        t.conteo_guardado = None
        db.session.commit()
        session["imprimir"] = url_for("turno_ticket", tid=t.id)
        return redirect(url_for("caja_facil_cerrada", tid=t.id))
    except ErrorNegocio as e:
        db.session.rollback()
        errores_flash(e)
        return redirect(url_for("caja_facil") + "#contar")


@app.route("/mi-caja/cerrada/<int:tid>")
@requiere("cajero")
def caja_facil_cerrada(tid):
    from models import Turno, MovCajaMayor
    t = get_or_404(Turno, tid)
    if t.abierto:
        return redirect(url_for("caja_facil"))
    r = services.resumen_turno(t)
    cfg = config()
    auto = MovCajaMayor.query.filter(MovCajaMayor.turno_id == t.id, MovCajaMayor.anulado.is_(False),
                                     MovCajaMayor.concepto.like("Traslado automático%")).all()
    sobre = round(sum(x.valor for x in auto if x.medio and x.medio.es_efectivo))
    queda = round((t.efectivo_contado or 0) - sobre)
    ef = services.efectivo()
    otros = [(d["medio"].nombre, round(d["ingresos"])) for d in r["medios"] if d["medio"].id != ef.id and round(d["ingresos"]) > 0]
    sal = [m for m in r["movs"] if m.tipo == "egreso" and m.medio_id == ef.id and m.origen != "caja_mayor"]
    compras = round(sum(m.valor for m in sal if m.origen in ("compra", "proveedor")))
    gastos = round(sum(m.valor for m in sal)) - compras
    estado = "Cuadró ✅" if abs(t.diferencia or 0) < 1 else (f"Faltaron {pesos(-t.diferencia)}" if t.diferencia < 0 else f"Sobraron {pesos(t.diferencia)}")
    lineas = [f"*{cfg.nombre or 'Moto Speed'} · Cierre caja #{t.numero}*",
              f"{t.cierre:%d/%m/%Y %I:%M %p} · {t.usuario.nombre if t.usuario else ''}",
              f"Ventas: {r['num_ventas']} por {pesos(r['ventas_total'])}"]
    lineas += [f"{nom}: {pesos(v)}" for nom, v in otros]
    sc = sin_control_turno(t)
    if sc["ventas"]:
        lineas.append(f"⚠️ Sin control: {sc['ventas']} venta(s) {pesos(sc['total'])} · efectivo {pesos(sc['efectivo'])} · BOLD {pesos(sc['bold'])}"
                      + (f" · contraentrega {pesos(sc['credito'])}" if sc["credito"] else ""))
    extra = round(sum(m.valor for m in r["movs"] if m.tipo == "ingreso" and (m.categoria or "").startswith("Ingreso extra")))
    if extra:
        lineas.append(f"Ingresos extra (no ventas): {pesos(extra)}")
    lineas += [f"Gastos del cajón: {pesos(gastos)}"] + ([f"Compras pagadas del cajón: {pesos(compras)}"] if compras else [])
    lineas += [f"Efectivo contado: {pesos(t.efectivo_contado or 0)} · {estado}",
               f"En el sobre: {pesos(sobre)} · Base que queda: {pesos(queda)}"]
    if t.nota_cierre:
        lineas.append(f"Nota: {t.nota_cierre}")
    texto = "\n".join(lineas)
    return render_template("caja_facil_cerrada.html", t=t, r=r, sobre=sobre, queda=queda, otros=otros, gastos=gastos,
                           compras=compras, sc=sc, estado=estado, texto=texto, wa=f"https://wa.me/?text={quote(texto)}")


# La portada de la tienda es el catálogo rápido (abre sin esperar al servidor). Con cualquier parámetro
# (?q=, ?cat=, ?pedido=1, ?clasica=1) se muestra la tienda de la app. CATALOGO_URL vacía = sin redirección.
CATALOGO_URL = os.getenv("CATALOGO_URL", "https://motospeed-catalogo.onrender.com").rstrip("/")


@app.route("/")
def raiz():
    cfg = config()
    if cfg.tienda_activa:
        return tienda()
    return redirect(url_for("login"))


@app.route("/tienda")
def tienda():
    cfg = config()
    if not cfg.tienda_activa:
        return render_template("tienda_cerrada.html"), 200
    if CATALOGO_URL and not request.args:
        return redirect(CATALOGO_URL + "/")
    q = (request.args.get("q") or "").strip()
    cat = request.args.get("cat", type=int)
    pagina = max(request.args.get("p", 1, type=int), 1)
    query = Producto.query.filter(Producto.activo.is_(True), Producto.en_tienda.is_(True), Producto.precio_detal > 0,
                                  ~Producto.codigo.ilike("ARR-%"))
    hay = db.or_(Producto.stock > 0, Producto.virtual.is_(True))
    if not cfg.tienda_muestra_agotados:
        query = query.filter(hay)
    if cat:
        query = query.filter(Producto.categoria_id == cat)
    palabras = []
    if q:
        # código interno exacto (con o sin ceros a la izquierda): directo a la ficha del repuesto
        if q.isdigit() and len(q) <= 8:
            exacto = query.filter(Producto.codigo_interno.in_({q, q.zfill(4)})).all()
            if len(exacto) == 1 and not exacto[0].lista_equivalencias:
                return redirect(url_for("tienda_producto", pid=exacto[0].id))
            # con variantes: se listan todas (0253-1, 0253-2…) para que el cliente elija su moto
        mv = re.fullmatch(r"(\d{1,8})\s*-\s*(\d{1,3})", q)   # código de variante: 0001-2
        if mv:
            exacto = query.filter(Producto.codigo_interno.in_({mv.group(1), mv.group(1).zfill(4)})).all()
            if len(exacto) == 1 and exacto[0].modelo_variante(int(mv.group(2))):
                return redirect(url_for("tienda_producto", pid=exacto[0].id, v=int(mv.group(2))))
        palabras = normalizar(q).split()[:6]
        for palabra in palabras:
            query = query.filter(Producto.busqueda.like(f"%{palabra}%"))
    orden = request.args.get("orden", "")
    if orden == "menor":
        query = query.order_by(Producto.precio_detal)
    elif orden == "mayor":
        query = query.order_by(Producto.precio_detal.desc())
    else:
        query = query.order_by(Producto.destacado.desc(), hay.desc(), Producto.imagen_v.desc(), Producto.nombre)
    # cada equivalencia (modelo de moto) sale como una tarjeta propia: mismo repuesto, misma foto y stock
    items = []
    for p in query.all():
        variantes = p.variantes()
        if not variantes:
            items.append((p, 0, None, None))
            continue
        base = p.texto_base() if palabras else ""
        for nv, modelo, cod in variantes:
            if palabras:
                texto = base + " " + normalizar(modelo)
                if not all(w in texto for w in palabras):
                    continue
            items.append((p, nv, modelo, cod))
    if palabras and not items:   # la búsqueda pegaba en varias equivalencias a la vez: se muestran todas
        for p in query.all():
            items += [(p, nv, mo, cod) for nv, mo, cod in p.variantes()] or [(p, 0, None, None)]
    total = len(items)
    por_pagina = 24
    prods = items[(pagina - 1) * por_pagina: pagina * por_pagina]
    reservado = reservado_por_producto()
    # conteo por categoría contando cada variante (equivalencia) como un producto, igual que en la grilla
    cuenta = {}
    for cid, eq in (db.session.query(Producto.categoria_id, Producto.equivalencias)
                    .filter(Producto.activo.is_(True), Producto.en_tienda.is_(True), Producto.categoria_id.isnot(None),
                            ~Producto.codigo.ilike("ARR-%"))):
        cuenta[cid] = cuenta.get(cid, 0) + max(len(separar_equivalencias(eq)), 1)
    cats = [(c, cuenta[c.id]) for c in Categoria.query.filter(Categoria.id.in_(cuenta)).order_by(Categoria.nombre)]
    return render_template("tienda.html", prods=prods, reservado=reservado, q=q, cat=cat, cats=cats, total=total,
                           pagina=pagina, paginas=max((total + por_pagina - 1) // por_pagina, 1), orden=orden,
                           medios=MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all())


@app.route("/tienda/p/<int:pid>")
@app.route("/tienda/p/<int:pid>/<int:v>")
def tienda_producto(pid, v=0):
    cfg = config()
    p = db.session.get(Producto, pid)
    if not cfg.tienda_activa or p is None or not p.activo or not p.en_tienda or p.es_arrastre_codigo:
        abort(404)
    # En la tienda cada equivalencia es un producto propio (0253-1, 0253-2…): la ficha general del
    # repuesto no se muestra y las equivalencias no se listan.
    if p.lista_equivalencias and not p.modelo_variante(v):
        return redirect(url_for("tienda_producto", pid=pid, v=1))
    if v and not p.modelo_variante(v):
        return redirect(url_for("tienda_producto", pid=pid))
    reservado = reservado_por_producto()
    disp = p.disponible(reservado)
    relacionados = []
    if p.categoria_id:
        for r in (Producto.query.filter(Producto.activo.is_(True), Producto.en_tienda.is_(True), Producto.id != p.id,
                                        ~Producto.codigo.ilike("ARR-%"),
                                        Producto.categoria_id == p.categoria_id,
                                        db.or_(Producto.stock > 0, Producto.virtual.is_(True)))
                  .order_by(Producto.imagen_v.desc()).limit(8).all()):
            relacionados += [(r, nv, mo, cod) for nv, mo, cod in r.variantes()] or [(r, 0, None, None)]
        relacionados = relacionados[:8]
    return render_template("tienda_producto.html", p=p, disp=disp, relacionados=relacionados, reservado=reservado,
                           var_n=v, var_modelo=p.modelo_variante(v), var_cod=dict((n, c) for n, _, c in p.variantes()).get(v),
                           medios=MedioPago.query.filter_by(activo=True).order_by(MedioPago.orden).all())


# Datos PÚBLICOS para el catálogo estático (catalogo/): solo lo que ya muestra la tienda. Nunca costos,
# proveedores, ubicación ni existencias exactas.
_CATALOGO = {"t": 0, "datos": None}


def datos_catalogo():
    cfg = config()
    base = {"activa": bool(cfg.tienda_activa), "nombre": cfg.nombre, "eslogan": cfg.eslogan or "",
            "mensaje": cfg.tienda_mensaje or "", "envio": cfg.tienda_envio or "", "direccion": cfg.direccion or "",
            "ciudad": cfg.ciudad or "", "whatsapp": cfg.whatsapp or "", "mapa": lugar_maps(),
            "horario": horario_tienda()["filas"], "facebook": cfg.facebook_url or "", "instagram": cfg.instagram_url or "",
            "cats": [], "items": []}
    if not cfg.tienda_activa:
        return base
    query = Producto.query.filter(Producto.activo.is_(True), Producto.en_tienda.is_(True), Producto.precio_detal > 0,
                                  ~Producto.codigo.ilike("ARR-%"))
    hay = db.or_(Producto.stock > 0, Producto.virtual.is_(True))
    if not cfg.tienda_muestra_agotados:
        query = query.filter(hay)
    reservado = reservado_por_producto()
    cats = {c.id: c.nombre for c in Categoria.query.all()}
    for p in query.order_by(Producto.destacado.desc(), hay.desc(), Producto.imagen_v.desc(), Producto.nombre, Producto.id):
        disp = p.disponible(reservado)
        # 0 = agotado · 1 y 2 = «Últimas» · 3 = disponible (igual que las etiquetas de la tienda)
        q = 0 if disp <= 0 else (disp if disp <= 2 else 3)
        for nv, modelo, cod in p.variantes() or [(0, "", p.codigo_interno or "")]:
            base["items"].append({"id": p.id, "v": nv, "cod": cod or p.codigo, "nom": p.nombre, "modelo": modelo or "",
                                  "marca": p.marca or "", "compat": p.compatibilidad or "", "cat": p.categoria_id or 0,
                                  "precio": p.precio_detal, "q": q, "dest": 1 if p.destacado else 0,
                                  "img": p.imagen_v or 0})
    usadas = {i["cat"] for i in base["items"]}
    base["cats"] = sorted(([i, n] for i, n in cats.items() if i in usadas), key=lambda x: x[1])
    return base


@app.route("/catalogo.json")
def catalogo_json():
    if _CATALOGO["datos"] is None or time.time() - _CATALOGO["t"] > 60:   # cuida las conexiones a la base
        _CATALOGO.update(t=time.time(), datos=datos_catalogo())
    r = jsonify(_CATALOGO["datos"])
    r.headers["Access-Control-Allow-Origin"] = "*"
    r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/tienda/disponible", methods=["POST"])
def tienda_disponible():
    """El carrito consulta precio y disponibilidad actuales antes de pedir."""
    d = request.get_json(silent=True) or {}
    ids = [int(x) for x in (d.get("ids") or [])[:60] if str(x).isdigit()]
    reservado = reservado_por_producto()
    out = {}
    for p in Producto.query.filter(Producto.id.in_(ids)).all() if ids else []:
        ok = p.activo and p.en_tienda and p.precio_detal > 0 and not p.es_arrastre_codigo
        out[p.id] = {"nombre": p.nombre, "codigo": p.codigo, "precio": p.precio_detal if ok else 0,
                     "cod": p.codigo_interno or p.codigo, "var": {n: [m, c] for n, m, c in p.variantes()},
                     "disp": p.disponible(reservado) if ok else 0,
                     "img": url_for("img_producto", pid=p.id, v=p.imagen_v, s="t") if p.imagen_v else ""}
    return jsonify(out)


@app.route("/tienda/pedido", methods=["POST"])
def tienda_pedido():
    cfg = config()
    if not cfg.tienda_activa:
        return jsonify(ok=False, errores=["La tienda está cerrada en este momento."]), 400
    if not limitar("pedido:" + ip(), 6, 3600):
        return jsonify(ok=False, errores=["Hiciste muchos pedidos seguidos. Escríbenos por WhatsApp."]), 429
    d = request.get_json(silent=True) or {}
    if d.get("web"):  # campo trampa para bots
        return jsonify(ok=True, url=url_for("tienda"))
    try:
        ped = crear_pedido(d, d.get("items"))
        db.session.commit()
    except ErrorNegocio as e:
        db.session.rollback()
        return jsonify(ok=False, errores=e.errores), 400
    return jsonify(ok=True, url=url_for("tienda_estado_pedido", token=ped.token))


@app.route("/tienda/pedido/<token>")
def tienda_estado_pedido(token):
    cfg = config()
    p = Pedido.query.filter_by(token=token).first_or_404()
    lineas = [f"Hola {cfg.nombre}, acabo de hacer el pedido *{p.folio}* en la tienda online:", ""]
    lineas += [f"{cant(i.cantidad)} × {i.nombre} ({i.codigo})" for i in p.items]
    lineas += ["", f"*Total: {pesos(p.total)}*", f"Entrega: {dict(recoger='Recojo en el local', domicilio='Domicilio', envio='Envío nacional')[p.entrega]}"]
    if p.direccion:
        lineas.append(f"Dirección: {p.direccion}{', ' + p.ciudad if p.ciudad else ''}")
    lineas.append(f"Nombre: {p.nombre}")
    ultimo = CobroWompi.query.filter_by(pedido_id=p.id).order_by(CobroWompi.id.desc()).first()
    return render_template("tienda_pedido.html", p=p, vencido=pedido_vencido(p),
                           wa=wa_link(cfg.whatsapp, "\n".join(lineas)) if cfg.whatsapp else "",
                           puede_wompi=_pedido_puede_wompi(p), cobro=ultimo, ESTADOS_WOMPI=wompi.ESTADOS,
                           medios=MedioPago.query.filter(MedioPago.activo.is_(True), MedioPago.tipo != "efectivo",
                                                         MedioPago.wompi.is_(False)).order_by(MedioPago.orden).all())


# ================================================================ Wompi
def _medio_wompi():
    m = MedioPago.query.filter_by(wompi=True, activo=True).first()
    return m if m and wompi.activo() else None


def _pedido_puede_wompi(p):
    return (p.estado == "pendiente" and not p.es_preventa and not p.pagado_en_linea and not pedido_vencido(p)
            and (p.total or 0) >= 1500 and _medio_wompi() is not None)


def _nuevo_cobro(tipo, monto, pedido=None, usuario=None, prefijo="POS"):
    c = CobroWompi(referencia=f"{prefijo}-{secrets.token_hex(4).upper()}", token=secrets.token_urlsafe(16),
                   tipo=tipo, pedido=pedido, monto=round(monto), usuario_id=usuario.id if usuario else None)
    db.session.add(c)
    db.session.flush()
    return c


@app.route("/tienda/pedido/<token>/pagar", methods=["POST"])
def tienda_pagar_pedido(token):
    """Pago en línea de un pedido de la tienda: crea el cobro y manda al cliente al checkout de Wompi."""
    p = Pedido.query.filter_by(token=token).first_or_404()
    if not _pedido_puede_wompi(p):
        flash("Este pedido ya no se puede pagar en línea. Escríbenos por WhatsApp.", "err")
        return redirect(url_for("tienda_estado_pedido", token=token))
    if not limitar("wompi:" + ip(), 12, 3600):
        flash("Intentaste pagar muchas veces seguidas. Escríbenos por WhatsApp.", "err")
        return redirect(url_for("tienda_estado_pedido", token=token))
    c = _nuevo_cobro("pedido", p.total, pedido=p, prefijo=p.folio)
    db.session.commit()
    return redirect(wompi.url_checkout(c.referencia, c.monto, url_for("wompi_retorno", _external=True),
                                       {"email": p.email, "full-name": p.nombre}))


@app.route("/pagar/<token>")
def pagar_publico(token):
    """Enlace del QR que muestra la caja: lleva al cliente al checkout de Wompi por el valor exacto."""
    c = CobroWompi.query.filter_by(token=token, tipo="pos").first_or_404()
    vencido = c.creado < ahora() - timedelta(hours=2)
    if c.estado == "PENDING" and not c.tx_id and not vencido and wompi.activo():
        return redirect(wompi.url_checkout(c.referencia, c.monto, url_for("wompi_retorno", _external=True)))
    return render_template("wompi_resultado.html", c=c, vencido=vencido and c.estado == "PENDING",
                           ESTADOS=wompi.ESTADOS, METODOS=wompi.METODOS)


@app.route("/wompi/retorno")
def wompi_retorno():
    """Wompi devuelve al cliente aquí con ?id=<transacción>; se consulta el estado real (no se confía en la URL)."""
    tx = wompi.consultar(request.args.get("id", "")[:60]) if request.args.get("id") else None
    c = services.wompi_procesar(tx) if tx else None
    db.session.commit()
    if c and c.tipo == "pedido" and c.pedido:
        if c.aprobado:
            flash("¡Pago aprobado! Ya estamos alistando tu pedido.", "ok")
        elif c.estado == "PENDING":
            flash("Tu pago está en proceso. Te avisamos apenas Wompi lo confirme.", "warn")
        else:
            flash("El pago no se aprobó. Puedes intentarlo de nuevo o escribirnos por WhatsApp.", "err")
        return redirect(url_for("tienda_estado_pedido", token=c.pedido.token))
    if c is None:
        return render_template("wompi_resultado.html", c=None, vencido=False, ESTADOS=wompi.ESTADOS,
                               METODOS=wompi.METODOS)
    return redirect(url_for("pagar_publico", token=c.token))


@app.route("/wompi/eventos", methods=["POST"])
def wompi_eventos():
    """URL de eventos de Wompi: confirma los pagos aunque el cliente cierre la ventana antes de volver."""
    cuerpo = request.get_json(silent=True) or {}
    if not wompi.evento_valido(cuerpo, request.headers.get("X-Event-Checksum")):
        print("wompi: evento con firma inválida (revisa WOMPI_EVENTS_SECRET)", flush=True)
        return jsonify(ok=False), 401
    if cuerpo.get("event") == "transaction.updated":
        services.wompi_procesar((cuerpo.get("data") or {}).get("transaction"))
        db.session.commit()
    return jsonify(ok=True)


@app.route("/pos/wompi/cobro", methods=["POST"])
@requiere("cajero")
def pos_wompi_cobro():
    """Cobro desde la caja: genera el QR que el cliente escanea con su celular para pagar con Wompi."""
    if _medio_wompi() is None:
        return jsonify(ok=False, errores=["Wompi no está configurado (faltan las llaves en Render)."]), 400
    valor = round(n((request.get_json(silent=True) or {}).get("valor")))
    if valor < 1500:
        return jsonify(ok=False, errores=["El cobro con Wompi debe ser de al menos $ 1.500."]), 400
    c = _nuevo_cobro("pos", valor, usuario=current_user)
    db.session.commit()
    link = url_for("pagar_publico", token=c.token, _external=True)
    return jsonify(ok=True, id=c.id, valor=c.monto, link=link, qr=url_for("pos_wompi_qr", cid=c.id),
                   whatsapp=wa_link("", f"Paga {pesos(c.monto)} a {config().nombre} con Wompi: {link}"),
                   estado=url_for("pos_wompi_estado", cid=c.id))


@app.route("/pos/wompi/<int:cid>/estado")
@requiere("cajero")
def pos_wompi_estado(cid):
    c = get_or_404(CobroWompi, cid)
    if c.estado == "PENDING" and c.creado < ahora() - timedelta(seconds=15):
        # por si el aviso de Wompi no ha llegado: se pregunta directamente (con la llave privada)
        for tx in wompi.buscar_por_referencia(c.referencia):
            services.wompi_procesar(tx)
        db.session.commit()
    return jsonify(id=c.id, estado=c.estado, estado_txt=wompi.ESTADOS.get(c.estado, c.estado), valor=c.monto,
                   tx=c.tx_id or "", metodo=wompi.METODOS.get(c.metodo or "", c.metodo or ""), mensaje=c.mensaje or "",
                   usado=bool(c.venta_id))


@app.route("/pos/wompi/<int:cid>/qr.svg")
@requiere("cajero")
def pos_wompi_qr(cid):
    import qrcode
    import qrcode.image.svg
    c = get_or_404(CobroWompi, cid)
    img = qrcode.make(url_for("pagar_publico", token=c.token, _external=True),
                      image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
    buf = BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml", headers={"Cache-Control": "no-store"})


@app.route("/csrf.json")
@login_required
def csrf_json():
    """Token fresco para la cola sin conexión (la copia guardada del POS puede tener uno viejo)."""
    r = jsonify(csrf=csrf_token())
    r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/sw.js")
def service_worker():
    r = send_file(os.path.join(app.static_folder, "sw.js"), mimetype="application/javascript")
    r.headers["Cache-Control"] = "no-cache"
    r.headers["Service-Worker-Allowed"] = "/"
    return r


@app.route("/manifest.webmanifest")
def manifest():
    r = send_file(os.path.join(app.static_folder, "manifest.webmanifest"), mimetype="application/manifest+json")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.route("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /panel\nDisallow: /pos\nDisallow: /r/\nAllow: /\n", mimetype="text/plain")


# ================================================= medidas por moto («¿Qué le sirve a mi moto?»)
@app.route("/medidas")
@requiere("cajero", "bodega")
def medidas_motos():
    import medidas
    q = (request.args.get("q") or "").strip()[:60]
    res = medidas.buscar_fichas(q)
    if q and len(res) == 1 and not res[0][1]:
        return redirect(url_for("medidas_moto", fid=res[0][0].id))
    return render_template("medidas.html", res=res, q=q, nombres=medidas.NOMBRE_CAMPO)


@app.route("/medidas/<int:fid>")
@requiere("cajero", "bodega")
def medidas_moto(fid):
    import medidas
    ficha = get_or_404(FichaMoto, fid)
    return render_template("medidas_moto.html", ficha=ficha, campos=medidas.CAMPOS, grupos=medidas.repuestos(ficha),
                           reservado=reservado_por_producto(), tomas=services.verificados_toma())


@app.route("/medidas/nueva", methods=["POST"])
@requiere("cajero", "bodega")
def medidas_nueva():
    import medidas
    marca = (request.form.get("marca") or "").strip()[:60]
    modelo = (request.form.get("modelo") or "").strip()[:80]
    if not modelo or not medidas.patron_de(modelo):
        flash("Escribe el modelo de la moto.", "err")
        return redirect(url_for("medidas_motos"))
    igual = next((x for x in FichaMoto.query.all() if medidas.junto(x.modelo) == medidas.junto(modelo)), None)
    if igual:
        flash("Esa moto ya tiene ficha.", "err")
        return redirect(url_for("medidas_moto", fid=igual.id))
    ficha = FichaMoto(marca=marca, modelo=modelo, patron=medidas.patron_de(modelo)[:200])
    db.session.add(ficha)
    db.session.commit()
    flash("Moto agregada. Llena las medidas que conozcas.", "ok")
    return redirect(url_for("medidas_moto", fid=ficha.id))


@app.route("/medidas/<int:fid>/editar", methods=["POST"])
@requiere("cajero", "bodega")
def medidas_editar(fid):
    """Guarda un dato de la ficha o la nota. «verificado» = alguien lo comprobó con la pieza, la moto o el manual."""
    import medidas
    ficha = get_or_404(FichaMoto, fid)
    f = request.form
    campo = f.get("campo") or ""
    if campo == "nota":
        ficha.nota = (f.get("medida") or "").strip()[:300] or None
    elif campo in medidas.NOMBRE_CAMPO:
        valor = (f.get("medida") or "").strip()[:120]
        d = ficha.dato(campo)
        if not valor:
            if d:
                db.session.delete(d)
        else:
            if not d:
                d = FichaDato(campo=campo, valor=valor)
                ficha.datos.append(d)
            if d.valor != valor or not d.fuente:
                d.fuente = "Escrito en el local"
            d.valor, d.verificado = valor, bool(f.get("verificado"))
            d.quien, d.fecha = current_user.nombre[:120], ahora()
    else:
        abort(400)
    db.session.commit()
    flash("Guardado.", "ok")
    return redirect(url_for("medidas_moto", fid=ficha.id) + "#fichas")


# ================================================= clientes y promos: recordatorios, prospectos de redes, promociones
from models import ESTADOS_PROSPECTO, Promo, PromoEnvio, Prospecto, Recordatorio, tel_wa, usuario_wa  # noqa: E402


@app.route("/recordatorios")
@requiere("cajero")
def recordatorios():
    ver = request.args.get("ver", "hoy")
    hoy = ahora().date()
    q = Recordatorio.query
    if ver == "proximos":
        q = q.filter(Recordatorio.estado == "pendiente", Recordatorio.fecha > hoy,
                     Recordatorio.fecha <= hoy + timedelta(days=7)).order_by(Recordatorio.fecha)
    elif ver == "avisados":
        q = q.filter(Recordatorio.estado == "avisado").order_by(Recordatorio.avisado_fecha.desc())
    elif ver == "todos":
        q = q.order_by(Recordatorio.fecha.desc())
    else:
        ver = "hoy"
        q = q.filter(Recordatorio.estado == "pendiente", Recordatorio.fecha <= hoy).order_by(Recordatorio.fecha)
    filas = q.limit(400).all()
    cfg = config()
    cuenta = {
        "hoy": crm.recordatorios_vencidos().count(),
        "proximos": Recordatorio.query.filter(Recordatorio.estado == "pendiente", Recordatorio.fecha > hoy,
                                              Recordatorio.fecha <= hoy + timedelta(days=7)).count(),
        "avisados": Recordatorio.query.filter_by(estado="avisado").count(),
    }
    return render_template("recordatorios.html", filas=filas, ver=ver, hoy=hoy, cuenta=cuenta,
                           textos={r.id: crm.texto_recordatorio(r, cfg) for r in filas},
                           con_dias=Producto.query.filter(Producto.activo.is_(True), Producto.recordar_dias > 0)
                           .order_by(Producto.nombre).all())


@app.route("/recordatorios/<int:rid>/estado", methods=["POST"])
@requiere("cajero")
def recordatorio_estado(rid):
    r = get_or_404(Recordatorio, rid)
    estado = (request.get_json(silent=True) or request.form).get("estado")
    if estado not in ("pendiente", "avisado", "descartado"):
        return jsonify(ok=False, errores=["Estado inválido."]), 400
    r.estado = estado
    r.avisado_fecha = ahora() if estado == "avisado" else r.avisado_fecha
    r.usuario_id = current_user.id
    db.session.commit()
    if request.is_json:
        return jsonify(ok=True)
    flash({"avisado": "Marcado como avisado.", "descartado": "Recordatorio descartado.",
           "pendiente": "El recordatorio volvió a pendientes."}[estado], "ok")
    return redirect(request.referrer or url_for("recordatorios"))


@app.route("/recordatorios/mensaje", methods=["POST"])
@requiere("admin")
def recordatorio_mensaje():
    cfg = config()
    txt = (request.form.get("msg_recordatorio") or "").strip()[:500]
    if len(txt) < 10:
        flash("Escribe el mensaje del recordatorio.", "err")
    else:
        cfg.msg_recordatorio = txt
        db.session.commit()
        flash("Mensaje del recordatorio guardado.", "ok")
    return redirect(url_for("recordatorios"))


# ---------------------------------------------------------------- prospectos de redes
def _prospectos_filtrados():
    a = request.args
    q = Prospecto.query
    if a.get("estado") in ESTADOS_PROSPECTO:
        q = q.filter(Prospecto.estado == a["estado"])
    if (a.get("q") or "").strip():
        like = f"%{a['q'].strip()}%"
        q = q.filter(or_(Prospecto.nombre.ilike(like), Prospecto.telefono.ilike(like), Prospecto.notas.ilike(like)))
    if (a.get("interes") or "").strip():
        q = q.filter(Prospecto.interes.ilike(f"%{a['interes'].strip()}%"))
    if (a.get("campana") or "").strip():
        q = q.filter(Prospecto.campana == a["campana"])
    lista = q.order_by(Prospecto.creado.desc()).limit(2000).all()
    if (a.get("moto") or "").strip():
        lista = [p for p in lista if crm.moto_coincide(p.moto, [a["moto"]])]
    return lista


@app.route("/prospectos")
@requiere("cajero")
def prospectos():
    lista = _prospectos_filtrados()
    todos = Prospecto.query.all()
    por_estado = defaultdict(int)
    por_moto = defaultdict(int)
    for p in todos:
        por_estado[p.estado] += 1
        if p.moto:
            por_moto[p.moto.strip().upper().replace(" ", "")] += 1
    campanas = sorted({p.campana for p in todos if p.campana})
    intereses = sorted({p.interes for p in todos if p.interes})
    msg = request.args.get("msg") or ("Hola {nombre} 👋 Te escribimos de " + (config().nombre or "Moto Speed")
                                      + ". Vimos que te interesan repuestos para tu {moto}. ¿Te podemos ayudar?")
    return render_template("prospectos.html", lista=lista, total=len(todos), por_estado=por_estado,
                           por_moto=sorted(por_moto.items(), key=lambda x: -x[1])[:8], campanas=campanas,
                           intereses=intereses, motos=crm.motos_conocidas(), estados=ESTADOS_PROSPECTO, msg=msg,
                           mensajes={p.id: crm.personalizar(msg, {"nombre": p.nombre, "moto": p.moto}) for p in lista},
                           tel_wa=tel_wa)


@app.route("/prospectos/importar", methods=["POST"])
@requiere("cajero")
def prospectos_importar():
    f = request.form
    filas = []
    arch = request.files.get("archivo")
    try:
        if arch and arch.filename:
            filas = crm.filas_de_excel(arch)
        if (f.get("texto") or "").strip():
            filas += crm.filas_de_texto(f.get("texto"))
    except Exception as e:   # archivo dañado o de otro formato
        flash(f"No pude leer el archivo: {e}. Súbelo como .xlsx o .csv.", "err")
        return redirect(url_for("prospectos"))
    if not filas:
        flash("No encontré contactos. Sube un Excel con una columna de celular o de usuario, o pega la lista.", "err")
        return redirect(url_for("prospectos"))
    nuevos, act, sin_tel = crm.importar_prospectos(filas, campana=(f.get("campana") or "").strip(),
                                                   interes=(f.get("interes") or "").strip(),
                                                   moto=(f.get("moto") or "").strip())
    db.session.commit()
    flash(f"Prospectos: {nuevos} nuevo(s), {act} ya estaban (se actualizaron)"
          + (f", {sin_tel} fila(s) sin celular ni usuario válido se saltaron" if sin_tel else "") + ".", "ok")
    if nuevos:
        avisar_cambio("Prospectos", f"{nuevos} prospecto(s) de redes cargados",
                      f"Campaña: {f.get('campana') or '—'} · Interés: {f.get('interes') or '—'}", url_for("prospectos"))
        db.session.commit()
    return redirect(url_for("prospectos"))


@app.route("/prospectos/nuevo", methods=["GET", "POST"])
@app.route("/prospectos/<int:pid>", methods=["GET", "POST"])
@requiere("cajero")
def prospecto_form(pid=None):
    p = get_or_404(Prospecto, pid) if pid else Prospecto(estado="nuevo")
    if request.method == "POST":
        f = request.form
        if f.get("solo_estado"):
            if f.get("estado") in ESTADOS_PROSPECTO:
                p.estado = f["estado"]
                db.session.commit()
                flash(f"{p.nombre or p.telefono}: {p.estado_nombre}.", "ok")
            return redirect(request.referrer or url_for("prospectos"))
        tel = (f.get("telefono") or "").strip()[:40]
        norm = tel_wa(tel)
        usuario = "" if norm else usuario_wa(tel)
        igual = Prospecto.tel_norm == norm if norm else db.func.lower(Prospecto.telefono) == usuario
        otro = Prospecto.query.filter(igual, Prospecto.id != (p.id or 0)).first() if norm or usuario else None
        if not norm and not usuario:
            flash("Escribe un celular válido (10 dígitos) o el usuario de WhatsApp con @.", "err")
        elif otro:
            flash(f"Ese {'celular' if norm else 'usuario'} ya está en los prospectos ({otro.nombre or otro.telefono}).", "err")
        else:
            p.telefono, p.tel_norm = (tel, norm) if norm else (usuario, None)
            for campo, largo in (("nombre", 140), ("moto", 80), ("interes", 120), ("campana", 120), ("notas", 300)):
                setattr(p, campo, (f.get(campo) or "").strip()[:largo] or None)
            p.estado = f.get("estado") if f.get("estado") in ESTADOS_PROSPECTO else "nuevo"
            p.no_contactar = bool(f.get("no_contactar"))
            db.session.add(p)
            db.session.commit()
            flash("Prospecto guardado.", "ok")
            return redirect(url_for("prospectos"))
    return render_template("prospecto_form.html", p=p, estados=ESTADOS_PROSPECTO, motos=crm.motos_conocidas())


@app.route("/prospectos/<int:pid>/borrar", methods=["POST"])
@requiere("admin")
def prospecto_borrar(pid):
    p = get_or_404(Prospecto, pid)
    db.session.delete(p)
    db.session.commit()
    flash("Prospecto borrado.", "ok")
    return redirect(url_for("prospectos"))


@app.route("/prospectos/<int:pid>/contactado", methods=["POST"])
@requiere("cajero")
def prospecto_contactado(pid):
    p = get_or_404(Prospecto, pid)
    p.ultimo_envio = ahora()
    p.envios = (p.envios or 0) + 1
    if p.estado == "nuevo":
        p.estado = "contactado"
    db.session.commit()
    return jsonify(ok=True, estado=p.estado_nombre)


@app.route("/prospectos/excel")
@requiere("cajero")
def prospectos_excel():
    lista = _prospectos_filtrados()
    buf = crm.excel("Prospectos", ["Nombre", "Celular", "WhatsApp", "Moto", "Interés", "Campaña", "Estado",
                                   "Mensajes enviados", "Último envío", "Notas", "Cargado"],
                    [(p.nombre, p.telefono, p.tel_norm, p.moto, p.interes, p.campana, p.estado_nombre, p.envios,
                      p.ultimo_envio.strftime("%d/%m/%Y") if p.ultimo_envio else "", p.notas,
                      p.creado.strftime("%d/%m/%Y") if p.creado else "") for p in lista])
    return send_file(buf, as_attachment=True, download_name="prospectos_redes.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/prospectos/plantilla")
@requiere("cajero")
def prospectos_plantilla():
    buf = crm.excel("Prospectos", ["Nombre", "Celular", "Moto", "Interés", "Campaña", "Notas"],
                    [("Juan Pérez", "3001234567", "GN125", "Llantas", "Facebook noviembre", "Ejemplo: borra esta fila")])
    return send_file(buf, as_attachment=True, download_name="plantilla_prospectos.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------------------------------------------------------------- promociones
def _filtros_de_form(f):
    import json as _json
    motos = [m.strip() for m in re.split(r"[,\n]", f.get("motos") or "") if m.strip()]
    return _json.dumps({
        "clientes": bool(f.get("clientes")), "prospectos": bool(f.get("prospectos")), "motos": motos,
        "categoria_id": int(f["categoria_id"]) if (f.get("categoria_id") or "").isdigit() else None,
        "producto": (f.get("producto") or "").strip()[:80], "interes": (f.get("interes") or "").strip()[:80],
        "estados": [e for e in f.getlist("estados") if e in ESTADOS_PROSPECTO],
        "excluir_dias": max(int(n(f.get("excluir_dias"), 7)), 0), "compro_dias": max(int(n(f.get("compro_dias"))), 0),
        "enlace": bool(f.get("enlace")),
    }, ensure_ascii=False)


@app.route("/promos")
@requiere("cajero")
def promos():
    lista = Promo.query.filter_by(activa=True).order_by(Promo.creado.desc()).all()
    enviados = dict(db.session.query(PromoEnvio.promo_id, db.func.count(PromoEnvio.id)).group_by(PromoEnvio.promo_id).all())
    return render_template("promos.html", lista=lista, enviados=enviados)


@app.route("/promos/nueva", methods=["GET", "POST"])
@app.route("/promos/<int:pid>/editar", methods=["GET", "POST"])
@requiere("cajero")
def promo_form(pid=None):
    p = get_or_404(Promo, pid) if pid else Promo(filtros=None)
    if request.method == "POST":
        f = request.form
        p.titulo = (f.get("titulo") or "").strip()[:140]
        p.mensaje = (f.get("mensaje") or "").strip()[:2000]
        p.filtros = _filtros_de_form(f)
        img = request.files.get("imagen")
        if img and img.filename:
            try:
                datos = procesar_imagen(img, lado=1200)
            except ErrorNegocio as e:
                flash(e.errores[0], "err")
                return render_template("promo_form.html", p=p, filtros=crm.leer_filtros(p), **_datos_promo_form())
            p.imagen, p.imagen_mime, p.imagen_v = datos, "image/jpeg", (p.imagen_v or 0) + 1
        if f.get("quitar_imagen"):
            p.imagen, p.imagen_mime, p.imagen_v = None, None, (p.imagen_v or 0) + 1
        if len(p.titulo) < 2 or len(p.mensaje) < 5:
            flash("Escribe el título y el mensaje de la promo.", "err")
        elif not (crm.leer_filtros(p)["clientes"] or crm.leer_filtros(p)["prospectos"]):
            flash("Elige si la promo va a clientes, a prospectos o a ambos.", "err")
        else:
            if not p.token:
                p.token = secrets.token_urlsafe(10)
            if not p.id:
                p.usuario_id = current_user.id
            db.session.add(p)
            db.session.commit()
            flash("Promo guardada. Abajo está la lista de a quién enviarla.", "ok")
            return redirect(url_for("promo_detalle", pid=p.id))
    return render_template("promo_form.html", p=p, filtros=crm.leer_filtros(p), **_datos_promo_form())


def _datos_promo_form():
    return {"categorias": Categoria.query.order_by(Categoria.nombre).all(), "motos": crm.motos_conocidas(),
            "estados": ESTADOS_PROSPECTO,
            "intereses": sorted({x for (x,) in db.session.query(Prospecto.interes).filter(Prospecto.interes.isnot(None)).distinct()})}


@app.route("/promos/contar", methods=["POST"])
@requiere("cajero")
def promo_contar():
    import json as _json
    lista = crm.audiencia(_json.loads(_filtros_de_form(request.form)))
    return jsonify(total=len(lista), clientes=sum(1 for d in lista if d["tipo"] == "cliente"),
                   prospectos=sum(1 for d in lista if d["tipo"] == "prospecto"),
                   recientes=sum(1 for d in lista if d.get("reciente")))


def _destinatarios(p):
    f = crm.leer_filtros(p)
    lista = crm.audiencia(f)
    ya = {t for (t,) in db.session.query(PromoEnvio.tel_norm).filter(PromoEnvio.promo_id == p.id)}
    enlace = url_for("promo_publica", token=p.token, _external=True) if p.imagen_v and p.imagen_mime and f.get("enlace") else ""
    for d in lista:
        d["enviado"] = d["tel_norm"] in ya
        d["mensaje"] = crm.personalizar(p.mensaje, d) + (f"\n\n👉 {enlace}" if enlace else "")
    return lista, f


@app.route("/promos/<int:pid>")
@requiere("cajero")
def promo_detalle(pid):
    p = get_or_404(Promo, pid)
    lista, f = _destinatarios(p)
    cat = db.session.get(Categoria, f["categoria_id"]) if f.get("categoria_id") else None
    return render_template("promo_detalle.html", p=p, lista=lista, f=f, cat=cat, estados=ESTADOS_PROSPECTO)


@app.route("/promos/<int:pid>/enviado", methods=["POST"])
@requiere("cajero")
def promo_enviado(pid):
    p = get_or_404(Promo, pid)
    d = request.get_json(silent=True) or {}
    norm = tel_wa(d.get("tel_norm"))
    if not norm:
        return jsonify(ok=False, errores=["Celular inválido."]), 400
    if d.get("deshacer"):
        PromoEnvio.query.filter_by(promo_id=p.id, tel_norm=norm).delete()
    elif not PromoEnvio.query.filter_by(promo_id=p.id, tel_norm=norm).first():
        crm.registrar_envio(p, {"tel_norm": norm, "nombre": d.get("nombre"), "tipo": d.get("tipo"),
                                "ref_id": int(d["ref_id"]) if str(d.get("ref_id") or "").isdigit() else None}, current_user)
    db.session.commit()
    return jsonify(ok=True)


@app.route("/promos/<int:pid>/excel")
@requiere("cajero")
def promo_excel(pid):
    p = get_or_404(Promo, pid)
    lista, _ = _destinatarios(p)
    buf = crm.excel("Destinatarios", ["Nombre", "Celular", "WhatsApp", "Moto", "Tipo", "Detalle", "Ya enviado", "Mensaje"],
                    [(d["nombre"], d["telefono"], d["tel_norm"], d["moto"], d["tipo"], d["detalle"],
                      "Sí" if d["enviado"] else "", d["mensaje"]) for d in lista])
    nombre = re.sub(r"[^a-z0-9]+", "_", normalizar(p.titulo))[:40] or "promo"
    return send_file(buf, as_attachment=True, download_name=f"promo_{nombre}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/promos/<int:pid>/archivar", methods=["POST"])
@requiere("cajero")
def promo_archivar(pid):
    p = get_or_404(Promo, pid)
    p.activa = False
    db.session.commit()
    flash("Promo archivada.", "ok")
    return redirect(url_for("promos"))


@app.route("/promo/<token>")
def promo_publica(token):
    p = Promo.query.filter_by(token=token).first_or_404()
    return render_template("promo_publica.html", p=p, cfg=config(), wa=tel_wa(config().whatsapp or config().telefono))


@app.route("/promo/<token>/imagen.jpg")
def promo_imagen(token):
    p = Promo.query.filter_by(token=token).first_or_404()
    if not p.imagen:
        abort(404)
    r = send_file(BytesIO(p.imagen), mimetype=p.imagen_mime or "image/jpeg")
    r.headers["Cache-Control"] = "public, max-age=86400"
    return r


if __name__ == "__main__":
    app.run(debug=True, port=int(os.getenv("PORT", 5000)))
