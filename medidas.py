"""Medidas por moto («¿Qué le sirve a mi moto?»): ficha de cada moto con la medida de sus piezas y los repuestos
del inventario que le sirven. Cada dato lleva su fuente y queda «por confirmar» hasta que alguien del local lo verifica.
Las fichas iniciales están en FICHAS: se cargan una sola vez; de ahí en adelante se corrigen en la pantalla."""
import re

from sqlalchemy.orm import joinedload

from buscador import _medida_de
from models import FichaDato, FichaMoto, Producto, db, normalizar

CAMPOS = [
    ("Arrastre", [("paso", "Paso de cadena"), ("eslabones", "Eslabones"), ("dientes", "Dientes piñón / corona"),
                  ("huecos", "Huecos de la corona"), ("centro", "Centro de la corona (mm)"), ("estrias", "Estrías del piñón")]),
    ("Llantas", [("llanta_del", "Llanta delantera"), ("llanta_tras", "Llanta trasera")]),
    ("Motor", [("bujia", "Bujía"), ("aceite", "Aceite (tipo y cantidad)"), ("filtro_aceite", "Filtro de aceite")]),
    ("Frenos", [("freno_del", "Freno delantero"), ("freno_tras", "Freno trasero")]),
    ("Otros", [("bateria", "Batería"), ("reten", "Retén de barras")]),
]
NOMBRE_CAMPO = {k: n for _, campos in CAMPOS for k, n in campos}

INV = "Nombre o compatibilidad del repuesto en el inventario"
_428 = ("paso", "428", INV)

