"""
main.py
Dashboard Web Admin para Master_Placas.

Punto de entrada de la aplicación FastAPI. Este archivo NO contiene
lógica de negocio: inicializa la base de datos, une los routers de
cada módulo de dominio (usuarios, vehiculos, auditoria) mediante
FastAPI APIRouter, y registra los exception_handler globales que
traducen los fallos de autenticación/autorización en redirects.

La única ruta que vive directamente aquí es /dashboard, porque combina
datos de los tres módulos a la vez (vehículos, usuarios y logs) y no
pertenece exclusivamente a ninguno de ellos.
"""

from datetime import datetime
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.status import HTTP_303_SEE_OTHER

import auditoria
import database as db
import gestion_masiva
import estudio_masivo
import grados
import nexcam_api
import nexcam_db
import nexcam_grabaciones
import nexcam_telegram
import nexcam_web
import puente
import rgm_cola
import rgm_web
import seguridad
import usuarios
import vehiculos
from templates import templates

# Prompt 11 punto 2: en "publico" (por defecto, ver seguridad.entorno) no
# hay /docs, /redoc ni /openapi.json -- son un mapa completo de la API.
_PUBLICO = seguridad.es_publico()
app = FastAPI(
    title="Master_Placas - Dashboard Admin",
    docs_url=None if _PUBLICO else "/docs",
    redoc_url=None if _PUBLICO else "/redoc",
    openapi_url=None if _PUBLICO else "/openapi.json",
)

# Orden: Starlette pone por FUERA el último que se agrega. Primero (por
# fuera) ProxyHeadersMiddleware: solo si la conexión viene de 127.0.0.1
# (cloudflared en esta PC) toma la IP real y el "https" de X-Forwarded-*;
# después MiddlewareSeguridad ya ve el origen y el esquema reales.
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware  # noqa: E402

import tiempos  # noqa: E402
import inicio_web  # noqa: E402  (rediseño: GET de lectura para Inicio → Actividad)

app.add_middleware(tiempos.MiddlewareTiempos)  # Prompt 11 punto 3: log TIEMPO_PAGINA
app.add_middleware(seguridad.MiddlewareSeguridad)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="127.0.0.1")

# Sirve static/ (hoy solo static/css/app.css) en /static, para que los
# estilos se carguen desde el propio servidor y no de un CDN externo.
app.mount("/static", StaticFiles(directory="static"), name="static")

# Garantiza que la base de datos, las tablas y las columnas de login
# existan al arrancar (migración aditiva, no destructiva).
db.inicializar_db()
nexcam_db.inicializar_nexcam_db()

app.include_router(usuarios.router)
app.include_router(vehiculos.router)
app.include_router(auditoria.router)
app.include_router(gestion_masiva.router)
app.include_router(puente.router)
app.include_router(nexcam_api.router)
app.include_router(nexcam_web.router)
app.include_router(nexcam_grabaciones.router)  # Prompt 31: grabaciones de la sesión (solo Admin)
app.include_router(rgm_web.router)
app.include_router(inicio_web.router)

# Bot de Telegram (FASE 3): arranca en hilos propios (daemon), nunca bloquea
# el arranque del servidor. Si no hay token válido, queda desactivado y
# todo lo demás sigue funcionando exactamente igual (ver nexcam_telegram.py).
nexcam_telegram.iniciar()

# Prompt 8: Judicial ya no depende de la página Consulta ni del Connector
# -- este hilo (daemon) la consulta directo contra la API real, siempre
# que NEXORA-CONTROL esté corriendo (ver rgm_cola.py).
rgm_cola.arrancar_hilo_judicial_directo()

# Prompt 8d punto 5: libera solo los ítems EN_CURSO colgados (sin resultado
# ni heartbeat por más de 3 min), sin depender de que algo más vuelva a
# pedir trabajo de la cola (ver rgm_cola.py).
rgm_cola.arrancar_hilo_vigilante_colgados()

# Prompt 21c: cada medianoche (Bogotá) marca las placas que cambian de grado
# por tiempo, para que le lleguen al operador que ahora las puede ver.
grados.arrancar_hilo_medianoche()
estudio_masivo.arrancar_hilo()  # Prompt 10: el estudio masivo sigue aunque se cierre la página


# ---------------------------------------------------------------------------
# Traducción de errores de autenticación/autorización a redirects.
#
# Las Dependencies usuarios.requerir_autenticacion / requerir_admin lanzan
# estas excepciones en vez de devolver un 401/403 crudo, para que la
# experiencia siga el mismo patrón de "mensaje flash" que el resto de la
# app. Centralizarlo aquí evita repetir un try/except de permisos en cada
# una de las rutas protegidas.
# ---------------------------------------------------------------------------

@app.exception_handler(usuarios.NoAutenticadoError)
def _redirigir_a_login(request: Request, exc: usuarios.NoAutenticadoError):
    siguiente = quote(request.url.path)
    mensaje = quote(str(exc))
    return RedirectResponse(
        url=f"/login?siguiente={siguiente}&mensaje={mensaje}&tipo=error",
        status_code=HTTP_303_SEE_OTHER,
    )


@app.exception_handler(usuarios.PermisoDenegadoError)
def _redirigir_por_permiso(request: Request, exc: usuarios.PermisoDenegadoError):
    mensaje = quote(str(exc))
    return RedirectResponse(
        url=f"/?mensaje={mensaje}&tipo=error",
        status_code=HTTP_303_SEE_OTHER,
    )


