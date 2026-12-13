"""
vehiculos.py
Módulo de vehículos (placas).

Responsabilidades:
- Alta individual y alta masiva de placas: normaliza a mayúsculas y
  valida el formato (regex) ANTES de tocar la base de datos. La capa de
  datos (database.py) se mantiene "tonta": solo persiste y valida
  duplicados/tipo_vehiculo, la regla de formato vive aquí.
- Baja manual de una placa: procesa la confirmación del modal de
  index.html y exige que quien confirma sea un Admin autenticado.
- Inventario con búsqueda y filtro por estado (todos/activo/baja).
- Carga masiva de placas (solo Admin).
- Consulta de una placa (ficha, solo lectura) e Historial de esa placa
  (reutiliza logs_auditoria) — abiertas a cualquier usuario autenticado.

REGLA INVIOLABLE (heredada de la versión original): ninguna baja de
placa se ejecuta automáticamente. El backend rechaza cualquier
solicitud de baja que no incluya el campo oculto `confirmar` con el
valor exacto "SI" (ese campo únicamente lo produce el modal, tras un
clic explícito del usuario en "Confirmar baja"), sin importar el rol.

REGLA DE SEGURIDAD (Etapa 1): quién da de alta o de baja una placa ya
NO se toma de un campo de formulario `usuario_id` (ese campo se
eliminó de los templates): se toma siempre de `usuario_actual`, resuelto
por `usuarios.requerir_autenticacion` / `usuarios.requerir_admin` a
partir de la sesión de servidor.
"""

import re
import threading
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

import database as db
import usuarios
from templates import templates

router = APIRouter()

# Mismo patrón que el atributo `pattern` del <input name="placa"> en
# index.html: letras, números y guiones, 5 a 10 caracteres. Repetirlo
# aquí evita que una petición que no pase por el navegador (curl, un
# bot, etc.) se salte la validación del formulario.
PATRON_PLACA = re.compile(r"^[A-Za-z0-9\-]{5,10}$")


def _avisar_si_ya_vista(placas: list, origen: str):
    """
    Prompt 6 punto 7: "Ya la viste" completo -- cuando entra a la lista
    una placa que la cámara ya vio antes (también en lecturas "sin
    novedad": nexcam_db.vistas_de busca en TODAS, sin filtrar por
    en_lista), se avisa por el mismo camino que ya usaba la carga masiva
    (evento retro.hits -> nexcam_telegram, formato único del punto 1,
    solo a chats de Admin). Reutilizada por la alta individual (web y
    Telegram); la carga masiva usa su propio guardar_cruce_lista_dia
    porque además deja la fila para la pestaña "Ya vistas" del panel.
    Nunca debe romper el alta en sí.
    """
    try:
        import nexcam_api
        import nexcam_db

        vistas = nexcam_db.vistas_de(placas)
        if vistas:
            nexcam_api.broadcast("retro.hits", {"origen": origen, "hits": list(vistas.values())})
    except Exception:
        pass


def normalizar_y_validar_placa(placa: str) -> str:
    """Pone la placa en mayúsculas y valida su formato. Lanza
    db.ValorInvalidoError si no cumple el patrón esperado."""
    placa = placa.strip().upper()
    if not PATRON_PLACA.match(placa):
        raise db.ValorInvalidoError(
            "El formato de la placa no es válido. Usa solo letras, números "
            "y guiones (5 a 10 caracteres)."
        )
    return placa


# ---------------------------------------------------------------------------
# Inventario
# ---------------------------------------------------------------------------

