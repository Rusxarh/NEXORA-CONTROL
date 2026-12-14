"""
nexcam_api.py
Router de la API que consume la app NEXCAM (Android) — FASE 1.

Contrato HTTP reproducido EXACTAMENTE desde NEXCAM/mock-api/server.js
(rutas, nombres de campos JSON, códigos HTTP y códigos de error), para que
el APK ya instalado funcione sin recompilar contra este servidor. La
lógica de negocio real vive en nexcam_db.py; este archivo solo traduce
HTTP <-> nexcam_db, igual que vehiculos.py hace con database.py.

Autenticación propia por Bearer token + X-Device-UUID, INDEPENDIENTE de
usuarios.requerir_autenticacion (sesión por cookie, exclusiva del dashboard
web para Admin): un Operador puede autenticarse aquí aunque
requerir_autenticacion lo bloquee en la web (Etapa 4.6).
"""

import asyncio
import gzip
import json
import queue
import threading
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

import camara
import database as db
import nexcam_db
import seguridad
import usuarios

router = APIRouter()

# ---------------------------------------------------------------------------
# SSE: suscriptores en memoria (un solo proceso Uvicorn; igual límite que el
# resto de NEXORA, que tampoco tiene workers múltiples).
# ---------------------------------------------------------------------------

_suscriptores_sse: list = []

# Otros suscriptores de eventos, además de SSE (el bot de Telegram, FASE 3):
# funciones síncronas fn(evento, payload). Igual patrón que `oyentes` en
# mock-api/server.js. Una excepción de un oyente nunca debe romper la
# petición HTTP que disparó el evento.
_oyentes: list = []

# Prueba real con el teléfono: /api/detections/upload (y operator/status,
# camera/state) son rutas async, pero Telegram se llamaba con urllib
# (bloqueante) EN EL MISMO HILO del event loop -- cada sendPhoto/
# editMessage (segundos, red externa) congelaba TODO el servidor: la app
# esperaba los 12 s de su propio timeout, los latidos de otros teléfonos
# no entraban ("Sin conexión") y sus reintentos duplicaban avistamientos.
#
# broadcast() ya NO llama a los oyentes en el hilo de la petición: los
# encola en _cola_oyentes y un único hilo trabajador (FIFO, por eso
# "en orden") los reparte aparte. Las puestas en las colas SSE (asyncio.Queue)
# SÍ se quedan aquí mismo, síncronas: son locales, nunca bloquean, y
# asyncio.Queue no es thread-safe para llamarla desde otro hilo.
_cola_oyentes: "queue.Queue" = queue.Queue()
_hilo_oyentes: Optional[threading.Thread] = None
_hilo_oyentes_lock = threading.Lock()

# Prompt 6 punto 4 + Prompt 6b punto 4: estos eventos tienen su PROPIA
# cola y su PROPIO hilo -- Gabriel notaba demora al prender/apagar la
# cámara ("camera.started"/"camera.stopped") y al recibir "🗂️ Ya la
# viste" ("retro.hits", que antes se mandaba al dar de alta la placa pero
# quedaba detrás de lo que ya hubiera en curso en el FIFO general: una
# alerta con foto a varios chats, un RGM, etc.). Nunca comparten cola con
# detection.hit/rgm.resultado/etc.
EVENTOS_ALTA_PRIORIDAD = {"camera.started", "camera.stopped", "retro.hits"}
_cola_oyentes_prioritaria: "queue.Queue" = queue.Queue()
_hilo_oyentes_prioritario: Optional[threading.Thread] = None
_hilo_oyentes_prioritario_lock = threading.Lock()


def _repartir_a_oyentes():
    while True:
        evento, payload = _cola_oyentes.get()
        for fn in list(_oyentes):
            try:
                fn(evento, payload)
            except Exception:
                pass


def _repartir_a_oyentes_prioritario():
    while True:
        evento, payload = _cola_oyentes_prioritaria.get()
        for fn in list(_oyentes):
            try:
                fn(evento, payload)
            except Exception:
                pass


def _asegurar_hilo_oyentes():
    global _hilo_oyentes
    if _hilo_oyentes is not None and _hilo_oyentes.is_alive():
        return
    with _hilo_oyentes_lock:
        if _hilo_oyentes is not None and _hilo_oyentes.is_alive():
            return
        _hilo_oyentes = threading.Thread(target=_repartir_a_oyentes, daemon=True, name="nexcam-oyentes")
        _hilo_oyentes.start()