# clave, marca, modelo, palabras con las que se reconoce en el inventario (expresión regular), nota, datos
FICHAS = [
    ("gn125", "Suzuki", "GN 125", r"\bgn ?h? ?125|\bgn\b", "También GN 125 H, Nova, F y ABS. Hay coronas de 38, 42 y 43: contar los dientes de la que trae.", [
        ("paso", "428", "bikez.com (GN 125 2022)"), ("eslabones", "122", "bikez.com (GN 125 2022)"),
        ("dientes", "14/38 · 14/42 · 14/43", INV),
        ("llanta_del", "2.75-18", "Ficha Suzuki (motocorp.pe) y galgo.com"), ("llanta_tras", "3.50-16", "Ficha Suzuki (motocorp.pe) y galgo.com"),
        ("bujia", "Champion RG4HC", INV), ("filtro_aceite", "El de GN 125 / GS 125 / Gixxer 150", INV),
        ("freno_del", "Disco (pastillas)", "galgo.com"), ("freno_tras", "Tambor (bandas)", "galgo.com"),
        ("reten", "32x44x10.5", INV)]),
    ("nkd125", "AKT", "NKD 125", r"nkd", "AKT también vende la 90/90-18 como llanta trasera de la NKD.", [
        _428, ("dientes", "15/38", INV),
        ("llanta_del", "2.75-18", "galgo.com y zagamotos.com"), ("llanta_tras", "3.00-18", "galgo.com y zagamotos.com"),
        ("bujia", "Champion P-RA7HC", INV), ("freno_del", "Disco (pastillas)", "galgo.com"), ("freno_tras", "Tambor (bandas)", "galgo.com"),
        ("bateria", "12N6.5L", INV), ("reten", "27x37x10.5", INV)]),
    ("ax100", "Suzuki", "AX 100", r"\bax ?100", "Motor de dos tiempos.", [
        ("dientes", "14/42", "Wikipedia (Suzuki AX100)"), ("llanta_del", "2.75-18", "Vendedor de llantas (pacifiko.com)")]),
    ("boxerct100", "Bajaj", "Boxer CT 100", r"boxer(?! (bm ?)?150)", "La 15/42 es para CT 102 KS/ES (2020) y CT 125: en modelos anteriores contar dientes.", [
        _428, ("dientes", "15/42", INV), ("huecos", "4", INV),
        ("llanta_del", "2.75-17", "Bajaj Colombia"), ("llanta_tras", "3.00-17", "Bajaj Colombia"),
        ("bujia", "Champion PRZ9HC", INV), ("freno_del", "Tambor 110 mm (bandas)", "Bajaj"), ("freno_tras", "Tambor 110 mm (bandas)", "Bajaj Colombia"),
        ("bateria", "YB2.5L", INV), ("reten", "30x42x11", INV)]),
    ("fz16", "Yamaha", "FZ 16 / FZ 2.0", r"\bfz ?16|\bfz ?s? ?2 0|\bfz 12n5", "La FZ 2.0 S modelo 2020 usa 15/41.", [
        _428, ("dientes", "14/40 · 15/41 (FZ 2.0 S 2020)", INV),
        ("llanta_del", "100/80-17", "bikez.com"), ("llanta_tras", "140/60-17", "bikez.com"),
        ("bujia", "DR8EA", INV), ("freno_del", "Disco (pastillas)", "bikez.com"), ("freno_tras", "Tambor 130 mm (bandas)", "bikez.com (versión de banda)"),
        ("filtro_aceite", "El de XTZ 150 / FZ16 / Pulsar 135", INV), ("bateria", "12N5L-BS", INV)]),
    ("cb125f", "Honda", "CB 125F", r"\bcb ?125 ?f", "", [
        ("paso", "428", "soymotero.net (CB125F europea 2026)"), ("dientes", "14/44", INV),
        ("llanta_del", "80/100-18", "galgo.com"), ("llanta_tras", "90/90-18", "galgo.com"),
        ("freno_del", "Disco (pastillas); hay versión de tambor", "galgo.com y lamoto.com.ar"), ("freno_tras", "Tambor 130 mm (bandas)", "galgo.com")]),
    ("ax4", "Suzuki", "AX 4", r"\bax ?4\b", "Las llantas pueden cambiar según la versión: mirar la que trae.", [
        ("paso", "428", "Ficha AX4 (Suzuki México)"), ("eslabones", "104", "Ficha AX4 (Suzuki México)"), ("dientes", "14/35", INV),
        ("llanta_del", "2.50-17", "Ficha AX4 (Suzuki México)"), ("llanta_tras", "2.75-17", "Ficha AX4 (Suzuki México)"),
        ("freno_del", "Tambor (bandas)", "Ficha AX4 (Suzuki México)"), ("freno_tras", "Tambor (bandas)", "Ficha AX4 (Suzuki México)"),
        ("reten", "27x37x10.5", INV)]),
    ("arsen2", "Keeway", "Arsen 2", r"\barsen ?(2|ii)\b|\barsen$", "", [
        ("dientes", "15/41", INV), ("bujia", "Champion P-RA7HC", INV)]),
    ("pulsar180", "Bajaj", "Pulsar 180", r"\bpulsar (\d{3} )*180\b", "Las primeras (2004-2005) traían 100/90-17 atrás. El freno trasero puede ser de disco o de tambor.", [
        ("llanta_del", "90/90-17", "Bajaj"), ("llanta_tras", "120/80-17", "Bajaj"),
        ("bujia", "Champion RG4HC", INV), ("freno_del", "Disco (pastillas)", "Bajaj"), ("freno_tras", "Disco o tambor, según versión", "Bajaj y motorcyclespecs.co.za"),
        ("reten", "31x43x10.5", INV)]),
    ("pulsar135", "Bajaj", "Pulsar 135", r"\bpulsar (\d{3} )*135\b", "", [
        _428, ("dientes", "14/42", INV), ("filtro_aceite", "El de XTZ 150 / FZ16 / Pulsar 135", INV), ("reten", "30x42x11", INV)]),
    ("cb110", "Honda", "CB 110", r"\bcb ?110|\bcb11\b", "En el inventario la delantera aparece como 2.75-17.", [
        ("llanta_del", "70/100-17", "bikez.com"), ("llanta_tras", "80/100-17", "bikez.com"),
        ("freno_del", "Disco (pastillas)", "bikez.com"), ("freno_tras", "Tambor (bandas)", "bikez.com"),
        ("bateria", "YTX4L-BS", INV), ("reten", "30x42x11", INV)]),
    ("cr4125", "AKT", "CR4 125", r"(?<!160 )(?<!162 )\bcr4(?! ?(160|162|200))", "No confundir con CR4 160, 162 y 200.", [
        _428, ("dientes", "14/39", INV), ("huecos", "4", INV),
        ("llanta_del", "80/90-17", "galgo.com"), ("llanta_tras", "110/80-17", "galgo.com"),
        ("bujia", "Champion P-RA7HC", INV), ("freno_del", "Disco 230 mm (pastillas)", "bikes4sale.com"), ("freno_tras", "Tambor (bandas)", "galgo.com"),
        ("reten", "27x37x10.5", INV)]),
    ("ecodeluxe", "Honda / Hero", "Eco Deluxe", r"\beco ?(deluxe|100)|\bec$", "", [
        ("dientes", "14/44", "Vendedor (Mundimotos, kit Hero original)"),
        ("llanta_del", "2.75-18", "Ficha Hero Guatemala"), ("llanta_tras", "2.75-18", "Ficha Hero Guatemala"),
        ("bujia", "NGK CR7HSA / Champion P-RZ9HC", "Manual Hero Eco Deluxe"),
        ("freno_del", "Tambor (bandas)", "galgo.com"), ("freno_tras", "Tambor (bandas)", "galgo.com"), ("reten", "30x42x11", INV)]),
    ("akt110", "AKT", "AKT 110", r"\bakt? ?110", "", [
        ("llanta_del", "2.50-17", INV), ("llanta_tras", "2.75-17", INV)]),
    ("ttr200", "AKT", "TTR 200", r"\bttr ?(\d{3} )*200|\b200 ?ttr", "", [
        ("paso", "520", INV), ("dientes", "13/40", INV),
        ("llanta_del", "90/90-19", "galgo.com y AKT Motos"), ("llanta_tras", "110/90-17", "galgo.com y AKT Motos"),
        ("bujia", "Champion P-RA7HC", INV), ("freno_del", "Disco (pastillas)", "galgo.com"), ("freno_tras", "Disco (pastillas)", "galgo.com")]),
    ("xr150l", "Honda", "XR 150L", r"\bxr ?150|\bxr cbf 150", "Falta confirmar los dientes de la corona.", [
        ("dientes", "Piñón de 15; corona por confirmar", INV),
        ("llanta_del", "90/90-19", "Honda"), ("llanta_tras", "110/90-17", "Honda"), ("bujia", "Champion RG4HC", INV),
        ("freno_del", "Disco 240 mm (pastillas)", "Honda"), ("freno_tras", "Tambor 110 mm (bandas)", "Honda"),
        ("bateria", "12 V 4 Ah", "Honda Ecuador (2025)"), ("reten", "31x43x10.5", INV)]),
    ("raider125", "TVS", "Raider 125", r"\braider", "", [
        _428, ("dientes", "14/46", INV), ("huecos", "4", INV),
        ("llanta_del", "80/100-17", "TVS"), ("llanta_tras", "100/90-17", "TVS"),
        ("freno_del", "Disco 240 mm (pastillas)", "TVS"), ("freno_tras", "Tambor 130 mm (bandas)", "TVS"), ("bateria", "12 V 4 Ah", "TVS")]),
    ("mrx", "Victory", "MRX 125 / 150", r"\bmrx", "El arrastre 15/50 es de 2021 en adelante. La MRX 125 S TK trae 90/90-17 y 110/90-16.", [
        _428, ("dientes", "15/50", INV), ("huecos", "4", INV),
        ("llanta_del", "90/90-19", "galgo.com"), ("llanta_tras", "110/90-17", "galgo.com"),
        ("freno_del", "Disco (pastillas)", "galgo.com"), ("freno_tras", "Tambor 130 mm (MRX 125) · disco (MRX 150)", "galgo.com")]),
    ("cbf150", "Honda", "CBF 150", r"\bcbf ?150", "Falta confirmar los dientes de la corona y las llantas.", [
        ("dientes", "Piñón de 15; corona por confirmar", INV), ("bujia", "Champion RG4HC", INV), ("reten", "31x43x10.5", INV)]),
    ("discover125", "Bajaj", "Discover 125", r"\bdiscover ?125", "El kit 14/42 es para la ST: en las demás contar dientes.", [
        _428, ("dientes", "14/42", INV), ("reten", "30x42x11", INV)]),
]