@router.get("/")
def index(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
    filtro: str = "todos",
    q: str = "",
    pagina: int = 1,
    grado: str = "",
    acreedor: str = "",
    mensaje: Optional[str] = None,
    tipo: str = "info",
):
    import acreedores
    import camara

    # Prompt 21c punto 3: acreedor (columna y filtro) SOLO para Admin.
    es_admin = usuario_actual.get("rol") == "Admin"
    acreedor = acreedor.strip() if es_admin else ""
    # "todos" no es un estado real de la tabla: solo activo/baja filtran en SQL.
    estado_filtro = filtro if filtro in db.ESTADOS_VEHICULO else None
    busqueda = q.strip() or None
    grado_filtro = int(grado) if grado in ("1", "2", "3") else None
    # Prompt 11 punto 3: de a 100 por página, con el total contado aparte en SQL.
    por_pagina = db.VEHICULOS_POR_PAGINA
    total = db.contar_vehiculos(query=busqueda, estado=estado_filtro, grado=grado_filtro, acreedor=acreedor or None)
    total_paginas = max((total + por_pagina - 1) // por_pagina, 1)
    pagina = min(max(pagina, 1), total_paginas)
    vehiculos = db.buscar_vehiculos(query=busqueda, estado=estado_filtro, grado=grado_filtro, acreedor=acreedor or None,
                                    limite=por_pagina, desplazamiento=(pagina - 1) * por_pagina)
    por_placa = acreedores.acreedor_por_placa([v["placa"] for v in vehiculos]) if es_admin else {}
    # Prompt 21c: grado de cada placa (a mano o por tiempo).
    for v in vehiculos:
        v["grado"] = camara.grado_efectivo(v["fecha_ingreso"], v.get("grado_asignado"))
        v["grado_origen"] = camara.origen_grado(v.get("grado_asignado"))
        if es_admin:
            v["acreedor"] = por_placa.get(v["placa"])

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "request": request,
            "vehiculos": vehiculos,
            "total_vehiculos": total,
            "pagina": pagina,
            "total_paginas": total_paginas,
            "desde_fila": (pagina - 1) * por_pagina + 1 if total else 0,
            "hasta_fila": (pagina - 1) * por_pagina + len(vehiculos),
            "filtro": filtro,
            "q": q,
            "grado": str(grado_filtro or ""),
            "acreedor": acreedor,
            "acreedores_opciones": acreedores.contar() if es_admin else [],
            "tipos_vehiculo": db.TIPOS_VEHICULO,
            "usuario_actual": usuario_actual,
            "mensaje": mensaje,
            "tipo_mensaje": tipo,
            "ruta_activa": "vehiculos",
        },
    )


# ---------------------------------------------------------------------------
# Consulta de placas (solo lectura) — Etapa 4
# ---------------------------------------------------------------------------

@router.get("/vehiculos/buscar-vivo")
def vehiculos_buscar_vivo(
    q: str = "",
    filtro: str = "todos",
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
):
    """
    Prompt 6c punto 2: filtro EN VIVO del Inventario -- JSON (no HTML),
    mismo criterio prefijo+contiene que /consulta/autocompletar, pero
    respetando el filtro Todos/Activos/Dados de baja ya elegido. El HTML
    de cada fila se reconstruye en el navegador (index.html) con el mismo
    formato de fecha que ya usa toda la web (templates.fecha_co).
    """
    import camara
    from templates import fecha_co

    estado_filtro = filtro if filtro in db.ESTADOS_VEHICULO else None
    coincidencias = db.buscar_vehiculos_vivo(q, estado=estado_filtro, limite=50)
    import acreedores

    es_admin = usuario_actual.get("rol") == "Admin"
    por_placa = acreedores.acreedor_por_placa([v["placa"] for v in coincidencias]) if es_admin else {}
    resultado = [
        {
            "placa": v["placa"],
            "tipo_vehiculo": v["tipo_vehiculo"],
            "estado": v["estado"],
            "vehiculo": ((v["marca"] or "") + " " + (v["linea"] or "")).strip().title() or None,
            "fecha_ingreso": fecha_co(v["fecha_ingreso"]),
            "fecha_baja": fecha_co(v["fecha_baja"]),
            "grado": camara.grado_efectivo(v["fecha_ingreso"], v.get("grado_asignado")),
            "grado_manual": camara.grado_asignado_valido(v.get("grado_asignado")) is not None,
            **({"acreedor": por_placa.get(v["placa"])} if es_admin else {}),
        }
        for v in coincidencias
    ]
    return {"coincidencias": resultado}


