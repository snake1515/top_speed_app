"""Arma el sitio estático del catálogo. Lo ejecuta GitHub (ver .github/workflows/catalogo.yml).

Uso: python catalogo/publicar.py CARPETA_ANTERIOR CARPETA_NUEVA
Pide a la app /catalogo.json (solo datos públicos) y las miniaturas; reutiliza las que ya estaban.
No necesita claves ni acceso a la base de datos."""
import json
import os
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timezone

APP = os.getenv("APP_URL", "https://top-speed-app.onrender.com").rstrip("/")
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pedir(url, intentos=1, espera=15):
    for i in range(intentos):
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                return r.headers.get_content_type(), r.read()
        except Exception as e:
            if i == intentos - 1:
                raise
            print(f"Esperando la app ({e})…", flush=True)
            time.sleep(espera)


def datos_app():
    for i in range(20):   # la app puede estar despertando o desplegando
        try:
            tipo, cuerpo = pedir(APP + "/catalogo.json")
            if tipo == "application/json":
                return json.loads(cuerpo)
        except Exception as e:
            print(f"Intento {i + 1}: {e}", flush=True)
        time.sleep(20)
    sys.exit("La app no respondió: se deja el catálogo como estaba.")


def main(antes, nueva):
    datos = datos_app()
    try:
        with open(os.path.join(antes, "catalogo.json"), encoding="utf-8") as f:
            previo = json.load(f)
    except (OSError, ValueError):
        previo = {}
    if datos.get("activa") and not datos["items"] and previo.get("items"):
        sys.exit("Llegaron 0 repuestos con la tienda abierta: no se publica.")

    shutil.rmtree(nueva, ignore_errors=True)
    os.makedirs(os.path.join(nueva, "img"))
    for nombre in ("index.html", "catalogo.css", "imagen.js", "catalogo.js", "sw.js", "manifest.webmanifest"):
        shutil.copy(os.path.join(RAIZ, "catalogo", nombre), nueva)
    for origen, destino in (("buscar.js", "buscar.js"), ("logo.webp", "logo.webp"), ("sin-foto.svg", "sin-foto.svg"), ("logo-192.png", "icono-192.png"),
                            ("logo-512.png", "icono-512.png"), ("maskable-512.png", "maskable-512.png"),
                            ("apple-touch-icon.png", "apple-touch-icon.png"), ("fonts/barlow-400.woff2", "barlow-400.woff2"),
                            ("fonts/barlow-600.woff2", "barlow-600.woff2"),
                            ("fonts/barlow-condensed-700.woff2", "barlow-condensed-700.woff2")):
        shutil.copy(os.path.join(RAIZ, "static", origen), os.path.join(nueva, destino))

    nuevas = fallas = 0
    for pid, v in sorted({(i["id"], i["img"]) for i in datos["items"] if i["img"]}):
        nombre = os.path.join("img", f"{int(pid)}-{int(v)}.jpg")
        vieja = os.path.join(antes, nombre)
        if os.path.exists(vieja):
            shutil.copy(vieja, os.path.join(nueva, nombre))
            continue
        try:
            tipo, cuerpo = pedir(f"{APP}/img/p/{int(pid)}?s=t&v={int(v)}", intentos=3, espera=5)
        except Exception as e:
            fallas += 1
            print(f"Sin foto {pid}: {e}")
            continue
        if tipo == "image/jpeg":
            with open(os.path.join(nueva, nombre), "wb") as f:
                f.write(cuerpo)
            nuevas += 1

    # la fecha solo cambia si cambiaron los datos (así no se publica por publicar)
    fecha = previo.pop("generado", None)
    datos["generado"] = fecha if fecha and previo == datos else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with open(os.path.join(nueva, "catalogo.json"), "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    print(f"{len(datos['items'])} repuestos · {nuevas} fotos nuevas · {fallas} sin bajar")


if __name__ == "__main__":
    main(*sys.argv[1:3])
