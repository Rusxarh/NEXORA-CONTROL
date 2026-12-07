"""
seguridad.py
Prompt 11 punto 2 (bloque B del Prompt 7, salvo publicar-nexora.ps1):
NEXORA está publicada en internet por un Cloudflare Tunnel
(https://panel.nexoracontroll.com -> http://localhost:8000). Este módulo
reúne lo necesario para eso:

- Configuración en .env (ignorado por git): NEXORA_ENTORNO (local|publico,
  por defecto "publico", lo más seguro) y NEXORA_URL_PUBLICA.
- ¿La petición llegó por HTTPS? ¿Viene de la propia PC / red de la oficina?
- Límite de intentos de login (web y app): 5 fallos por usuario o por IP en
  15 min -> bloqueo de 15 min y aviso 🔐 a los Admin por Telegram.
- MiddlewareSeguridad (ASGI puro, no toca el SSE): cabeceras de seguridad,
  tamaño máximo de subida y "Consulta solo se atiende en la PC de la
  oficina" para Consulta y la cola del Connector (/rgm/trabajador/*).

Cómo llega una petición por el túnel: cloudflared (en esta misma PC) se
conecta a 127.0.0.1:8000 y manda X-Forwarded-For / X-Forwarded-Proto con
la IP real y "https". main.py activa ProxyHeadersMiddleware confiando SOLO
en 127.0.0.1, así que request.client.host queda con la IP real del
visitante y request.url.scheme con "https". Además, toda petición por el
túnel trae Cf-Connecting-Ip / Cf-Ray: si viene esa cabecera, nunca se
considera local (aunque algo fallara con las cabeceras de proxy).
"""

import ipaddress
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

RAIZ = Path(__file__).parent
RUTA_ENV = RAIZ / ".env"


# ---------------------------------------------------------------------------
# Configuración (.env)
# ---------------------------------------------------------------------------

def cargar_env(ruta: Path = RUTA_ENV) -> dict:
    """Lee CLAVE=valor de .env (sin dependencias nuevas). Lo que ya esté en
    las variables de entorno del sistema manda sobre el archivo."""
    valores = {}
    if not ruta.is_file():
        return valores
    for linea in ruta.read_text(encoding="utf-8-sig").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        clave, valor = clave.strip(), valor.strip().strip('"').strip("'")
        valores[clave] = valor
        os.environ.setdefault(clave, valor)
    return valores


cargar_env()


def entorno() -> str:
    """'local' solo si .env lo dice explícitamente; cualquier otra cosa
    (incluida la ausencia de la variable) es 'publico'."""
    return "local" if (os.environ.get("NEXORA_ENTORNO") or "").strip().lower() == "local" else "publico"


def es_publico() -> bool:
    return entorno() == "publico"


def url_publica() -> Optional[str]:
    url = (os.environ.get("NEXORA_URL_PUBLICA") or "").strip().rstrip("/")
    return url or None


# ---------------------------------------------------------------------------
# Origen de la petición
# ---------------------------------------------------------------------------

def es_https(request) -> bool:
    return request.url.scheme == "https"


def _ip_es_local(host: Optional[str]) -> bool:
    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _viene_del_tunel(headers) -> bool:
    return bool(headers.get("cf-connecting-ip") or headers.get("cf-ray"))


def es_peticion_local(request) -> bool:
    """La propia PC (127.0.0.1) o la red de la oficina (192.168.x.x, 10.x...),
    y nunca algo que haya pasado por Cloudflare."""
    return _ip_es_local(request.client.host if request.client else None) and not _viene_del_tunel(request.headers)


def ip_cliente(request) -> str:
    return (request.client.host if request.client else None) or "desconocida"


# ---------------------------------------------------------------------------
# Límite de intentos de login
# ---------------------------------------------------------------------------

MAX_FALLOS = 5
VENTANA_SEGUNDOS = 15 * 60
BLOQUEO_SEGUNDOS = 15 * 60
MENSAJE_BLOQUEO = "Demasiados intentos fallidos. Espera 15 minutos e inténtalo de nuevo."


