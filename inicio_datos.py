"""
inicio_datos.py
Datos de las tarjetas del Inicio (rediseño, parte 2). SOLO lecturas: no
escribe nada, no toca rutas existentes, ni el login, ni las consultas
RGM/Judicial. Si un dato no existe en la base, sale 0 (nunca inventado).

Equivalencias (la base no tiene "oficios" todavía):
- "con oficio / en estudio / sin oficio" → placas activas con estudio RGM
  (rgm_actualizado_en) / en cola de estudio / sin estudio.
- "vigente / en cola / sin proceso" (Judicial) → placas cuyo último
  resultado Judicial trae procesos / en cola RGM-Judicial / sin procesos.
"""

import json
import time
from datetime import datetime, timedelta

import database as db

PENDIENTES_COLA = ("PENDIENTE", "EN_CURSO")
RANGOS = ("hoy", "7d", "30d")
DIAS_VIGENCIA = 90  # "más de 3 meses"
_DIAS_CORTOS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def _fmt(momento: datetime) -> str:
    return momento.strftime("%Y-%m-%d %H:%M:%S")


def _uno(conn, sql: str, params=()) -> int:
    fila = conn.execute(sql, params).fetchone()
    return int((fila[0] if fila else 0) or 0)


def _fila_barra(nombre, href, segmentos):
    """segmentos: [(etiqueta, n, 'listo'|'curso'|'pendiente'), ...]"""
    total = sum(n for _, n, _ in segmentos)
    return {
        "nombre": nombre,
        "href": href,
        "total": total,
        "segmentos": [
            {"etiqueta": e, "n": n, "tipo": t, "pct": (n * 100 / total) if total else 0}
            for e, n, t in segmentos
        ],
    }


# Prompt 27 A2: "En estudio" recorre las placas pendientes del estudio
# masivo (hasta ~110.000): ~0,2 s. Se guarda 60 s por base (Hoy se abre y
# se refresca seguido; un minuto de atraso en esa barra no importa).
SEGUNDOS_CACHE_EN_ESTUDIO = 60
_cache_en_estudio: dict = {}


def _en_estudio_con_cache(conn, marcas: str) -> int:
    clave = str(db.DB_PATH)
    guardado = _cache_en_estudio.get(clave)
    if guardado and time.monotonic() - guardado[0] < SEGUNDOS_CACHE_EN_ESTUDIO:
        return guardado[1]
    n = _uno(
        conn,
        f"""SELECT COUNT(*) FROM vehiculos v WHERE v.estado = 'activo' AND v.rgm_actualizado_en IS NULL
            AND (v.placa IN (SELECT placa FROM rgm_cola WHERE estado IN ({marcas}))
                 OR v.placa IN (SELECT placa FROM cola_estudio WHERE estado IN ({marcas})))""",
        PENDIENTES_COLA + PENDIENTES_COLA,
    )
    _cache_en_estudio[clave] = (time.monotonic(), n)
    return n


def estado_base(ahora: datetime | None = None) -> list:
    """Tarjeta "Estado de la base": 3 filas con barra segmentada."""
    ahora = ahora or datetime.now()
    hoy = ahora.strftime("%Y-%m-%d")
    marcas = ",".join("?" * len(PENDIENTES_COLA))
    with db.get_connection() as conn:
        activas = _uno(conn, "SELECT COUNT(*) FROM vehiculos WHERE estado = 'activo'")
        estudiadas = _uno(conn, "SELECT COUNT(*) FROM vehiculos WHERE estado = 'activo' AND rgm_actualizado_en IS NOT NULL")
        en_estudio = _en_estudio_con_cache(conn, marcas)
        en_cola = _uno(conn, f"SELECT COUNT(DISTINCT placa) FROM rgm_cola WHERE estado IN ({marcas})", PENDIENTES_COLA)
        judiciales = conn.execute(
            """SELECT s.placa, s.datos FROM snapshots_placa s
               JOIN (SELECT placa, MAX(id) AS id FROM snapshots_placa WHERE fuente = 'JUDICIAL' GROUP BY placa) u
                 ON u.id = s.id"""
        ).fetchall()
        av_total = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos")
        av_coinc = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos WHERE en_lista = 1")
        av_hoy = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos WHERE en_lista = 0 AND recibido_en LIKE ?", (f"{hoy}%",))

    con_proceso = sin_proceso = 0
    for fila in judiciales:
        try:
            procesos = json.loads(fila["datos"] or "{}").get("procesos") or []
        except (ValueError, AttributeError):
            procesos = []
        if procesos:
            con_proceso += 1
        else:
            sin_proceso += 1

    return [
        _fila_barra("Placas", "/", [
            ("Con estudio", estudiadas, "listo"),
            ("En estudio", en_estudio, "curso"),
            ("Sin estudio", max(0, activas - estudiadas - en_estudio), "pendiente"),
        ]),
        _fila_barra("Estudio RGM-Judicial", "/consulta", [
            ("Con proceso", con_proceso, "listo"),
            ("En cola", en_cola, "curso"),
            ("Sin proceso", sin_proceso, "pendiente"),
        ]),
        _fila_barra("Avistamientos NEXCAM", "/nexcam?tab=en-vivo", [
            ("Con coincidencia", av_coinc, "listo"),
            ("Hoy", av_hoy, "curso"),
            ("Resto", max(0, av_total - av_coinc - av_hoy), "pendiente"),
        ]),
    ]