def sembrar():
    """Carga las fichas iniciales la primera vez (no toca lo que ya corrigieron)."""
    if FichaMoto.query.first():
        return
    for i, (clave, marca, modelo, patron, nota, datos) in enumerate(FICHAS):
        f = FichaMoto(clave=clave, marca=marca, modelo=modelo, patron=patron, nota=nota or None, orden=i)
        f.datos = [FichaDato(campo=c, valor=v, fuente=s) for c, v, s in datos]
        db.session.add(f)
    db.session.commit()


def patron_de(modelo):
    """Palabras para reconocer una moto agregada a mano: «NS 200» → «ns 200» o «ns200»."""
    partes = re.findall(r"[a-z]+|\d+", normalizar(modelo))
    return r"\b" + " ?".join(partes) + r"\b" if partes else None


def plano(texto):
    """Sin tildes ni signos: «AX-4/SIGMA125» → «ax 4 sigma125»."""
    return re.sub(r"[^a-z0-9]+", " ", normalizar(texto)).strip()


def junto(texto):
    return re.sub(r"[^a-z0-9]", "", normalizar(texto))


def buscar_fichas(texto):
    """Por moto («gn 125») o por medida («14/42», «428», «2.75-18», «12n5l»)."""
    fichas = FichaMoto.query.options(joinedload(FichaMoto.datos)).order_by(FichaMoto.orden, FichaMoto.id).all()
    t = junto(texto)
    if not t:
        return [(f, []) for f in fichas]
    por_moto = [(f, []) for f in fichas if t in junto(f.marca + f.modelo) or (f.patron and re.search(f.patron, plano(texto)))]
    if por_moto:
        return por_moto
    out = []
    for f in fichas:
        hallados = [d for d in f.datos if t in [junto(x) for x in re.split(r"[·;(]", d.valor)] or (len(t) >= 4 and t in junto(d.valor))]
        if hallados:
            out.append((f, hallados))
    return out