@router.get("/consulta")
def consulta_vista(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
    q: str = "",
    mensaje: Optional[str] = None,
    tipo: str = "info",
):
    buscado = bool(q.strip())
    placa_normalizada = q.strip().upper() if buscado else ""
    vehiculo = db.obtener_ficha_vehiculo(q) if buscado else None

    # FASE 6 (RGM/Judicial reales vía NEXORA-CONNECTOR): import perezoso
    # para no crear un ciclo de imports con rgm_cola/nexcam_api al cargar
    # el módulo.
    import rgm_cola

    snapshot_rgm = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "RGM") if buscado else None
    snapshot_judicial = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "JUDICIAL") if buscado else None
    return templates.TemplateResponse(
        request,
        "consulta.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "q": q,
            "buscado": buscado,
            "vehiculo": vehiculo,
            "ruta_activa": "consulta",
            "mensaje": mensaje,
            "tipo_mensaje": tipo,
            "snapshot_rgm": snapshot_rgm,
            "rgm_datos": _datos_rgm_para_ficha(snapshot_rgm),
            "snapshot_judicial": snapshot_judicial,
            "judicial_datos": _datos_judicial_para_vista(snapshot_judicial, snapshot_rgm),
            "cola_activa": db.listar_items_rgm_activos(),
            "ultimos_items_rgm": db.listar_ultimos_items_rgm(20),
            "trabajador_rgm_conectado": rgm_cola.trabajador_conectado(),
        },
    )


@router.get("/consulta/panel-derecho")
def consulta_panel_derecho(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
    q: str = "",
):
    """
    Prompt 8d punto 4: clic en una fila de la cola/Últimas 20 carga esa
    placa en la columna derecha SIN recargar la página -- este endpoint
    devuelve solo el fragmento de esa columna (mismo contexto que
    construye consulta_vista arriba, factorizado aquí para no duplicarlo).
    """
    buscado = bool(q.strip())
    placa_normalizada = q.strip().upper() if buscado else ""
    vehiculo = db.obtener_ficha_vehiculo(q) if buscado else None
    snapshot_rgm = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "RGM") if buscado else None
    snapshot_judicial = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "JUDICIAL") if buscado else None

    return templates.TemplateResponse(
        request,
        "_consulta_panel_derecho.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "q": q,
            "buscado": buscado,
            "vehiculo": vehiculo,
            "snapshot_rgm": snapshot_rgm,
            "rgm_datos": _datos_rgm_para_ficha(snapshot_rgm),
            "snapshot_judicial": snapshot_judicial,
            "judicial_datos": _datos_judicial_para_vista(snapshot_judicial, snapshot_rgm),
        },
    )


@router.get("/consulta/autocompletar")
def consulta_autocompletar(
    q: str = "",
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
):
    """
    Autocompletado de la pantalla de Consulta: devuelve JSON (no HTML) con
    las placas que coinciden con `q` (prefijo primero, luego "contiene"),
    buscando en la base real (sin crear ninguna tabla/base nueva, sin
    tocar RGM ni Judicial). Misma sesión de autenticación que el resto de
    la app -- sin mecanismo nuevo.
    """
    coincidencias = db.buscar_vehiculos_vivo(q, limite=50)
    return {"coincidencias": coincidencias}


# ---------------------------------------------------------------------------
# Historial de una placa (solo lectura) — Etapa 4
#
# Reutiliza logs_auditoria vía db.listar_logs_de_placa: NO es lo mismo que
# la Auditoría general (esa responde "¿qué pasó en el sistema?"; esto
# responde "¿qué pasó con ESTA placa?"), pero ambas leen la misma tabla,
# sin duplicar datos ni crear una tabla de historial separada.
# ---------------------------------------------------------------------------

@router.get("/historial/{placa}")
def historial_vista(
    request: Request,
    placa: str,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
):
    vehiculo = db.buscar_placa(placa)
    logs = db.listar_logs_de_placa(placa) if vehiculo else []

    return templates.TemplateResponse(
        request,
        "historial.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "placa_consultada": placa.strip().upper(),
            "vehiculo": vehiculo,
            "logs": logs,
            "ruta_activa": "historial",
        },
    )