class LimiteIntentos:
    """
    En memoria (un solo proceso, igual que el resto de NEXORA). Decisión:
    no se guarda en la base -- un reinicio de NEXORA borra los contadores,
    pero un atacante desde internet no puede reiniciar el servidor, y así
    no hace falta otra migración. Claves: "usuario:<nombre>" e "ip:<ip>".
    `al_bloquear(usuario, ip)` se llama UNA vez cuando empieza un bloqueo.
    """

    def __init__(self, al_bloquear: Optional[Callable] = None, reloj: Callable = time.time):
        self._fallos = {}
        self._bloqueado_hasta = {}
        self._lock = threading.Lock()
        self.al_bloquear = al_bloquear
        self.reloj = reloj

    @staticmethod
    def _claves(usuario: str, ip: str) -> list:
        return [f"usuario:{(usuario or '').strip().lower()}", f"ip:{ip}"]

    def reiniciar(self):
        with self._lock:
            self._fallos.clear()
            self._bloqueado_hasta.clear()

    def segundos_bloqueado(self, usuario: str, ip: str) -> int:
        ahora = self.reloj()
        with self._lock:
            restante = max((self._bloqueado_hasta.get(k, 0) - ahora for k in self._claves(usuario, ip)), default=0)
        return int(restante) if restante > 0 else 0

    def registrar_fallo(self, usuario: str, ip: str) -> bool:
        """Devuelve True si este fallo empezó un bloqueo."""
        ahora = self.reloj()
        empezo = False
        with self._lock:
            for clave in self._claves(usuario, ip):
                recientes = [t for t in self._fallos.get(clave, []) if ahora - t < VENTANA_SEGUNDOS]
                recientes.append(ahora)
                self._fallos[clave] = recientes
                if len(recientes) >= MAX_FALLOS and self._bloqueado_hasta.get(clave, 0) <= ahora:
                    self._bloqueado_hasta[clave] = ahora + BLOQUEO_SEGUNDOS
                    self._fallos[clave] = []
                    empezo = True
        if empezo and self.al_bloquear:
            try:
                self.al_bloquear(usuario, ip)
            except Exception:
                pass
        return empezo

    def registrar_exito(self, usuario: str, ip: str):
        with self._lock:
            for clave in self._claves(usuario, ip):
                self._fallos.pop(clave, None)


def _avisar_bloqueo(usuario: str, ip: str):
    """El bot de Telegram escucha este evento y avisa a los Admin
    (nexcam_telegram._on_evento). Nunca viaja a /app/stream."""
    import nexcam_api

    nexcam_api.broadcast("seguridad.login_bloqueado", {"usuario": usuario, "ip": ip})


limite_login = LimiteIntentos(al_bloquear=_avisar_bloqueo)


# ---------------------------------------------------------------------------
# Middleware: cabeceras, tamaño de subida, Consulta solo en la PC
# ---------------------------------------------------------------------------

MB = 1024 * 1024
LIMITE_FOTOS = 5 * MB            # cada foto ya decodificada (nexcam_db.guardar_foto)
LIMITE_PDF = 20 * MB             # para los oficios en PDF (Prompt 3 bloque C, aún no existen)
LIMITE_ARCHIVOS_CARGA = 50 * MB  # .txt/.csv/.xlsx de carga, baja y reactivación masiva
LIMITE_GENERAL = 2 * MB