@app.exception_handler(HTTPException)
async def _aplanar_error_nexcam(request: Request, exc: HTTPException):
    """
    La app NEXCAM (Android) lee el código/mensaje de error en la raíz de la
    respuesta ({"code": ..., "message": ...}), igual que NEXCAM/mock-api/
    server.js (ver app/src/services/api.js: `data.code`, `data.message`).
    FastAPI anida por defecto el `detail` de HTTPException bajo
    {"detail": {...}}, así que la app nunca veía el code real y caía a
    "HTTP 403"/UNAUTHORIZED genérico, sin poder distinguir TOKEN_EXPIRED,
    DEVICE_REVOKED ni SESSION_REPLACED (App.js decide con ese code si debe
    borrar los datos locales del teléfono).

    Se aplana solo para /api/* y /app/* (el contrato de la app). El resto
    de la web sigue con el {"detail": ...} de siempre, incluida /fotos/...
    de nexcam_api.py, que usa la sesión de cookie del Admin, no el Bearer
    de la app.
    """
    ruta = request.url.path
    if (ruta.startswith("/api/") or ruta.startswith("/app/")) and isinstance(exc.detail, dict):
        return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


@app.get("/api/health")
def salud():
    """Pública a propósito: sirve para comprobar desde fuera que el túnel
    llega a NEXORA. No devuelve ningún dato."""
    return {"ok": True}


@app.get("/dashboard")
def dashboard_redirect():
    # FASE 7: "Dashboard" se renombró a "Hoy". Se conserva este alias por
    # si algún enlace/marcador viejo todavía apunta a /dashboard.
    return RedirectResponse(url="/hoy", status_code=HTTP_303_SEE_OTHER)


@app.get("/hoy")
def hoy(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_autenticacion),
):
    # Conteos agregados en SQL (una consulta por tabla) en vez de traer
    # todas las filas y contarlas en Python: más rápido y evita repetir
    # la misma consulta grande cada vez que se recarga la página.
    resumen_vehiculos = db.obtener_resumen_vehiculos()
    resumen_usuarios = db.obtener_resumen_usuarios()
    logs_recientes = auditoria.listar_logs_filtrados(limite=8)
    resumen_hoy = nexcam_db.resumen_avistamientos_hoy()
    coincidencias_hoy = nexcam_db.avistamientos_en_lista_hoy(20)
    dispositivos = nexcam_db.listar_dispositivos()
    telefonos_en_linea = [d for d in dispositivos if d["authorized"] and d["online"]]
    resumen_camara = db.resumen_camara_operadores()

    return templates.TemplateResponse(
        request,
        "hoy.html",
        {
            "request": request,
            "ahora": datetime.now(),
            "total_vehiculos": resumen_vehiculos["total"],
            "total_activos": resumen_vehiculos["activos"],
            "total_bajas": resumen_vehiculos["bajas"],
            "total_carros_activos": resumen_vehiculos["carros_activos"],
            "total_motos_activas": resumen_vehiculos["motos_activas"],
            "total_usuarios": resumen_usuarios["total"],
            "total_usuarios_activos": resumen_usuarios["activos"],
            "logs_recientes": logs_recientes,
            "leidas_hoy": resumen_hoy["leidas"],
            "coincidencias_hoy": resumen_hoy["coincidencias"],
            "coincidencias_detalle": coincidencias_hoy,
            "telefonos": dispositivos,
            "telefonos_en_linea": telefonos_en_linea,
            "resumen_camara": resumen_camara,
            "usuario_actual": usuario_actual,
            "ruta_activa": "hoy",
        },
    )


def _detectar_ip_red_local() -> str:
    """
    Descubre la IP de la interfaz de red local (LAN) del equipo SIN
    hardcodear ninguna dirección: abre un socket UDP hacia una IP pública
    conocida (no se envía ningún dato, solo sirve para que el sistema
    operativo elija qué interfaz de salida usar) y lee la IP local que
    quedó asignada a ese socket. Si no hay red disponible, cae a
    127.0.0.1. Esto es necesario porque la IP de la red local puede
    cambiar (otra red Wi-Fi, otro router, etc.) y no debe quedar fija en
    el código.
    """
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    # Ejecutar con `python main.py` arranca el servidor escuchando en
    # 0.0.0.0:8000 (todas las interfaces), lo que permite tanto el acceso
    # local (127.0.0.1:8000) como el acceso desde otros dispositivos de la
    # misma red local (por ejemplo, un teléfono conectado al mismo Wi-Fi)
    # usando la IP LAN del equipo. No cambia nada de la seguridad de la
    # aplicación: sigue siendo exactamente el mismo login/sesiones/roles,
    # solo cambia qué interfaz de red acepta la conexión TCP.
    import uvicorn

    ip_local = _detectar_ip_red_local()
    print("MASTER_PLACAS iniciado correctamente")
    print()
    print("Acceso local:")
    print("  http://127.0.0.1:8000")
    print()
    print("Acceso desde la red local:")
    print(f"  http://{ip_local}:8000")
    print()
    if seguridad.url_publica():
        print("Acceso desde internet (túnel de Cloudflare):")
        print(f"  {seguridad.url_publica()}")
        print()
    print(f"Modo: {seguridad.entorno()}")
    print()
    # proxy_headers/forwarded_allow_ips: igual que ProxyHeadersMiddleware de
    # arriba -- solo cloudflared (127.0.0.1) puede decir la IP real y "https".
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=True, forwarded_allow_ips="127.0.0.1")
