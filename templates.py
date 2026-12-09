"""
templates.py
Instancia compartida de Jinja2Templates.

Existe solo para que usuarios.py, vehiculos.py, auditoria.py y main.py
reutilicen el mismo motor de plantillas (y su mismo caché) en vez de
crear un jinja2.Environment distinto por módulo.
"""

from datetime import datetime, timedelta, timezone

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory="templates")

# Colombia no tiene horario de verano (fijo en UTC-5 desde 1993): offset
# fijo en vez de zoneinfo porque Windows no trae la base de datos de
# zonas horarias instalada por defecto y así no hace falta sumar tzdata
# como dependencia nueva (misma decisión que BOGOTA en nexcam_telegram.py).
_BOGOTA = timezone(timedelta(hours=-5))


def fecha_co(valor):
    """
    Filtro Jinja único para TODAS las fechas de la web (Hoy, Vehículos,
    ficha, NEXCAM, Consulta, Auditoría): formato colombiano
    "17/11/2026, 11:05 p. m.". Acepta lo que ya circula por NEXORA sin
    normalizar antes en cada vista:
    - texto "AAAA-MM-DD HH:MM:SS" (o solo "AAAA-MM-DD") ya en hora de
      Colombia -- la convención de toda la base (vehiculos.fecha_ingreso,
      logs_auditoria.fecha_hora, nexcam_avistamientos.recibido_en, etc.);
    - epoch-ms (int/float) como el que manda la app NEXCAM en `ts`;
    - un datetime de Python ya construido (p. ej. `ahora` en /hoy).
    Vacío/None -> "—"; si no se reconoce el formato, se muestra tal cual
    en vez de fallar la página entera por una fecha rara.
    """
    if valor is None or valor == "":
        return "—"
    if isinstance(valor, (int, float)):
        momento = datetime.fromtimestamp(valor / 1000, tz=_BOGOTA)
    elif isinstance(valor, datetime):
        momento = valor if valor.tzinfo else valor.replace(tzinfo=_BOGOTA)
    else:
        texto = str(valor)[:19]
        momento = None
        for patron in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                momento = datetime.strptime(texto, patron).replace(tzinfo=_BOGOTA)
                break
            except ValueError:
                continue
        if momento is None:
            return str(valor)
    hora12 = momento.hour % 12 or 12
    meridiano = "a. m." if momento.hour < 12 else "p. m."
    return f"{momento:%d/%m/%Y}, {hora12}:{momento.minute:02d} {meridiano}"


templates.env.filters["fecha_co"] = fecha_co


# ---------------------------------------------------------------------------
# Rediseño del layout: datos pequeños que base.html muestra en TODAS las
# páginas (contadores del menú, estado de NEXCAM, campana, fecha). Son solo
# lecturas; ninguna ruta cambia. Si algo falla, el layout se pinta igual sin
# esos datos (nunca tumba una página por un contador).
# ---------------------------------------------------------------------------

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def nx_hoy() -> str:
    """'martes 9 de diciembre' en hora de Colombia (topbar)."""
    ahora = datetime.now(_BOGOTA)
    return f"{_DIAS[ahora.weekday()]} {ahora.day} de {_MESES[ahora.month - 1]}"


def _estudio_sin_ver() -> int:
    """Prompt 10 punto 5: punto en "Gestión masiva" cuando terminó un
    estudio que todavía no se ha visto."""
    try:
        import estudio_masivo
        return 1 if estudio_masivo.terminado_sin_ver() else 0
    except Exception:  # noqa: BLE001
        return 0


def nx_lateral() -> dict:
    """
    Contadores del menú y estado de NEXCAM:
    - coincidencias_hoy: placas de la lista que leyó la cámara hoy (Inicio, NEXCAM y campana);
    - telefonos_en_linea / telefonos_autorizados / pendientes_autorizar;
    - ultima_lectura: recibido_en de la última placa recibida;
    - avisos: las últimas coincidencias de hoy (campana).
    """
    vacio = {
        "ok": False, "coincidencias_hoy": 0, "leidas_hoy": 0, "telefonos_en_linea": 0,
        "telefonos_autorizados": 0, "pendientes_autorizar": 0, "ultima_lectura": None, "avisos": [],
    }
    try:
        import database as db
        import nexcam_db

        resumen = nexcam_db.resumen_avistamientos_hoy()
        dispositivos = nexcam_db.listar_dispositivos()
        autorizados = [d for d in dispositivos if d["authorized"] and not d["revoked"]]
        with db.get_connection() as conn:
            fila = conn.execute(
                "SELECT recibido_en FROM nexcam_avistamientos ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "ok": True,
            "coincidencias_hoy": resumen["coincidencias"],
            "leidas_hoy": resumen["leidas"],
            "telefonos_en_linea": sum(1 for d in autorizados if d["online"]),
            "telefonos_autorizados": len(autorizados),
            "pendientes_autorizar": sum(1 for d in dispositivos if not d["authorized"] and not d["revoked"]),
            "ultima_lectura": fila["recibido_en"] if fila else None,
            "avisos": nexcam_db.avistamientos_en_lista_hoy(5),
            "estudio_sin_ver": _estudio_sin_ver(),
        }
    except Exception:  # noqa: BLE001 -- un contador nunca tumba la página
        return vacio


def nx_inicio() -> dict:
    """Tarjetas del Inicio (inicio_datos.py). Si algo falla, tarjetas en 0, nunca la página caída."""
    import inicio_datos

    try:
        return inicio_datos.inicio()
    except Exception:  # noqa: BLE001
        return {
            "estado_base": [],
            "coincidencias": {"total": 0, "hoy": 0, "semana": 0, "viejas": 0},
            "estudio": {"existe": False, "total": 0, "correctas": 0, "con_error": 0, "pendientes": 0, "pct": 0,
                        "estado": None, "creado_en": None},
            "actividad": {"rango": "7d", "etiquetas": [], "lecturas": [], "coincidencias": [], "total": 0,
                          "total_coincidencias": 0, "maximo": 0},
            "ultimos": [],
        }


templates.env.globals["nx_hoy"] = nx_hoy
templates.env.globals["nx_inicio"] = nx_inicio
templates.env.globals["nx_lateral"] = nx_lateral