def coincidencias(ahora: datetime | None = None) -> dict:
    """Tarjeta amarilla: coincidencias NEXCAM (total, hoy, esta semana) y placas viejas."""
    ahora = ahora or datetime.now()
    inicio_hoy = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    inicio_semana = inicio_hoy - timedelta(days=ahora.weekday())  # desde el lunes
    corte = ahora - timedelta(days=DIAS_VIGENCIA)
    with db.get_connection() as conn:
        total = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos WHERE en_lista = 1")
        hoy = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos WHERE en_lista = 1 AND recibido_en >= ?", (_fmt(inicio_hoy),))
        semana = _uno(conn, "SELECT COUNT(*) FROM nexcam_avistamientos WHERE en_lista = 1 AND recibido_en >= ?", (_fmt(inicio_semana),))
        viejas = _uno(conn, "SELECT COUNT(*) FROM vehiculos WHERE estado = 'activo' AND fecha_ingreso < ?", (_fmt(corte),))
    return {"total": total, "hoy": hoy, "semana": semana, "viejas": viejas}


def estudio_masivo() -> dict:
    """Dona "Estudio masivo": el último estudio masivo lanzado."""
    with db.get_connection() as conn:
        fila = conn.execute(
            "SELECT total_placas, procesadas, con_error, estado, creado_en FROM estudios_masivos ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not fila:
        return {"existe": False, "total": 0, "correctas": 0, "con_error": 0, "pendientes": 0, "pct": 0, "estado": None, "creado_en": None}
    total = int(fila["total_placas"] or 0)
    procesadas = min(total, int(fila["procesadas"] or 0))
    con_error = min(procesadas, int(fila["con_error"] or 0))
    return {
        "existe": True,
        "total": total,
        "correctas": procesadas - con_error,
        "con_error": con_error,
        "pendientes": total - procesadas,
        "pct": round(procesadas * 100 / total) if total else 0,
        "estado": fila["estado"],
        "creado_en": fila["creado_en"],
    }


def actividad(rango: str = "7d", ahora: datetime | None = None) -> dict:
    """
    Barras de "Actividad": lecturas NEXCAM por hora (hoy) o por día (7/30 días),
    con cuántas fueron coincidencias. Rango desconocido → 7 días.
    """
    rango = rango if rango in RANGOS else "7d"
    ahora = ahora or datetime.now()
    inicio_hoy = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    if rango == "hoy":
        desde = inicio_hoy
        claves = [f"{h:02d}" for h in range(24)]
        etiquetas = [f"{h}h" for h in range(24)]
        corte = "substr(recibido_en, 12, 2)"
    else:
        dias = 7 if rango == "7d" else 30
        desde = inicio_hoy - timedelta(days=dias - 1)
        fechas = [desde + timedelta(days=i) for i in range(dias)]
        claves = [f.strftime("%Y-%m-%d") for f in fechas]
        etiquetas = [(_DIAS_CORTOS[f.weekday()] if dias == 7 else f"{f.day}/{f.month}") for f in fechas]
        corte = "substr(recibido_en, 1, 10)"
    with db.get_connection() as conn:
        filas = conn.execute(
            f"""SELECT {corte} AS k, COUNT(*) AS n, COALESCE(SUM(en_lista), 0) AS c
                FROM nexcam_avistamientos WHERE recibido_en >= ? GROUP BY k""",
            (_fmt(desde),),
        ).fetchall()
    por_clave = {f["k"]: (int(f["n"]), int(f["c"])) for f in filas}
    lecturas = [por_clave.get(k, (0, 0))[0] for k in claves]
    coinc = [por_clave.get(k, (0, 0))[1] for k in claves]
    return {
        "rango": rango,
        "etiquetas": etiquetas,
        "lecturas": lecturas,
        "coincidencias": coinc,
        "total": sum(lecturas),
        "total_coincidencias": sum(coinc),
        "maximo": max(lecturas) if lecturas else 0,
    }


def ultimos_avistamientos(n: int = 6) -> list:
    """Lista "Últimos avistamientos": foto, placa, hora, teléfono y ubicación."""
    import nexcam_db

    filas = nexcam_db.avistamientos_recientes(n)
    telefonos = {
        d["device_uuid"]: (f"{d.get('brand') or ''} {d.get('model') or ''}".strip() or None)
        for d in nexcam_db.listar_dispositivos()
    }
    for f in filas:
        f["telefono"] = telefonos.get(f.get("device_uuid")) or "—"
    return filas


def inicio() -> dict:
    """Todo lo del Inicio en una llamada (la usa hoy.html vía templates.py)."""
    return {
        "estado_base": estado_base(),
        "coincidencias": coincidencias(),
        "estudio": estudio_masivo(),
        "actividad": actividad("7d"),
        "ultimos": ultimos_avistamientos(6),
    }