def _medidas_llanta(ficha):
    out = {}
    for campo, lado in (("llanta_del", "Delantera"), ("llanta_tras", "Trasera")):
        d = ficha.dato(campo)
        m = _medida_de("llanta " + d.valor) if d else None
        if m:
            out.setdefault(m, []).append(lado)
    return out


def repuestos(ficha):
    """{grupo: [(producto, motivo)]}: por el nombre o las motos donde sirve; llantas y cadenas, por su medida."""
    patron = re.compile(ficha.patron) if ficha.patron else None
    llantas = _medidas_llanta(ficha)
    paso = ficha.dato("paso")
    paso = re.sub(r"\D", "", paso.valor) if paso else ""
    filas = (Producto.query.options(joinedload(Producto.categoria))
             .filter(Producto.activo.is_(True), db.or_(Producto.servicio.is_(False), Producto.servicio.is_(None)))
             .order_by(Producto.nombre).all())
    grupos = {}
    for p in filas:
        nombre = plano(p.nombre)
        grupo, motivo = (p.categoria.nombre if p.categoria else "Otros repuestos"), None
        medida = _medida_de(p.nombre)
        if medida:
            grupo = "Llantas"
            if medida in llantas:
                motivo = " y ".join(llantas[medida]).capitalize()
        elif paso and re.match(r"cadena\b", nombre) and re.search(rf"\b{paso}", nombre):
            grupo, motivo = "Cadenas", f"Paso {paso}"
        if not motivo and patron and not (medida and llantas):
            # cada texto aparte: que el final de uno no se junte con el comienzo del otro
            if any(patron.search(plano(x)) for x in [p.nombre, *re.split(r"[;,\n]", p.compatibilidad or ""), *p.lista_equivalencias]):
                motivo = "Por la moto"
        if motivo:
            grupos.setdefault(grupo, []).append((p, motivo))
    for g in grupos.values():   # primero lo que hay en el local
        g.sort(key=lambda x: (not (not x[0].virtual and (x[0].stock or 0) > 0), x[0].nombre))
    return dict(sorted(grupos.items()))