@router.post("/vehiculos/alta")
def alta_vehiculo(
    placa: str = Form(...),
    tipo_vehiculo: str = Form(...),
    observaciones: str = Form(""),
    # Etapa 4.5: el alta individual queda restringida a Admin ("por ahora
    # NO conceder Alta individual al Operador", spec Etapa 4.5 §8). Antes
    # de esta etapa cualquier usuario autenticado podía registrar placas;
    # es un cambio de comportamiento deliberado, no un descuido.
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    observaciones = observaciones.strip() or None

    try:
        placa = normalizar_y_validar_placa(placa)
        db.insertar_placa(placa, tipo_vehiculo, usuario_actual["id"], observaciones)
        mensaje = f"La placa {placa} fue registrada correctamente."
        tipo = "exito"
        _avisar_si_ya_vista([placa], origen="panel")
    except db.PlacaDuplicadaError as e:
        mensaje, tipo = str(e), "error"
    except db.ValorInvalidoError as e:
        mensaje, tipo = str(e), "error"

    return usuarios.redirigir_con_mensaje("/", mensaje, tipo)


@router.post("/vehiculos/baja")
def dar_de_baja(
    placa: str = Form(...),
    observaciones: str = Form(""),
    motivo: str = Form(""),
    detalle: str = Form(""),
    confirmar: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    # Prompt 21b: el texto libre del formulario es el DETALLE de la baja
    # (antes pisaba observaciones, que es por qué la placa está en la lista).
    detalle = (detalle or observaciones).strip() or None

    # Prompt 6 punto 5: el botón "Dar de baja" ahora vive en la ficha del
    # vehículo (ya no en la fila de la tabla de Vehículos), así que tras
    # confirmar se vuelve a esa misma ficha, no al listado general.
    placa = placa.strip().upper()
    volver = f"/vehiculos/{placa}"

    if confirmar != "SI":
        # Nunca se ejecuta cambiar_estado_a_baja sin esta confirmación
        # explícita, ni siquiera para un Admin.
        mensaje = "Baja rechazada: no se recibió confirmación manual explícita."
        return usuarios.redirigir_con_mensaje(volver, mensaje, "error")

    try:
        if not motivo.strip():
            raise db.ValorInvalidoError("Elige el motivo de la baja.")
        db.cambiar_estado_a_baja(placa, usuario_actual["id"], motivo=motivo.strip(), detalle=detalle,
                                 origen="Ficha")
        mensaje = f"La placa {placa} fue dada de baja correctamente."
        tipo = "exito"
    except db.RegistroNoEncontradoError as e:
        mensaje, tipo = str(e), "error"
    except db.ValorInvalidoError as e:
        mensaje, tipo = str(e), "error"

    return usuarios.redirigir_con_mensaje(volver, mensaje, tipo)


# ---------------------------------------------------------------------------
# Carga masiva de placas (solo Admin)
# ---------------------------------------------------------------------------

@router.get("/vehiculos/carga-masiva")
def carga_masiva_vista(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    """Prompt 21: pantalla única de carga masiva ("limpieza de placas"),
    modo CARGAR. El modo BORRAR es GET /gestion-masiva/baja. Las rutas
    POST de abajo (texto "PLACA,tipo,obs" y subir-archivo) se conservan:
    las usan Telegram y los clientes que ya existían."""
    import gestion_masiva

    return gestion_masiva.vista_carga_unificada(request, usuario_actual, "cargar")


def _parsear_linea_carga_simple(linea: str) -> Optional[dict]:
    """
    Una línea de texto pegado (o de un archivo .txt subido, ver
    carga_archivos.py): "placa,tipo,observaciones", con tipo/observaciones
    opcionales ("tipo" por defecto "carro"). None si la línea está vacía o
    no trae nada reconocible como placa. No valida el FORMATO de la placa
    todavía (eso lo hace el llamador, con normalizar_y_validar_placa):
    separado así para poder reusar este mismo parseo desde carga_archivos.py
    sin duplicarlo.
    """
    linea = linea.strip()
    if not linea:
        return None
    partes = [p.strip() for p in linea.split(",")]
    placa_cruda = partes[0] if partes else ""
    if not placa_cruda:
        return None
    return {
        "placa_cruda": placa_cruda,
        "tipo_vehiculo": partes[1].lower() if len(partes) > 1 and partes[1] else "carro",
        "observaciones": partes[2] if len(partes) > 2 and partes[2] else None,
    }


def _avisar_ya_vistas_de_carga(placas: list) -> dict:
    """Integración NEXCAM (FASE 2/3): cruza esta carga con el historial de
    avistamientos de la cámara ("¿ya la vimos?"), lo guarda para la
    pestaña "Ya vistas" del panel y avisa por SSE/Telegram. Nunca debe
    romper la carga masiva en sí. Compartida por el texto pegado y la
    carga desde archivo (carga_archivos.py)."""
    try:
        import nexcam_api
        import nexcam_db

        if not placas:
            return {}
        cruce = nexcam_db.guardar_cruce_lista_dia(placas)
        if cruce["ya_vistas"]:
            nexcam_api.broadcast("retro.hits", {"origen": "panel", "hits": list(cruce["ya_vistas"].values())})
        return cruce["ya_vistas"]
    except Exception:
        return {}


def procesar_carga_masiva_texto(lineas: str, usuario_id: int) -> dict:
    """
    Lógica pura de la carga masiva (sin HTTP): usada por la ruta web de
    abajo, por el comando /cargar del bot de Telegram (nexcam_telegram.py,
    FASE 3) y, por la misma vía (db.aplicar_carga_masiva), por la carga
    desde archivo (carga_archivos.py) -- "la MISMA función de carga se usa
    en la web y en Telegram" (Prompt 3 bloque A). Devuelve {"insertadas",
    "actualizadas", "de_baja_no_tocadas", "invalidas", "ya_vistas"}.

    Prompt 3 bloque A: una placa que ya estaba activa se ACTUALIZA con lo
    que traiga esta carga (lo que no traiga se conserva), conservando su
    fecha de ingreso original -- antes (db.insertar_placas_masivo) una
    placa repetida no se tocaba nunca, ni siquiera si traía una
    observación nueva; ahora si ya está de baja tampoco se toca (ninguna
    reactivación es automática).
    """
    items = []
    formato_invalido = []

    for linea in lineas.splitlines():
        crudo = _parsear_linea_carga_simple(linea)
        if crudo is None:
            continue
        try:
            placa = normalizar_y_validar_placa(crudo["placa_cruda"])
        except db.ValorInvalidoError:
            formato_invalido.append(crudo["placa_cruda"].strip().upper())
            continue
        items.append({"placa": placa, "tipo_vehiculo": crudo["tipo_vehiculo"], "observaciones": crudo["observaciones"]})

    if items:
        resumen = db.aplicar_carga_masiva(items, usuario_id)
    else:
        resumen = {"insertadas": [], "actualizadas": [], "sin_cambios": [], "de_baja_no_tocadas": [], "invalidas": []}

    resumen["invalidas"] = resumen["invalidas"] + formato_invalido
    resumen["ya_vistas"] = _avisar_ya_vistas_de_carga([item["placa"] for item in items])
    return resumen


def _listar_con_limite(placas: list, limite: int = 30) -> str:
    """"A, B, C ... y N más" -- evita un mensaje enorme si alguien pega (o
    sube) miles de líneas de una vez; el conteo siempre es el real."""
    if len(placas) <= limite:
        return ", ".join(placas)
    return ", ".join(placas[:limite]) + f"… y {len(placas) - limite} más"


def _mensaje_resumen_carga(resumen: dict) -> str:
    partes = [f"{len(resumen['insertadas'])} insertada(s)"]
    if resumen.get("actualizadas"):
        partes.append(f"{len(resumen['actualizadas'])} actualizada(s): {_listar_con_limite(resumen['actualizadas'])}")
    if resumen.get("de_baja_no_tocadas"):
        partes.append(f"{len(resumen['de_baja_no_tocadas'])} de baja sin tocar: {_listar_con_limite(resumen['de_baja_no_tocadas'])}")
    if resumen["invalidas"]:
        partes.append(f"{len(resumen['invalidas'])} inválida(s): {_listar_con_limite(resumen['invalidas'])}")
    return "Carga masiva: " + " · ".join(partes)


@router.post("/vehiculos/carga-masiva")
def carga_masiva_procesar(
    lineas: str = Form(...),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    if not lineas.strip():
        return usuarios.redirigir_con_mensaje(
            "/vehiculos/carga-masiva",
            "No se encontró ninguna placa válida para procesar.",
            "error",
        )

    resumen = procesar_carga_masiva_texto(lineas, usuario_actual["id"])

    if not any(resumen[c] for c in ("insertadas", "actualizadas", "de_baja_no_tocadas", "invalidas")):
        return usuarios.redirigir_con_mensaje(
            "/vehiculos/carga-masiva",
            "No se encontró ninguna placa válida para procesar.",
            "error",
        )

    if resumen["insertadas"] and not resumen["de_baja_no_tocadas"] and not resumen["invalidas"]:
        tipo_mensaje = "exito"
    elif not resumen["insertadas"] and not resumen["actualizadas"]:
        tipo_mensaje = "error"
    else:
        tipo_mensaje = "info"

    return usuarios.redirigir_con_mensaje("/vehiculos/carga-masiva", _mensaje_resumen_carga(resumen), tipo_mensaje)


# ---------------------------------------------------------------------------
# Antes del Prompt 10 (bloque A del Prompt 3): "Subir archivo" (.txt, .csv,
# .xlsx y arrastrar y soltar) en Carga masiva -- usa la misma función de
# carga que el texto pegado (database.aplicar_carga_masiva), por bloques
# de TAMANO_LOTE_CARGA_ARCHIVO con una barra de avance. Un archivo real
# (CARGAR_base_consolidada.csv) trae más de 100.000 placas: se procesa en
# un hilo aparte (nunca bloquea la petición HTTP) y el navegador pregunta
# el avance con GET /vehiculos/carga-masiva/progreso/<job_id>.
#
# Los trabajos viven en memoria (_TRABAJOS_CARGA_ARCHIVO), no en la base:
# es una operación interactiva de Admin mientras mira la pantalla, no algo
# que deba sobrevivir un reinicio de NEXORA -- igual que rgm_cola guarda
# el "trabajador conectado" en memoria, no en disco.
# ---------------------------------------------------------------------------

_TRABAJOS_CARGA_ARCHIVO: dict = {}
_LOCK_TRABAJOS_CARGA_ARCHIVO = threading.Lock()


def _respaldar_antes_de_carga_archivo(nombre_archivo: str):
    """Regla de CLAUDE.md (y del propio bloque A: "con copia de seguridad
    de MasterPlacas.db antes"): un archivo puede traer cientos de miles de
    filas -- antes de tocar la base, una copia con marca de tiempo. Nunca
    debe impedir la carga si la copia falla (por ejemplo, disco lleno)."""
    try:
        from datetime import datetime

        marca = datetime.now().strftime("%Y%m%d-%H%M%S")
        # Prompt 27 A3: a respaldos/ y con la API de copia de SQLite (con
        # WAL, copiar el archivo podía dejar fuera lo más reciente).
        if db.respaldar_base(f"antes-carga-{marca}") is None and db.DB_PATH.exists():
            raise OSError("la copia no se pudo crear")
    except Exception as e:
        print(f'AVISO: no se pudo respaldar {db.DB_PATH.name} antes de cargar "{nombre_archivo}": {e}')


def _procesar_archivo_de_carga_en_segundo_plano(job_id: str, nombre_archivo: str, contenido: bytes, usuario_id: int):
    import carga_archivos

    try:
        leido = carga_archivos.leer_items_de_archivo(nombre_archivo, contenido)
    except Exception as e:
        with _LOCK_TRABAJOS_CARGA_ARCHIVO:
            _TRABAJOS_CARGA_ARCHIVO[job_id].update(estado="error", error=str(e))
        return

    items = leido["items"]
    with _LOCK_TRABAJOS_CARGA_ARCHIVO:
        _TRABAJOS_CARGA_ARCHIVO[job_id]["total"] = len(items)
    if items:
        _respaldar_antes_de_carga_archivo(nombre_archivo)

    acumulado = {"insertadas": [], "actualizadas": [], "sin_cambios": [], "de_baja_no_tocadas": [],
                 "invalidas": list(leido["invalidas"])}
    procesadas = 0
    for lote in carga_archivos.lotes(items, carga_archivos.TAMANO_LOTE_CARGA_ARCHIVO):
        # registrar_auditoria_individual=False: un archivo real trae
        # cientos de miles de filas -- un ALTA_PLACA por cada una
        # inundaría logs_auditoria; se deja un único resumen al final.
        parcial = db.aplicar_carga_masiva(lote, usuario_id, registrar_auditoria_individual=False)
        for clave in acumulado:
            acumulado[clave].extend(parcial[clave])
        procesadas += len(lote)
        with _LOCK_TRABAJOS_CARGA_ARCHIVO:
            _TRABAJOS_CARGA_ARCHIVO[job_id]["procesadas"] = procesadas

    db.registrar_log(
        usuario_id, "CARGA_MASIVA_ARCHIVO", None,
        f'Archivo "{nombre_archivo}": {len(acumulado["insertadas"])} insertadas, '
        f'{len(acumulado["actualizadas"])} actualizadas, {len(acumulado["de_baja_no_tocadas"])} de baja sin tocar, '
        f'{len(acumulado["invalidas"])} inválidas.',
    )

    ya_vistas = _avisar_ya_vistas_de_carga(acumulado["insertadas"])
    with _LOCK_TRABAJOS_CARGA_ARCHIVO:
        _TRABAJOS_CARGA_ARCHIVO[job_id].update(estado="listo", resumen={
            "insertadas": len(acumulado["insertadas"]), "actualizadas": len(acumulado["actualizadas"]),
            "sin_cambios": len(acumulado["sin_cambios"]), "de_baja_no_tocadas": len(acumulado["de_baja_no_tocadas"]),
            "invalidas": len(acumulado["invalidas"]), "ya_vistas": len(ya_vistas),
        })


@router.post("/vehiculos/carga-masiva/subir-archivo")
async def carga_masiva_subir_archivo(
    archivo: UploadFile = File(...),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    nombre = archivo.filename or ""
    extension = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    if extension not in carga_archivos.EXTENSIONES_ACEPTADAS:
        return JSONResponse(
            {"ok": False, "error": f'Formato de archivo no reconocido: ".{extension}". Usa .txt, .csv o .xlsx.'},
            status_code=400,
        )

    contenido = await archivo.read()
    job_id = uuid.uuid4().hex
    with _LOCK_TRABAJOS_CARGA_ARCHIVO:
        _TRABAJOS_CARGA_ARCHIVO[job_id] = {"total": 0, "procesadas": 0, "estado": "en_curso", "resumen": None, "error": None}

    hilo = threading.Thread(
        target=_procesar_archivo_de_carga_en_segundo_plano,
        args=(job_id, nombre, contenido, usuario_actual["id"]),
        daemon=True,
    )
    hilo.start()
    return {"ok": True, "job_id": job_id}


@router.get("/vehiculos/carga-masiva/progreso/{job_id}")
def carga_masiva_progreso(job_id: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    with _LOCK_TRABAJOS_CARGA_ARCHIVO:
        trabajo = _TRABAJOS_CARGA_ARCHIVO.get(job_id)
    if trabajo is None:
        return JSONResponse({"ok": False, "error": "Trabajo no encontrado."}, status_code=404)
    return {"ok": True, **trabajo}


# ---------------------------------------------------------------------------
# Ficha de Vehículos (FASE 7): consolida ficha + avistamientos de cámara +
# RGM/Judicial + auditoría de ESA placa. Registrada AL FINAL del archivo
# a propósito: "/vehiculos/{placa}" es una ruta comodín que, si se
# registrara antes de "/vehiculos/alta"/"baja"/"carga-masiva", las
# "atraparía" a ellas también (FastAPI empareja por orden de registro).
# ---------------------------------------------------------------------------

def _datos_rgm_para_ficha(snapshot_rgm: Optional[dict]) -> Optional[dict]:
    """
    Prompt 5 punto 3 + Prompt 6 punto 2: la caja "Datos RGM" ya NO repite
    el vehículo (eso ahora vive en el bloque principal, leído directo de
    `vehiculos` -- la misma tabla que el RGM sobrescribe): esta caja solo
    trae acreedor/deudor (sensibles, Etapa 5 §2/§37: la plantilla decide
    si mostrarlos según el rol) y el JSON crudo detrás de "Ver datos
    originales". Si el JSON no se puede leer (snapshot viejo/corrupto),
    devuelve None y la plantilla cae al texto crudo tal cual.
    """
    import json

    if not snapshot_rgm:
        return None
    try:
        crudo = json.loads(snapshot_rgm["datos"])
    except Exception:
        return None

    deudor = crudo.get("deudor_garante") or {}
    documento = " ".join(x for x in (deudor.get("tipo_identificacion"), deudor.get("numero_identificacion")) if x)
    return {
        "acreedor": (crudo.get("acreedor") or {}).get("razon_social"),
        "deudor_nombre": deudor.get("nombre"),
        "deudor_documento": documento or None,
        "deudor_ciudad": deudor.get("ciudad"),
        "crudo": snapshot_rgm["datos"],
    }


def _formatear_procesos_para_vista(procesos: list) -> list:
    """
    Prompt 8d punto 4: la web usa las MISMAS fechas dd/mm/aaaa y nombres
    con mayúscula inicial que Telegram (judicial_formato.py) -- se arma
    una copia de cada proceso con esos campos ya formateados para que
    _macros.html (judicial_tarjetas) no tenga que reimplementar el
    formato en Jinja. El orden/"coincide_acreedor" ya se decidió ANTES de
    llamar a esta función (judicial_directo.ordenar_y_marcar_procesos
    usa los nombres crudos para comparar).
    """
    import judicial_formato as jf

    formateados = []
    for p in procesos:
        q = dict(p)
        if p.get("despacho"):
            q["despacho"] = jf.normalizar_nombre_visible(p["despacho"])
        if p.get("departamento"):
            q["departamento"] = jf.normalizar_nombre_visible(p["departamento"])
        if p.get("fecha_radicacion"):
            q["fecha_radicacion"] = jf.formatear_fecha_corta(p["fecha_radicacion"])
        if p.get("fecha_ultima_actuacion"):
            q["fecha_ultima_actuacion"] = jf.formatear_fecha_corta(p["fecha_ultima_actuacion"])
        q["sujetos"] = [{"rol": s.get("rol"), "nombre": jf.normalizar_nombre_visible(s.get("nombre"))}
                        for s in (p.get("sujetos") or [])]
        formateados.append(q)
    return formateados


def _datos_judicial_para_vista(snapshot_judicial: Optional[dict], snapshot_rgm: Optional[dict]) -> Optional[dict]:
    """
    Prompt 8 punto 6: "Último resultado guardado"/ficha ya NO muestran el
    JSON crudo de Judicial -- tarjetas legibles (judicial_tarjetas en
    _macros.html), ordenadas y marcadas con judicial_directo.ordenar_y_marcar_procesos
    (financiera primero, según el acreedor del RGM de esa misma placa).
    Si el JSON no se puede leer, devuelve None y la plantilla cae al
    texto crudo tal cual.
    """
    import json

    import judicial_directo

    if not snapshot_judicial:
        return None
    try:
        crudo = json.loads(snapshot_judicial["datos"])
    except Exception:
        return None

    acreedor = None
    if snapshot_rgm:
        try:
            acreedor = (json.loads(snapshot_rgm["datos"]).get("acreedor") or {}).get("razon_social")
        except Exception:
            acreedor = None

    ordenados = judicial_directo.ordenar_y_marcar_procesos(crudo.get("procesos") or [], acreedor)
    return {
        "procesos": _formatear_procesos_para_vista(ordenados),
        "crudo": snapshot_judicial["datos"],
    }


@router.get("/vehiculos/{placa}")
def vehiculo_ficha_vista(
    request: Request,
    placa: str,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
    mensaje: Optional[str] = None,
    tipo: str = "info",
):
    import camara
    import nexcam_db

    placa_normalizada = placa.strip().upper()
    vehiculo = db.obtener_ficha_vehiculo(placa_normalizada)
    grado_placa = camara.grado_efectivo(vehiculo["fecha_ingreso"], vehiculo.get("grado_asignado")) if vehiculo else None
    grado_origen = camara.origen_grado(vehiculo.get("grado_asignado")) if vehiculo else None
    vistas = nexcam_db.vistas_de([placa_normalizada]).get(placa_normalizada)
    snapshot_rgm = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "RGM")
    snapshot_judicial = db.obtener_ultimo_snapshot_por_fuente(placa_normalizada, "JUDICIAL")

    return templates.TemplateResponse(
        request,
        "vehiculo_ficha.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "ruta_activa": "vehiculos",
            "placa": placa_normalizada,
            "vehiculo": vehiculo,
            "grado_placa": grado_placa,
            "grado_origen": grado_origen,
            "avistamientos": (vistas or {}).get("vistas", []),
            "snapshot_rgm": snapshot_rgm,
            "rgm_datos": _datos_rgm_para_ficha(snapshot_rgm),
            "snapshot_judicial": snapshot_judicial,
            "judicial_datos": _datos_judicial_para_vista(snapshot_judicial, snapshot_rgm),
            "logs": db.listar_logs_de_placa(placa_normalizada) if vehiculo else [],
            # Prompt 21b: quién/por qué de la baja y su historial.
            "baja": (db.detalle_de_bajas([placa_normalizada]).get(placa_normalizada)
                     if vehiculo and vehiculo["estado"] == "baja" else None),
            "historial_estado": db.listar_historial_estado(placa_normalizada) if vehiculo else [],
            "motivos_baja": db.MOTIVOS_BAJA,
            "mensaje": mensaje,
            "tipo_mensaje": tipo,
        },
    )
