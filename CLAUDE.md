# Moto Speed

App de gestión de un almacén de repuestos de moto: POS, caja, inventario, compras, cartera, nómina, preventa en ruta y tienda online. **Está en uso real todos los días**: un error afecta ventas y dinero. El detalle de cada módulo para el usuario está en `README.md`; léelo solo si hace falta.

## Tecnología
- Flask + SQLAlchemy + PostgreSQL (Supabase, session pooler). Plantillas Jinja y JavaScript sin framework ni compilación.
- Render, plan Free. **Subir a `main` publica en producción.**
- La base la comparten otras apps: todas las tablas de esta usan el prefijo `ts_`. Nunca tocar tablas sin ese prefijo.
- Pocas conexiones a la base: no subir `pool_size` ni agregar workers sin preguntar.
- **Cada consulta a la base es lenta** (ida y vuelta por internet): en los listados cargar las relaciones con `selectinload`, nunca consultar dentro de un ciclo. Los avisos del menú van en una sola consulta (`contexto()`). `/velocidad` (admin) mide cuánto tarda una consulta.

## Dónde está cada cosa
`app.py` tiene casi 8.000 líneas y `services.py` 3.500: **no leerlos completos**. Buscar y abrir solo el tramo necesario:
- Secciones: `grep -nE "^# [=-]{10,}" app.py`
- Una pantalla: `grep -n '@app.route("/compras' app.py`
- Reglas de negocio: `grep -n "^def " services.py`
- Tablas: `grep -n "^class " models.py`

| Archivo | Contenido |
|---|---|
| `app.py` | Rutas, permisos, filtros y arranque |
| `services.py` | Reglas que mueven inventario y dinero |
| `models.py` | Tablas, constantes, `config()`, `semilla()`, `migrar()` |
| `reportes.py` / `exportar.py` | Cálculos de reportes / Excel |
| `importador.py` | Carga masiva de repuestos (CSV, Excel) |
| `cotizacion_pdf.py` | Cruce de facturas PDF de proveedores |
| `inversion.py` / `socios.py` | Inversión, aportes y gastos fijos / reporte para socios |
| `medidas.py` | «Medidas por moto» (`/medidas`): fichas con fuente y «por confirmar», y repuestos que le sirven a cada moto. Las fichas iniciales solo se cargan una vez; después se corrigen en la pantalla |
| `nomina.py`, `crm.py`, `wompi.py`, `facturacion.py` | Nómina, recordatorios y promos, pagos en línea, control DIAN |

Pantallas en `templates/` (las que empiezan por `_` son fragmentos compartidos):
- POS: `pos.html`. Venta: `venta_detalle.html`, `venta_editar.html`.
- Caja completa (administrador): `caja.html`, `caja_mayor.html`, rutas `/caja` y `/caja-mayor`.
- «Mi caja», la sencilla del cajero: `caja_facil.html`, rutas `/mi-caja`, funciones `caja_facil*`. Se apaga para todos (configuración de caja) o por usuario (`Usuario.caja_facil`).
- Estilos: `static/style.css` (panel) y `static/tienda.css` (tienda). Sin conexión: `static/sw.js`.

**Catálogo rápido** (`catalogo/`): sitio estático en Render que publica la rama `catalogo`, armada por `.github/workflows/catalogo.yml` desde `/catalogo.json` (solo datos públicos: nunca costos ni existencias exactas). No editar la rama `catalogo` a mano. El buscador está en `static/buscar.js` (catálogo y POS sin conexión) y `buscador.py` (POS, Mi caja, preventa): cambiarlos juntos. Las llantas se buscan por una, dos o tres medidas (ancho/perfil-rin), leídas del nombre. `catalogo/imagen.js` arma la imagen de los resultados para enviar por WhatsApp (botón «Enviar como imagen»). `/` y `/tienda` sin parámetros redirigen al catálogo. El pedido llega a la tienda (`?pedido=1`) como `#agregar=id.variante.cantidad`. Si cambia qué muestra `tienda()`, revisar `datos_catalogo()`.

## Patrones del código
- Nombres, comentarios y textos en español.
- Las reglas van en `services.py`, no en la ruta. Si algo no cuadra, lanzan `ErrorNegocio`; **no hacen commit**.
- La ruta hace `db.session.commit()`, y ante `ErrorNegocio` hace `rollback()` y `errores_flash(e)` (o JSON con `ok=False, errores=[...]`).
- Permisos con `@requiere("cajero")`, `@requiere("bodega")`, etc. Admin y desarrollador siempre pasan. Ojo: si el nombre de la función contiene `editar`, `anular`, `quitar`, `devolver` u otra palabra de `RE_CORRECCION`, queda abierta para todos los usuarios.
- Todo POST lleva `csrf_token` (formulario) o el encabezado `X-CSRF-Token` (fetch).
- Fechas con `ahora()` (hora de Colombia), nunca `datetime.now()`. Leer números de formularios con `n()`. Mostrar con los filtros `pesos`, `cant`, `f` y `fh`.
- Consecutivos con `siguiente("sig_...")`.
- Las ventas del POS y de Mi caja mandan un `uid` para no registrarse dos veces: conservarlo.
- Los cambios que otros deben conocer avisan con `avisar_cambio()` o `AVISOS_CAMBIOS`.