def _asegurar_hilo_oyentes_prioritario():
    global _hilo_oyentes_prioritario
    if _hilo_oyentes_prioritario is not None and _hilo_oyentes_prioritario.is_alive():
        return
    with _hilo_oyentes_prioritario_lock:
        if _hilo_oyentes_prioritario is not None and _hilo_oyentes_prioritario.is_alive():
            return
        _hilo_oyentes_prioritario = threading.Thread(
            target=_repartir_a_oyentes_prioritario, daemon=True, name="nexcam-oyentes-prioritario")
        _hilo_oyentes_prioritario.start()


def suscribir(fn):
    _oyentes.append(fn)
    _asegurar_hilo_oyentes()
    _asegurar_hilo_oyentes_prioritario()


# Prompt 11 punto 2: /app/stream no exige sesión (la app 0.6.0 abre el
# EventSource sin cabeceras) y está publicada en internet por el túnel.
# Antes repetía TODOS los eventos -- incluido rgm.resultado con deudor,
# documento, acreedor y procesos. Ahora solo lleva los tres avisos que la
# app escucha (services/realtime.js), y solo con el device_uuid. El resto
# sigue yendo por /rgm/stream, detrás de sesión de Admin.
EVENTOS_APP = {"device.authorized", "device.revoked", "plates.updated"}
_suscriptores_app: list = []


def _mensaje_para_app(evento: str, payload: dict) -> str:
    minimo = {"device_uuid": payload.get("device_uuid")} if evento.startswith("device.") else {}
    return f"event: {evento}\ndata: {json.dumps(minimo, ensure_ascii=False)}\n\n"


def broadcast(evento: str, payload: dict):
    mensaje = f"event: {evento}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    for cola in list(_suscriptores_sse):
        try:
            cola.put_nowait(mensaje)
        except asyncio.QueueFull:
            pass
    if evento in EVENTOS_APP:
        mensaje_app = _mensaje_para_app(evento, payload)
        for cola in list(_suscriptores_app):
            try:
                cola.put_nowait(mensaje_app)
            except asyncio.QueueFull:
                pass
    if _oyentes:
        if evento in EVENTOS_ALTA_PRIORIDAD:
            _asegurar_hilo_oyentes_prioritario()
            _cola_oyentes_prioritaria.put((evento, payload))
        else:
            _asegurar_hilo_oyentes()
            _cola_oyentes.put((evento, payload))


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

async def _cuerpo(request: Request) -> dict:
    """Igual que readBody en server.js: JSON inválido o vacío -> {}."""
    try:
        datos = await request.json()
        return datos if isinstance(datos, dict) else {}
    except Exception:
        return {}


def _error_json(exc: nexcam_db.ErrorNexcamAPI):
    raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})


def _autenticar(authorization: Optional[str], x_device_uuid: Optional[str]) -> dict:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    try:
        return nexcam_db.autenticar(token, x_device_uuid)
    except nexcam_db.ErrorNexcamAPI as e:
        _error_json(e)


def nexcam_auth(
    authorization: Optional[str] = Header(None),
    x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID"),
) -> dict:
    """Dependency de FastAPI para las rutas que exigen sesión de la app."""
    return _autenticar(authorization, x_device_uuid)


# ---------------------------------------------------------------------------
# Dispositivo
# ---------------------------------------------------------------------------

@router.post("/api/device/register")
async def device_register(request: Request):
    b = await _cuerpo(request)
    uuid = str(b.get("device_uuid") or "")[:64]
    if not uuid:
        raise HTTPException(status_code=422, detail={"message": "device_uuid requerido"})
    dispositivo, es_nuevo = nexcam_db.registrar_dispositivo(
        uuid,
        android_id=b.get("androidId"),
        brand=b.get("brand"),
        model=b.get("model"),
        os_version=b.get("osVersion"),
        app_version=b.get("appVersion"),
    )
    if es_nuevo:
        broadcast("device.new", dispositivo)
    return {"device_uuid": uuid, "authorized": bool(dispositivo["authorized"])}


@router.get("/api/device/status")
def device_status(device_uuid: str = ""):
    dispositivo = nexcam_db.obtener_dispositivo(device_uuid)
    return {
        "authorized": bool(dispositivo and dispositivo["authorized"]),
        "revoked": bool(dispositivo and dispositivo["revoked"]),
    }


# ---------------------------------------------------------------------------
# Autenticación de la app
# ---------------------------------------------------------------------------