# Ruta (prefijo) -> tamaño máximo del cuerpo. La subida de avistamientos
# trae dos fotos en base64 (cada una <= 5 MB => ~6,7 MB en base64) + JSON.
LIMITES_POR_RUTA = (
    ("/api/detections/upload", 2 * LIMITE_FOTOS * 4 // 3 + MB),
    ("/vehiculos/carga-masiva", LIMITE_ARCHIVOS_CARGA),
    ("/gestion-masiva/baja", LIMITE_ARCHIVOS_CARGA),
    ("/gestion-masiva/reactivacion", LIMITE_ARCHIVOS_CARGA),
)

RUTAS_SOLO_PC = ("/consulta", "/rgm/trabajador/")
MENSAJE_SOLO_PC = "Consulta solo se atiende en la PC de la oficina"


def limite_para(ruta: str) -> int:
    for prefijo, limite in LIMITES_POR_RUTA:
        if ruta.startswith(prefijo):
            return limite
    return LIMITE_GENERAL


def es_ruta_solo_pc(ruta: str) -> bool:
    return ruta == "/consulta" or ruta.startswith("/consulta/") or ruta.startswith("/rgm/trabajador/")


class _CuerpoDemasiadoGrande(Exception):
    pass


_PAGINA_SOLO_PC = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>NEXORA</title>
<style>body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;
align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center;padding:1rem}
a{color:#93c5fd}</style></head><body><div><h1 style="font-size:1.3rem">🖥️ %s</h1>
<p>Ábrela en la PC donde corre NEXORA (con el Connector de Brave).</p>
<p><a href="/hoy">Volver a NEXORA</a></p></div></body></html>""" % MENSAJE_SOLO_PC


class MiddlewareSeguridad:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        from starlette.requests import Request

        request = Request(scope)
        ruta = scope.get("path", "")
        https = scope.get("scheme") == "https"

        if es_ruta_solo_pc(ruta) and not es_peticion_local(request):
            if ruta.startswith("/rgm/"):
                cuerpo = json.dumps({"detail": MENSAJE_SOLO_PC}, ensure_ascii=False).encode("utf-8")
                tipo = b"application/json"
            else:
                cuerpo = _PAGINA_SOLO_PC.encode("utf-8")
                tipo = b"text/html; charset=utf-8"
            return await self._responder(send, 403, cuerpo, tipo, https)

        limite = limite_para(ruta)
        largo = request.headers.get("content-length")
        if largo and largo.isdigit() and int(largo) > limite:
            return await self._demasiado_grande(send, limite, https)

        recibido = 0

        async def receive_con_limite():
            nonlocal recibido
            mensaje = await receive()
            if mensaje["type"] == "http.request":
                recibido += len(mensaje.get("body", b""))
                if recibido > limite:
                    raise _CuerpoDemasiadoGrande()
            return mensaje

        respuesta_empezada = False

        async def send_con_cabeceras(mensaje):
            nonlocal respuesta_empezada
            if mensaje["type"] == "http.response.start":
                respuesta_empezada = True
                cabeceras = list(mensaje.get("headers", []))
                cabeceras += self._cabeceras_seguridad(https)
                mensaje = {**mensaje, "headers": cabeceras}
            await send(mensaje)

        try:
            await self.app(scope, receive_con_limite, send_con_cabeceras)
        except _CuerpoDemasiadoGrande:
            if not respuesta_empezada:
                await self._demasiado_grande(send, limite, https)

    @staticmethod
    def _cabeceras_seguridad(https: bool) -> list:
        cabeceras = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"same-origin"),
        ]
        if https:
            cabeceras.append((b"strict-transport-security", b"max-age=31536000"))
        return cabeceras

    async def _responder(self, send, estado: int, cuerpo: bytes, tipo: bytes, https: bool):
        await send({
            "type": "http.response.start",
            "status": estado,
            "headers": [(b"content-type", tipo), (b"content-length", str(len(cuerpo)).encode())]
                       + self._cabeceras_seguridad(https),
        })
        await send({"type": "http.response.body", "body": cuerpo})

    async def _demasiado_grande(self, send, limite: int, https: bool):
        mensaje = f"El archivo es demasiado grande (máximo {limite // MB} MB)."
        cuerpo = json.dumps({"code": "TOO_LARGE", "message": mensaje, "detail": mensaje},
                            ensure_ascii=False).encode("utf-8")
        await self._responder(send, 413, cuerpo, b"application/json", https)