## Reglas del negocio
**Inventario**
- El stock solo cambia dentro de `services.py`, normalmente con `entrada()` y `salida()`, que llevan el costo promedio ponderado. Todo cambio deja su línea en el kardex. No asignar `p.stock` desde una ruta.
- El costo de compra incluye IVA y fletes. El local no cobra IVA en las ventas.
- Un costo mal cargado lo corrige el administrador con `corregir_costo()` (ficha del repuesto): cambia el repuesto y las ventas que salieron con ese costo, sin mover stock ni plata.
- Bodega virtual (`virtual=True`): se vende sin tener unidades y queda «por surtir»; al comprarlo pasa al inventario real.
- Toma física (`/toma-fisica`): contar no mueve stock y solo lo cambian quien inició la toma y los usuarios que esa persona habilita; el administrador hace desde ahí el egreso (faltantes) y el ingreso (sobrantes), en documentos separados, con `ajustar_toma()`: ajusta solo la diferencia contra la existencia que había al contar. La leyenda celeste «Verificado toma física TF-0001» (`verificados_toma()`, `_toma.html`) sale si el último conteo cuadró o su diferencia ya se ajustó. El motivo de cada novedad (`TomaItem.motivo`) sale en el PDF y en el ajuste. Al agregar un repuesto de otra categoría a una toma por categoría, pregunta si se pasa a esa categoría. El lápiz ✏️ corrige ahí mismo el nombre del repuesto (la marca debe ir en el nombre). Conteo ciego (`TomaFisica.ciega`): mientras está abierta nadie ve el sistema (ni en pantalla, ni en el JSON de contar, ni en el PDF); solo sale «🔁 Volver a contar». El administrador lo ve con `?ver=1` (`_ve_sistema()`) para ajustar y terminar.
- Los pedidos web apartan stock; se descuenta al cobrarlos.

**Dinero**
- Todo dinero de la caja diaria pasa por `mov_caja()`; el de la caja mayor, por sus funciones de `services.py`. Sin caja abierta no se vende.
- Lo que entra por bancos (BOLD, transferencias) pasa directo a la caja mayor. Al cerrar, el efectivo que supera la base también.
- La mano de obra es del mecánico: se cobra con la venta, pero no es ingreso del negocio, y se le paga en efectivo. La comisión por transacción (cobro por BOLD) se descuenta de ese efectivo (`PagoMecanico.comision`): solo control, no mueve BOLD ni es gasto.
- Arriendo del mecánico y recepción de paquetes son ingresos extra, no ventas.

**Ventas**
- Sin cliente, la venta queda a nombre de VARIOS, y a VARIOS solo se le vende de contado.
- Crédito: 30 días por defecto. Contraentrega: aparece en Cartera, y el pago de la transportadora queda por verificar.
- Solo el administrador vende por debajo del costo.
- «Vender sin control» no toca inventario y lleva su propio cuadre.

**Edición**
- Todo debe poder editarlo cualquier usuario, aunque lo haya registrado otro.
- La fecha de un documento se cambia con `services.cambiar_fecha()` (botón 📅, `_fecha.html`): la plata se queda en su caja (`turno_id`) y el kardex no cambia.
- En una venta de arrastre se puede cambiar el repuesto. Su compra se conserva y sigue editable (el repuesto queda en el inventario); solo se anula si el usuario lo elige al editar.
- Editar o anular siempre revierte inventario, caja y caja mayor. No borrar registros de dinero: se marcan como anulados.

## Diseño
- «Mi caja» la usa una persona sin experiencia: una sola pantalla, pocas opciones y palabras sencillas. Medios: efectivo, BOLD, crédito y contraentrega.
- Consultar sin perder lo que se hace: `static/ventanas.js` abre otra pantalla en ventana aparte (botón ⧉ del menú, `<a data-ventana>`); en pantallas con `data-trabajo` o un formulario empezado, el menú abre aparte solo.
- Todo debe verse bien en celular. Usar las variables de color de `style.css` (negro, amarillo, rojo).

## Al hacer cambios
- Base de datos: columna nueva = agregarla al modelo; `migrar()` la crea al arrancar. `migrar()` no renombra, no borra ni cambia tipos: eso se consulta antes.
- No borrar datos, columnas ni tablas sin autorización del dueño.
- Si cambias una regla de venta o de caja, revisa las dos pantallas: la completa y Mi caja. En Mi caja revisa también el modo sin conexión.
- Claves solo en las variables de entorno de Render, nunca en el código.
- Probar antes de subir, con SQLite y **nunca con la base real**: `DATABASE_URL=sqlite:////tmp/prueba.db ADMIN_PASSWORD=prueba123 SECRET_KEY=x`, importar `app` y recorrer las pantallas tocadas con `app.test_client()`.
- Si cambia un módulo o una regla de esta guía, actualizarla. Mantenerla corta.