@router.post("/api/auth/login")
async def auth_login(request: Request, x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    b = await _cuerpo(request)
    device_uuid = b.get("device_uuid") or x_device_uuid
    username = str(b.get("username") or "")
    ip = seguridad.ip_cliente(request)
    # Prompt 11 punto 2: el mismo límite que el login web (cuentan juntos).
    if seguridad.limite_login.segundos_bloqueado(username, ip):
        raise HTTPException(status_code=429, detail={"code": "TOO_MANY_ATTEMPTS",
                                                     "message": seguridad.MENSAJE_BLOQUEO})
    try:
        resultado = nexcam_db.iniciar_sesion(username, b.get("password") or "", device_uuid)
    except nexcam_db.ErrorNexcamAPI as e:
        if e.code == "BAD_CREDENTIALS":
            seguridad.limite_login.registrar_fallo(username, ip)
        _error_json(e)
    seguridad.limite_login.registrar_exito(username, ip)
    return {
        "token": resultado["token"],
        "expiresAt": resultado["expires_at"],
        "user": resultado["user"],
    }


@router.post("/api/auth/logout")
def auth_logout(authorization: Optional[str] = Header(None),
                 x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    sesion = _autenticar(authorization, x_device_uuid)
    nexcam_db.cerrar_sesion(sesion["token_hash"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# Placas (lectura para la app)
# ---------------------------------------------------------------------------

MAX_PLACAS_POR_PAGINA = 20_000


def _json_comprimido(request: Request, cuerpo: dict) -> Response:
    """
    Prompt 11 punto 1: /api/plates completa son ~17,8 MB de JSON con
    108.700 placas (0,7 MB en gzip). La app NO necesita cambios: Android
    (OkHttp, debajo del fetch de React Native) ya manda
    "Accept-Encoding: gzip" y descomprime solo. Se comprime aquí, en esta
    ruta, y no con un middleware global, para no tocar SSE (/app/stream,
    /rgm/stream) ni el resto de la web. Nivel 5: casi el mismo tamaño que
    9 y bastante más rápido con respuestas grandes.
    """
    datos = json.dumps(cuerpo, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(datos) > 1024 and "gzip" in (request.headers.get("accept-encoding") or "").lower():
        return Response(gzip.compress(datos, 5), media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(datos, media_type="application/json", headers={"Vary": "Accept-Encoding"})


@router.get("/api/plates")
def api_plates(request: Request, since: int = 0, limit: int = 0, after: str = "",
               authorization: Optional[str] = Header(None),
               x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    """
    Contrato de siempre ({plates, serverTime, full}) más páginas OPCIONALES
    (Prompt 11 punto 1): con ?limit=N (máx. MAX_PLACAS_POR_PAGINA) devuelve
    N placas ordenadas por placa y "next" (la última placa, para pedir la
    siguiente con ?after=, o null si ya no hay más) y, solo en la primera
    página (sin ?after), "total" de placas de toda la sincronización
    (para "Sincronizando N de M" en la app 0.6.1). Sin ?limit todo sigue
    igual que antes (la app 0.6.0 no pide páginas). Al paginar, el
    teléfono debe guardar como `since` el serverTime de la PRIMERA página.

    serverTime se toma ANTES de consultar: una placa que cambie mientras se
    arma la respuesta queda con actualizado_en >= serverTime y entra en la
    siguiente sincronización (antes se tomaba después y podía perderse).
    """
    sesion = _autenticar(authorization, x_device_uuid)
    usuario = db.obtener_usuario_por_id(sesion["usuario_id"])
    server_time = _ahora_ms()
    limite = min(max(limit, 0), MAX_PLACAS_POR_PAGINA) or None
    if since:
        plates = nexcam_db.placas_cambiadas_desde(since, usuario, limite, after or None)
    else:
        plates = nexcam_db.placas_activas_para_app(usuario, limite, after or None)
    cuerpo = {"plates": plates, "serverTime": server_time, "full": not since}
    if limite:
        cuerpo["next"] = plates[-1]["placa"] if len(plates) == limite else None
        if not after:
            # App 0.6.1: "Sincronizando N de M". Solo en la primera página
            # (un COUNT con índice); las siguientes no lo repiten.
            cuerpo["total"] = (len(plates) if cuerpo["next"] is None
                               else nexcam_db.contar_placas_para_app(since, usuario))
    return _json_comprimido(request, cuerpo)


def _ahora_ms() -> int:
    import time

    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Avistamientos
# ---------------------------------------------------------------------------

@router.post("/api/detections/upload")
async def detections_upload(request: Request, authorization: Optional[str] = Header(None),
                             x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    sesion = _autenticar(authorization, x_device_uuid)
    b = await _cuerpo(request)
    try:
        det = nexcam_db.registrar_avistamiento(
            sesion, b.get("placa"), b.get("leida"), b.get("matchType"), b.get("confidence"),
            b.get("sharpness"), b.get("frames"), b.get("source"), b.get("lat"), b.get("lng"),
            b.get("ts"), b.get("snapshot_b64"), b.get("vehicle_b64"),
            foto=nexcam_db.datos_de_foto(b), correccion=nexcam_db.datos_de_correccion(b),
        )
    except nexcam_db.ErrorNexcamAPI as e:
        _error_json(e)

    ya_existia = det.pop("_ya_existia", False)
    corregida = det.pop("_corregida", False)
    estaba_en_lista = det.pop("_estaba_en_lista", False)
    # Prompt 30: una corrección (`reemplaza`) cambia la fila que ya existía. Se avisa (Telegram,
    # RGM) solo si la placa corregida ENTRÓ a la lista; si ya lo estaba, ese aviso ya salió.
    avisar = not ya_existia and (not corregida or (bool(det["en_lista"]) and not estaba_en_lista))
    if avisar:
        # Actividad CAMARA: máximo una vez cada 10 min por usuario (regla
        # pedida para esta integración; camara.registrar_actividad_camara no
        # tiene ese límite por sí sola, así que se aplica aquí, sin
        # modificar camara.py).
        _registrar_actividad_camara_throttled(sesion["usuario_id"])

        # mock-api/server.js agrega `device` ("marca modelo") a cada
        # avistamiento transmitido; nexcam_avistamientos no guarda ese
        # texto, así que se arma aquí solo para el evento (el bot de
        # Telegram lo usa en la cámara en vivo -- sin esto, siempre
        # mostraba el "Teléfono" genérico).
        # NEXCAM 0.6.3.1: el teléfono dice si fue ALARMA (exacta y ≥ 95 %) o
        # POSIBLE COINCIDENCIA (sin sonido). No se guarda: solo decide cómo
        # avisa el bot (la posible va solo a Admin y en silencio). Teléfonos
        # viejos no lo mandan: se sigue como antes.
        alerta = b.get("alerta") if b.get("alerta") in ("alarma", "posible") else None
        broadcast("detection.hit", {**det, "device": nexcam_db.descripcion_dispositivo(sesion["device_uuid"]),
                                    "alerta": alerta, "porque": b.get("porque") if alerta == "posible" else None})

        # RGM automático (FASE 6): SOLO coincidencia exacta de una placa que
        # está en lista en este momento. Una "posible coincidencia" (gemelo
        # O/Q/D) o una lectura sin coincidencia nunca encolan nada -- evita
        # cientos de consultas al portal real por lecturas erróneas del OCR.
        # Va DESPUÉS de "detection.hit" a propósito: el bot de Telegram debe
        # guardar a qué mensaje responder (_mensajes_por_avistamiento) antes
        # de que exista la más mínima posibilidad de un rgm.resultado.
        if det["en_lista"] and det.get("match_type") != "probable":
            try:
                import rgm_cola

                rgm_cola.solicitar_consulta(det["placa"], "RGM", "camara", sesion["usuario_id"], avistamiento_id=det["id"])
            except Exception:
                pass

    return {"ok": True, "id": det["id"], "enLista": bool(det["en_lista"]), "motivo": det["motivo"], "corregida": corregida}


_VENTANA_ACTIVIDAD_CAMARA_SEGUNDOS = 10 * 60


def _registrar_actividad_camara_throttled(usuario_id: int):
    from datetime import datetime

    usuario = db.obtener_usuario_por_id(usuario_id)
    if usuario is None or usuario["rol"] != "Operador":
        return
    ultima = usuario.get("ultima_actividad_camara")
    if ultima:
        transcurrido = (datetime.now() - datetime.strptime(str(ultima)[:19], "%Y-%m-%d %H:%M:%S")).total_seconds()
        if transcurrido < _VENTANA_ACTIVIDAD_CAMARA_SEGUNDOS:
            return
    camara.registrar_actividad_camara(usuario_id)


@router.post("/api/operator/status")
async def operator_status(request: Request, authorization: Optional[str] = Header(None),
                           x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    sesion = _autenticar(authorization, x_device_uuid)
    b = await _cuerpo(request)
    pending = b.get("pending") or 0
    nexcam_db.marcar_pendientes(sesion["device_uuid"], pending)
    # App 0.6.2: datos técnicos de la cámara (modelo, perfil, resolución,
    # lecturas/s, ms por cuadro). Validados con lista blanca; nada personal.
    if b.get("camara") is not None:
        nexcam_db.guardar_datos_camara(sesion["device_uuid"], b.get("camara"))
    broadcast("connectivity", {"device_uuid": sesion["device_uuid"], "online": True, "pending": pending})
    return {"ok": True, "serverTime": _ahora_ms()}


@router.post("/api/camera/state")
async def camera_state(request: Request, authorization: Optional[str] = Header(None),
                        x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    sesion = _autenticar(authorization, x_device_uuid)
    b = await _cuerpo(request)
    payload = {
        "device_uuid": sesion["device_uuid"],
        "operador": sesion["nombre"],
        "ts": _ahora_ms(),
        "device": nexcam_db.descripcion_dispositivo(sesion["device_uuid"]),
    }
    broadcast("camera.started" if b.get("activa") else "camera.stopped", payload)
    if b.get("activa"):
        _registrar_actividad_camara_throttled(sesion["usuario_id"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# Aprendizaje del OCR
# ---------------------------------------------------------------------------

@router.post("/api/ocr/feedback")
async def ocr_feedback(request: Request, authorization: Optional[str] = Header(None),
                        x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    sesion = _autenticar(authorization, x_device_uuid)
    b = await _cuerpo(request)
    items = b.get("items") if isinstance(b.get("items"), list) else []
    resultado = nexcam_db.registrar_feedback_ocr(items[:200], sesion["nombre"], sesion["device_uuid"])
    if resultado["aprendidas"]:
        broadcast("ocr.learned", {"aprendidas": resultado["aprendidas"]})
    return {"ok": True, **resultado}


@router.get("/api/ocr/confusions")
def ocr_confusions(authorization: Optional[str] = Header(None),
                    x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID")):
    _autenticar(authorization, x_device_uuid)
    return {"confusions": nexcam_db.listar_confusiones()}


# ---------------------------------------------------------------------------
# Stream en vivo (SSE)
# ---------------------------------------------------------------------------

def respuesta_sse(suscriptores: Optional[list] = None) -> StreamingResponse:
    """Prompt 8 punto 5: extraído para que rgm_web.py también pueda
    ofrecer un stream SSE (para la página Consulta/ficha, detrás de
    sesión de Admin) sin duplicar el mecanismo de suscripción -- mismo
    broadcast() de siempre, un consumidor más. `suscriptores`: a qué
    lista se suma (por defecto la completa, _suscriptores_sse; /app/stream
    usa _suscriptores_app, que solo recibe EVENTOS_APP)."""
    lista = _suscriptores_sse if suscriptores is None else suscriptores
    cola: asyncio.Queue = asyncio.Queue(maxsize=200)
    lista.append(cola)

    async def generador():
        yield 'event: connected\ndata: {"ok": true}\n\n'
        try:
            while True:
                mensaje = await cola.get()
                yield mensaje
        except asyncio.CancelledError:
            pass
        finally:
            if cola in lista:
                lista.remove(cola)

    return StreamingResponse(
        generador(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@router.get("/app/stream")
async def app_stream():
    return respuesta_sse(_suscriptores_app)


# ---------------------------------------------------------------------------
# Fotos: solo Admin con sesión WEB (cookie), nunca con el Bearer de la app.
# ---------------------------------------------------------------------------

@router.get("/fotos/{fecha}/{archivo}")
def servir_foto(fecha: str, archivo: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    ruta = nexcam_db.ruta_foto_segura(f"/fotos/{fecha}/{archivo}")
    if ruta is None:
        raise HTTPException(status_code=404, detail={"message": "La foto ya no existe (se borran pasados los días configurados)."})
    return FileResponse(ruta, media_type="image/jpeg")


# ---------------------------------------------------------------------------
# Descarga de la app (enlace temporal de 24 h cuando el APK pesa más de lo
# que Telegram deja enviar). Token-gated, sin Bearer ni cookie: el teléfono
# lo abre directo desde el navegador, antes incluso de tener la app.
# ---------------------------------------------------------------------------

@router.get("/app/nexcam.apk")
def descargar_apk(k: str = ""):
    import nexcam_telegram

    if not nexcam_telegram.enlace_apk_temporal_vigente(k):
        raise HTTPException(status_code=403, detail={"message": "Enlace vencido. Pide la app otra vez al bot de Telegram."})
    ruta = nexcam_telegram.ruta_apk()
    if not ruta.is_file():
        raise HTTPException(status_code=404, detail={"message": "No hay app compilada en la PC."})
    return FileResponse(ruta, media_type="application/vnd.android.package-archive", filename="NEXCAM.apk")
