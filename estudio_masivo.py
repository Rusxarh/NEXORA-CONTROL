"""
estudio_masivo.py
Prompt 10 / 21c punto 2: ESTUDIO MASIVO con RGM, JUDICIAL o RGM + JUDICIAL.

Qué hace:
- Resumen por placa (tabla resumen_placa): qué se sabe de cada placa
  consultada (RGM, Judicial, procesos, procesos de la financiera, error),
  para las tarjetas, filtros y conteos de Gestión masiva sin abrir cada
  snapshot. Se actualiza solo con cada resultado (rgm_cola.completar_item)
  y cada error final (rgm_cola.marcar_error).
- Filtros de la lista (período, año, orden, búsqueda, grado, tarjeta,
  "sin revisar") y sus conteos.
- "Revisada": automática si la placa tiene RGM o Judicial; a mano con
  [Marcar revisada] (fecha y usuario; un solo log por grupo).
- El estudio: encola en rgm_cola (el mismo mecanismo de siempre, con
  estudio_id y la prioridad MÁS BAJA, detrás de la cámara y de Telegram)
  UNA placa a la vez, a ritmo: lotes de ESTUDIO_LOTE placas, pausa de
  ESTUDIO_PAUSA_LOTE entre lotes y una espera al azar entre
  ESTUDIO_ESPERA_MIN y ESTUDIO_ESPERA_MAX segundos entre placas. Tres
  errores seguidos lo pausan solo ("Pausado: el portal no responde").
  Corre en un hilo del servidor (sigue aunque se cierre la página);
  paso() es toda la lógica y recibe la hora, así las pruebas usan un
  reloj simulado.
- Nada de esto manda mensajes por Telegram: los ítems del estudio no
  tienen avisos ni son "panel" (ver nexcam_telegram._on_rgm_resultado).
  El aviso de fin es solo en la web (punto en el menú "Gestión masiva").

Datos sensibles (acreedor, deudor, documento): solo Admin. Todas las rutas
que usan esto exigen Admin (gestion_masiva.py).
"""

import io
import json
import math
import random
import sys
import os
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional

import database as db

ESTUDIO_LOTE = 20
LOTES_PERMITIDOS = (10, 20, 30)
ESTUDIO_PAUSA_LOTE = 120  # segundos
PAUSAS_PERMITIDAS_MIN = (1, 2, 5)
ESTUDIO_ESPERA_MIN = 30
ESTUDIO_ESPERA_MAX = 60
ERRORES_PARA_PAUSAR = 3
DIAS_DATOS_RECIENTES = 7
SEGUNDOS_POR_CONSULTA_ESTIMADOS = 15  # para el "quedan ~N min"
MOTIVO_PAUSA_PORTAL = "Pausado: el portal no responde"

ALCANCES = {"RGM": "RGM", "JUDICIAL": "JUDICIAL", "COMPLETO": "RGM + JUDICIAL"}

TARJETAS = {
    "sin_rgm": "Sin RGM",
    "con_rgm": "Con RGM",
    "con_rgm_sin_judicial": "Con RGM y sin Judicial",
    "financiera": "🏦 Con demanda de la financiera",
    "con_error": "Con error",
}
# Filtros de la lista (Prompt 10 punto 4) además de las tarjetas.
FILTROS_LISTA = {
    "": "Todos",
    "sin_rgm": "Sin RGM",
    "sin_judicial": "Sin Judicial",
    "financiera": "🏦 De la financiera",
    "sin_procesos": "Sin procesos",
    "con_error": "Con error",
}
# Prompt 27 A2: conteos, filtros y orden salen de resumen_estudio (`e`, una
# fila por placa mantenida por triggers, ver database.py); solo la página
# que se muestra une vehiculos/resumen_placa/placas_revisadas.
_COND_TARJETA = {
    "sin_rgm": "e.tiene_rgm = 0",
    "con_rgm": "e.tiene_rgm = 1",
    "con_rgm_sin_judicial": "e.tiene_rgm = 1 AND e.tiene_judicial = 0",
    "financiera": "e.demanda_financiera = 1",
    "con_error": "e.error_en IS NOT NULL",
    "sin_judicial": "e.tiene_judicial = 0",
    "sin_procesos": "e.tiene_judicial = 1 AND e.procesos = 0",
}

_FROM = " FROM resumen_estudio e "
_FROM_LISTA = """
    FROM resumen_estudio e
    JOIN vehiculos v ON v.placa = e.placa
    LEFT JOIN resumen_placa r ON r.placa = e.placa
    LEFT JOIN placas_revisadas pr ON pr.placa = e.placa
"""


# ---------------------------------------------------------------------------
# Resumen por placa
# ---------------------------------------------------------------------------

def _leer_json(snapshot: Optional[dict]) -> dict:
    if not snapshot or not snapshot.get("datos"):
        return {}
    try:
        datos = json.loads(snapshot["datos"])
        return datos if isinstance(datos, dict) else {}
    except (ValueError, TypeError):
        return {}


def acreedor_de_rgm(datos_rgm: dict) -> Optional[str]:
    return ((datos_rgm.get("acreedor") or {}).get("razon_social") or "").strip() or None


def procesos_marcados(placa: str) -> list:
    """Procesos del último Judicial, sin repetidos y con "coincide_acreedor"
    (demandante = acreedor del último RGM) -- la misma regla que la ficha."""
    import judicial_directo

    jud = _leer_json(db.obtener_ultimo_snapshot_por_fuente(placa, "JUDICIAL"))
    rgm = _leer_json(db.obtener_ultimo_snapshot_por_fuente(placa, "RGM"))
    return judicial_directo.ordenar_y_marcar_procesos(jud.get("procesos") or [], acreedor_de_rgm(rgm))


def actualizar_resumen(placa: str, error: Optional[str] = None):
    """Rehace la fila de resumen_placa de `placa` desde sus últimos
    snapshots. `error` (error final de una consulta): queda como "Con
    error" hasta que llegue un resultado nuevo."""
    placa = placa.strip().upper()
    snap_rgm = db.obtener_ultimo_snapshot_por_fuente(placa, "RGM")
    snap_jud = db.obtener_ultimo_snapshot_por_fuente(placa, "JUDICIAL")
    rgm = _leer_json(snap_rgm)
    procesos = procesos_marcados(placa) if snap_jud else []
    import acreedores

    acreedor_original = acreedor_de_rgm(rgm)
    acreedor = acreedores.normalizar(acreedor_original)
    with db.get_connection() as conn:
        anterior = conn.execute("SELECT error_en, error_texto FROM resumen_placa WHERE placa = ?", (placa,)).fetchone()
        if error:
            error_en, error_texto = datetime.now().strftime("%Y-%m-%d %H:%M:%S"), error
        elif anterior and anterior["error_en"]:
            # Un resultado más nuevo que el error lo borra.
            ultimo = max((s["creado_en"] for s in (snap_rgm, snap_jud) if s), default="")
            error_en, error_texto = ((None, None) if ultimo >= anterior["error_en"]
                                     else (anterior["error_en"], anterior["error_texto"]))
        else:
            error_en, error_texto = None, None
        conn.execute(
            """INSERT INTO resumen_placa (placa, rgm_en, rgm_estado, acreedor_original, acreedor, judicial_en, procesos,
                                          procesos_financiera, error_en, error_texto, actualizado_en)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
               ON CONFLICT(placa) DO UPDATE SET
                 rgm_en = excluded.rgm_en, rgm_estado = excluded.rgm_estado,
                 acreedor_original = excluded.acreedor_original, acreedor = excluded.acreedor,
                 judicial_en = excluded.judicial_en,
                 procesos = excluded.procesos, procesos_financiera = excluded.procesos_financiera,
                 error_en = excluded.error_en, error_texto = excluded.error_texto,
                 actualizado_en = excluded.actualizado_en""",
            (placa, snap_rgm["creado_en"] if snap_rgm else None, rgm.get("estado") if snap_rgm else None,
             acreedor_original, acreedor, snap_jud["creado_en"] if snap_jud else None, len(procesos),
             sum(1 for p in procesos if p.get("coincide_acreedor")), error_en, error_texto),
        )


def reconstruir_resumen() -> int:
    """Llena resumen_placa con todas las placas que ya tienen un snapshot
    RGM o JUDICIAL (una vez, en la migración). Devuelve cuántas."""
    with db.get_connection() as conn:
        placas = [f["placa"] for f in conn.execute(
            "SELECT DISTINCT placa FROM snapshots_placa WHERE fuente IN ('RGM', 'JUDICIAL')")]
    for placa in placas:
        actualizar_resumen(placa)
    return len(placas)


# ---------------------------------------------------------------------------
# Filtros y conteos de la lista
# ---------------------------------------------------------------------------

def filtros_desde(periodo="toda", anio="", orden="reciente", q="", grado="", tarjeta="", sin_revisar=False,
                  acreedor="") -> dict:
    anio = str(anio or "").strip()
    return {
        "periodo": periodo or "toda",
        "anio": anio if anio.isdigit() and len(anio) == 4 else "",
        "orden": "antiguo" if orden == "antiguo" else "reciente",
        "q": (q or "").strip().upper(),
        "grado": int(grado) if str(grado) in ("1", "2", "3") else None,
        "tarjeta": tarjeta if tarjeta in _COND_TARJETA else "",
        "sin_revisar": bool(sin_revisar) and str(sin_revisar) not in ("0", "false", ""),
        "acreedor": (acreedor or "").strip(),
    }


def _where(f: dict, con_tarjeta: bool = True, hoy: Optional[date] = None) -> tuple:
    """(SQL de WHERE, parámetros) para los filtros `f` (ver filtros_desde)."""
    import camara
    import gestion_masiva

    partes = ["e.estado = 'activo'"]
    params = []
    if f["periodo"] != "toda" and f["periodo"] in gestion_masiva.PERIODOS:
        mayor_o_igual, referencia = gestion_masiva.calcular_condicion_periodo(f["periodo"])
        partes.append(f"e.fecha_ingreso {'>=' if mayor_o_igual else '<='} ?")
        params.append(referencia)
    if f["anio"]:
        partes.append("e.fecha_ingreso >= ? AND e.fecha_ingreso < ?")
        params += [f"{f['anio']}-01-01", f"{int(f['anio']) + 1}-01-01"]
    if f["q"]:
        partes.append("UPPER(e.placa) LIKE ?")
        params.append(f"%{f['q']}%")
    if f["grado"]:
        expr, p = camara.sql_grado_placa(hoy)
        partes.append(f"{expr.replace('grado_asignado', 'e.grado_asignado').replace('fecha_ingreso', 'e.fecha_ingreso')} = ?")
        params += p + [f["grado"]]
    if f.get("acreedor"):
        # Prompt 21c punto 3: acreedor normalizado (o "Sin acreedor" /
        # "RGM sin acreedor"), ya calculado en resumen_estudio.
        partes.append("e.acreedor_clave = ?")
        params.append(f["acreedor"])
    if con_tarjeta and f["tarjeta"]:
        partes.append(_COND_TARJETA[f["tarjeta"]])
    if con_tarjeta and f["sin_revisar"]:
        partes.append("e.revisada = 0")
    return " AND ".join(partes), params


def contar_acreedores(f: dict) -> list:
    """Tarjetas por acreedor con los demás filtros (grado, año, tarjeta,
    sin revisar...) pero sin el propio acreedor."""
    import acreedores

    where, params = _where({**f, "acreedor": ""})
    return acreedores.contar(where, params)


def contar(f: dict) -> dict:
    """Tarjetas, las 4 cifras de siempre y "Barridas X de Y" para los
    filtros `f` SIN la tarjeta ni "sin revisar" (para no colapsar el
    desglose al elegir una)."""
    where, params = _where(f, con_tarjeta=False)
    vigencia = db.VIGENCIA_INFORMACION_DIAS
    with db.get_connection() as conn:
        fila = conn.execute(
            f"""SELECT COUNT(*) AS total,
                       SUM(e.tiene_rgm) AS con_rgm,
                       SUM(e.tiene_rgm AND NOT e.tiene_judicial) AS con_rgm_sin_judicial,
                       SUM(e.demanda_financiera) AS financiera,
                       SUM(e.error_en IS NOT NULL) AS con_error,
                       SUM(e.revisada) AS revisadas,
                       SUM((e.tiene_rgm OR e.tiene_judicial) AND julianday('now', 'localtime')
                           - julianday(MAX(COALESCE(e.rgm_en, ''), COALESCE(e.judicial_en, ''))) <= {vigencia}) AS actualizadas,
                       SUM(e.tiene_rgm OR e.tiene_judicial) AS con_datos
                {_FROM} WHERE {where}""",
            params,
        ).fetchone()
    c = {k: int(fila[k] or 0) for k in fila.keys()}
    c["sin_rgm"] = c["total"] - c["con_rgm"]
    c["pendientes"] = c["con_datos"] - c["actualizadas"]
    c["sin_datos"] = c["total"] - c["con_datos"]
    c["pct_revisadas"] = round(c["revisadas"] * 100 / c["total"], 1) if c["total"] else 0
    return c


def barrido_por_anio() -> list:
    """"Barridas X de Y" por año de ingreso, de toda la base activa."""
    with db.get_connection() as conn:
        filas = conn.execute(
            f"""SELECT substr(e.fecha_ingreso, 1, 4) AS anio, COUNT(*) AS total, SUM(e.revisada) AS revisadas
                {_FROM} WHERE e.estado = 'activo' GROUP BY anio ORDER BY anio DESC""").fetchall()
    return [{"anio": f["anio"], "total": f["total"], "revisadas": int(f["revisadas"] or 0),
             "pct": round((f["revisadas"] or 0) * 100 / f["total"], 1) if f["total"] else 0} for f in filas]


def anios_disponibles() -> list:
    return [b["anio"] for b in barrido_por_anio() if b["anio"]]


_COLUMNAS_LISTA = f"""
    v.placa, v.fecha_ingreso, v.marca, v.linea, v.modelo, v.color, v.grado_asignado,
    r.rgm_en, r.rgm_estado, r.acreedor_original, r.banco_original,
    (CASE WHEN r.rgm_en IS NOT NULL THEN r.acreedor ELSE r.acreedor_carga END) AS acreedor,
    (CASE WHEN r.rgm_en IS NULL AND r.acreedor_carga IS NOT NULL THEN 'carga' END) AS acreedor_fuente, r.judicial_en, r.procesos, r.procesos_financiera,
    r.error_en, r.error_texto, pr.revisada_en AS revisada_manual_en, pr.usuario_id AS revisada_por,
    e.revisada
"""


def listar(f: dict, pagina: int = 1, por_pagina: int = 100) -> tuple:
    """(filas, total) de una página de la lista."""
    import camara

    where, params = _where(f)
    orden = "e.fecha_ingreso ASC" if f["orden"] == "antiguo" else "e.fecha_ingreso DESC"
    pagina = max(int(pagina or 1), 1)
    with db.get_connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) {_FROM} WHERE {where}", params).fetchone()[0]
        filas = [dict(x) for x in conn.execute(
            f"""SELECT {_COLUMNAS_LISTA}, u.nombre AS revisada_por_nombre {_FROM_LISTA}
                LEFT JOIN usuarios u ON u.id = pr.usuario_id
                WHERE {where} ORDER BY {orden}, e.placa LIMIT ? OFFSET ?""",
            params + [por_pagina, (pagina - 1) * por_pagina]).fetchall()]
    ahora = datetime.now()
    for fila in filas:
        try:
            fila["antiguedad_dias"] = (ahora - datetime.strptime(fila["fecha_ingreso"][:19], "%Y-%m-%d %H:%M:%S")).days
        except (TypeError, ValueError):
            fila["antiguedad_dias"] = None
        fila["grado"] = camara.grado_efectivo(fila["fecha_ingreso"], fila.get("grado_asignado"))
        fila["grado_manual"] = fila.get("grado_asignado") in (1, 2, 3)
        fila["ultima_consulta"] = max(fila.get("rgm_en") or "", fila.get("judicial_en") or "") or None
        fila["estado_icono"], fila["estado_texto"] = _estado_de_fila(fila)
    return filas, total


def _estado_de_fila(fila: dict) -> tuple:
    if fila.get("error_en"):
        return "✗", f"Error: {fila.get('error_texto') or 'sin detalle'}"
    if fila.get("rgm_en") or fila.get("judicial_en"):
        return "✓", "Consultada"
    return "⏳", "Sin consultar"


def placas_del_filtro(f: dict, limite: Optional[int] = None) -> list:
    """Placas del filtro en el orden de la lista ("marcar 20/50/100
    primeras" y "todas las del filtro")."""
    where, params = _where(f)
    orden = "e.fecha_ingreso ASC" if f["orden"] == "antiguo" else "e.fecha_ingreso DESC"
    sql = f"SELECT e.placa {_FROM} WHERE {where} ORDER BY {orden}, e.placa"
    if limite:
        sql += f" LIMIT {int(limite)}"
    with db.get_connection() as conn:
        return [x["placa"] for x in conn.execute(sql, params)]


def marcar_revisadas(placas: list, usuario_id: int) -> int:
    """[Marcar revisada]: guarda fecha y usuario por placa y deja UN solo
    log en Auditoría para el grupo. Devuelve cuántas se marcaron."""
    placas = sorted({p.strip().upper() for p in placas if p and p.strip()})
    if not placas:
        return 0
    with db.get_connection() as conn:
        conn.executemany(
            """INSERT INTO placas_revisadas (placa, usuario_id) VALUES (?, ?)
               ON CONFLICT(placa) DO UPDATE SET revisada_en = datetime('now', 'localtime'), usuario_id = excluded.usuario_id""",
            [(p, usuario_id) for p in placas])
    muestra = ", ".join(placas[:20]) + ("…" if len(placas) > 20 else "")
    db.registrar_log(usuario_id, "MARCAR_REVISADA", observaciones=f"{len(placas)} placa(s) marcadas como revisadas: {muestra}")
    return len(placas)


# ---------------------------------------------------------------------------
# El estudio
# ---------------------------------------------------------------------------

def _es_reciente(fecha: Optional[str], ahora: datetime) -> bool:
    if not fecha:
        return False
    try:
        return ahora - datetime.strptime(fecha[:19], "%Y-%m-%d %H:%M:%S") < timedelta(days=DIAS_DATOS_RECIENTES)
    except ValueError:
        return False


def revisar_antes_de_iniciar(placas: list, alcance: str, ahora: Optional[datetime] = None) -> dict:
    """Lo que la pantalla dice ANTES de arrancar: cuántas tienen datos de
    menos de 7 días (se omiten salvo que se marque la casilla) y, para
    JUDICIAL, cuántas necesitan primero su RGM (hace falta el nombre)."""
    ahora = ahora or datetime.now()
    placas = list(dict.fromkeys(p.strip().upper() for p in placas if p and p.strip()))
    resumen = {}
    if placas:
        with db.get_connection() as conn:
            for i in range(0, len(placas), 500):
                trozo = placas[i:i + 500]
                for f in conn.execute(
                        f"SELECT placa, rgm_en, judicial_en FROM resumen_placa WHERE placa IN ({','.join('?' * len(trozo))})",
                        trozo):
                    resumen[f["placa"]] = dict(f)
    recientes, sin_rgm_vigente = [], 0
    for p in placas:
        r = resumen.get(p) or {}
        rgm_ok = _es_reciente(r.get("rgm_en"), ahora)
        jud_ok = _es_reciente(r.get("judicial_en"), ahora)
        if (alcance == "RGM" and rgm_ok) or (alcance == "JUDICIAL" and jud_ok) or (alcance == "COMPLETO" and rgm_ok and jud_ok):
            recientes.append(p)
        if alcance == "JUDICIAL" and not (r.get("rgm_en") and ahora - datetime.strptime(r["rgm_en"][:19], "%Y-%m-%d %H:%M:%S")
                                           < timedelta(hours=db.VIGENCIA_SNAPSHOT_RGM_HORAS)):
            sin_rgm_vigente += 1
    return {"total": len(placas), "recientes": recientes, "n_recientes": len(recientes),
            "sin_rgm_para_judicial": sin_rgm_vigente}


def estudio_activo() -> Optional[dict]:
    """El estudio nuevo (con alcance) que está corriendo o pausado."""
    with db.get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM estudios_masivos WHERE alcance IS NOT NULL AND estado IN ('EN_PROGRESO', 'PAUSADO') "
            "ORDER BY id LIMIT 1").fetchone()
    return dict(fila) if fila else None


class EstudioEnMarcha(Exception):
    pass


def iniciar(placas: list, alcance: str, usuario_id: int, incluir_recientes: bool = False,
            lote: int = ESTUDIO_LOTE, pausa_min: int = ESTUDIO_PAUSA_LOTE // 60,
            descripcion: str = "", ahora: Optional[float] = None) -> dict:
    """Crea el estudio (no consulta nada todavía: lo hace paso()).
    Devuelve {"estudio_id", "total", "omitidas", "mensaje"}."""
    if alcance not in ALCANCES:
        raise db.ValorInvalidoError(f"Alcance inválido: {alcance}")
    if estudio_activo():
        raise EstudioEnMarcha("Ya hay un estudio en marcha o pausado: termínalo o cancélalo primero.")
    lote = lote if lote in LOTES_PERMITIDOS else ESTUDIO_LOTE
    pausa_min = pausa_min if pausa_min in PAUSAS_PERMITIDAS_MIN else ESTUDIO_PAUSA_LOTE // 60
    revision = revisar_antes_de_iniciar(placas, alcance)
    placas = list(dict.fromkeys(p.strip().upper() for p in placas if p and p.strip()))
    omitidas = [] if incluir_recientes else revision["recientes"]
    a_consultar = [p for p in placas if p not in set(omitidas)]
    if not a_consultar:
        return {"estudio_id": None, "total": 0, "omitidas": len(omitidas),
                "mensaje": f"No hay nada que consultar: las {len(omitidas)} ya tienen datos recientes."}
    estudio_id = db.crear_estudio(usuario_id, "estudio", "", descripcion or "", a_consultar)
    with db.get_connection() as conn:
        conn.execute(
            """UPDATE estudios_masivos SET alcance = ?, lote_tamano = ?, pausa_lote_seg = ?, espera_min = ?,
                      espera_max = ?, omitidas = ?, proximo_en = ?, lote_actual = 1, en_lote = 0, errores_seguidos = 0
               WHERE id = ?""",
            (alcance, lote, pausa_min * 60, ESTUDIO_ESPERA_MIN, ESTUDIO_ESPERA_MAX, len(omitidas),
             ahora if ahora is not None else time.time(), estudio_id))
    db.registrar_log(usuario_id, "ESTUDIO_MASIVO_INICIADO",
                      observaciones=f"Estudio #{estudio_id} · {ALCANCES[alcance]} · {len(a_consultar)} placa(s)"
                                    f"{f' · {len(omitidas)} omitida(s) por datos recientes' if omitidas else ''}"
                                    f"{f' · {descripcion}' if descripcion else ''}")
    mensaje = f"Estudio iniciado: {len(a_consultar)} placa(s) con {ALCANCES[alcance]}."
    if omitidas:
        mensaje += f" {len(omitidas)} ya tienen datos recientes, se omiten."
    if alcance == "JUDICIAL" and revision["sin_rgm_para_judicial"]:
        mensaje += (f" {revision['sin_rgm_para_judicial']} no tienen RGM reciente: primero se consulta su RGM "
                    "(hace falta el nombre del deudor).")
    _emitir_progreso(estudio_id)
    return {"estudio_id": estudio_id, "total": len(a_consultar), "omitidas": len(omitidas), "mensaje": mensaje}


def _actualizar_estudio(estudio_id: int, **campos):
    if not campos:
        return
    asignaciones = ", ".join(f"{k} = ?" for k in campos)
    with db.get_connection() as conn:
        conn.execute(f"UPDATE estudios_masivos SET {asignaciones}, actualizado_en = datetime('now', 'localtime') WHERE id = ?",
                     (*campos.values(), estudio_id))


def _item_en_curso(estudio_id: int) -> Optional[dict]:
    with db.get_connection() as conn:
        fila = conn.execute("SELECT * FROM cola_estudio WHERE estudio_id = ? AND estado = 'PROCESANDO' ORDER BY id LIMIT 1",
                            (estudio_id,)).fetchone()
    return dict(fila) if fila else None


def _siguiente_pendiente(estudio_id: int) -> Optional[dict]:
    lote = db.tomar_siguiente_lote(estudio_id, 1)
    return lote[0] if lote else None


def _resultado_de_item(item: dict, estudio: dict) -> tuple:
    """("esperando"|"ok"|"error", detalle) del ítem de rgm_cola que sigue
    este ítem del estudio. Si un RGM encadenó su Judicial, pasa a seguir
    al Judicial (RGM + JUDICIAL termina cuando termina el Judicial)."""
    import rgm_cola

    rgm = db.obtener_item_rgm(item["rgm_item_id"]) if item.get("rgm_item_id") else None
    if rgm is None:
        return "error", "No se encontró la consulta en la cola"
    if rgm["estado"] in ("PENDIENTE", "EN_CURSO"):
        return "esperando", None
    if rgm["estado"] == "ERROR":
        return "error", rgm.get("error") or "Error del portal"
    if rgm["alcance"] == "RGM" and estudio["alcance"] in ("JUDICIAL", "COMPLETO") and rgm["encadenar_judicial"]:
        with db.get_connection() as conn:
            judicial = conn.execute(
                "SELECT id FROM rgm_cola WHERE placa = ? AND alcance = 'JUDICIAL' AND id > ? ORDER BY id LIMIT 1",
                (rgm["placa"], rgm["id"])).fetchone()
            if judicial:
                conn.execute("UPDATE cola_estudio SET rgm_item_id = ? WHERE id = ?", (judicial["id"], item["id"]))
                return "esperando", None
        snap = db.obtener_ultimo_snapshot_por_fuente(rgm["placa"], "RGM")
        if snap and rgm_cola._nombre_de_snapshot_rgm(snap):
            return "esperando", None  # el Judicial se está encolando en este momento
        return "ok", "Sin nombre del deudor en el RGM: no hay Judicial que consultar"
    return "ok", None


def _terminar(estudio: dict):
    _actualizar_estudio(estudio["id"], estado="COMPLETADO", terminado_en=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        aviso_visto=0, proximo_en=None)
    db.registrar_log(estudio["admin_id"], "ESTUDIO_MASIVO_TERMINADO", observaciones=texto_fin(estudio["id"]))


def paso(ahora: Optional[float] = None, azar: Optional[random.Random] = None) -> bool:
    """
    Avanza el estudio activo UN paso. Devuelve True si cambió algo.
    - Hay una placa consultándose: si ya terminó, la cierra y programa la
      siguiente (espera de 30-60 s, o la pausa entre lotes si se completó
      el lote); 3 errores seguidos -> pausa sola.
    - No hay ninguna: si ya pasó la espera, encola la siguiente en rgm_cola
      (prioridad de estudio, la más baja). Sin pendientes -> termina.
    """
    import rgm_cola

    ahora = time.time() if ahora is None else ahora
    azar = azar or random
    estudio = estudio_activo()
    if not estudio or estudio["estado"] != "EN_PROGRESO":
        return False

    item = _item_en_curso(estudio["id"])
    if item:
        resultado, detalle = _resultado_de_item(item, estudio)
        if resultado == "esperando":
            return False
        ok = resultado == "ok"
        db.marcar_item_cola(item["id"], "COMPLETADO" if ok else "ERROR", None if ok else detalle)
        db.incrementar_contadores_estudio(estudio["id"], procesadas_delta=1, con_error_delta=0 if ok else 1)
        errores = 0 if ok else estudio["errores_seguidos"] + 1
        en_lote = estudio["en_lote"] + 1
        campos = {"errores_seguidos": errores, "en_lote": en_lote}
        if errores >= ERRORES_PARA_PAUSAR:
            campos.update(estado="PAUSADO", motivo_pausa=MOTIVO_PAUSA_PORTAL)
            _actualizar_estudio(estudio["id"], **campos)
            db.registrar_log(estudio["admin_id"], "ESTUDIO_MASIVO_PAUSADO",
                              observaciones=f"Estudio #{estudio['id']}: {MOTIVO_PAUSA_PORTAL} ({errores} errores seguidos).")
            _emitir_progreso(estudio["id"])
            return True
        if _siguiente_pendiente(estudio["id"]) is None:
            _actualizar_estudio(estudio["id"], **campos)
            _terminar(estudio)
        elif en_lote >= (estudio["lote_tamano"] or ESTUDIO_LOTE):
            campos.update(en_lote=0, lote_actual=estudio["lote_actual"] + 1,
                          proximo_en=ahora + (estudio["pausa_lote_seg"] or ESTUDIO_PAUSA_LOTE))
            _actualizar_estudio(estudio["id"], **campos)
        else:
            espera = azar.uniform(estudio["espera_min"] or ESTUDIO_ESPERA_MIN, estudio["espera_max"] or ESTUDIO_ESPERA_MAX)
            campos.update(proximo_en=ahora + espera)
            _actualizar_estudio(estudio["id"], **campos)
        _emitir_progreso(estudio["id"])
        return True

    if estudio["proximo_en"] is not None and ahora < estudio["proximo_en"]:
        return False
    siguiente = _siguiente_pendiente(estudio["id"])
    if siguiente is None:
        _terminar(estudio)
        _emitir_progreso(estudio["id"])
        return True
    respuesta = rgm_cola.solicitar_consulta(siguiente["placa"], estudio["alcance"], "estudio", estudio["admin_id"],
                                             estudio_id=estudio["id"])
    if respuesta.get("accion") == "SNAPSHOT_VIGENTE":
        # Ya tenía datos de menos de 24 h: no se toca el portal ni se espera.
        db.marcar_item_cola(siguiente["id"], "COMPLETADO")
        db.incrementar_contadores_estudio(estudio["id"], procesadas_delta=1)
        _actualizar_estudio(estudio["id"], errores_seguidos=0)
        if _siguiente_pendiente(estudio["id"]) is None:
            _terminar(estudio)
    else:
        with db.get_connection() as conn:
            conn.execute("UPDATE cola_estudio SET estado = 'PROCESANDO', rgm_item_id = ? WHERE id = ?",
                         (respuesta["item"]["id"], siguiente["id"]))
    _emitir_progreso(estudio["id"])
    return True


def pausar(estudio_id: int, usuario_id: int):
    db.cambiar_estado_estudio(estudio_id, "PAUSADO")
    _actualizar_estudio(estudio_id, motivo_pausa="Pausado a mano")
    _emitir_progreso(estudio_id)


def reanudar(estudio_id: int, usuario_id: int, ahora: Optional[float] = None):
    db.cambiar_estado_estudio(estudio_id, "EN_PROGRESO")
    _actualizar_estudio(estudio_id, motivo_pausa=None, errores_seguidos=0,
                        proximo_en=time.time() if ahora is None else ahora)
    _emitir_progreso(estudio_id)


def cancelar(estudio_id: int, usuario_id: int):
    """Detiene el estudio. Lo ya consultado se queda; la consulta que
    estaba esperando turno en la cola (sin empezar) se retira."""
    db.cambiar_estado_estudio(estudio_id, "CANCELADO")
    _actualizar_estudio(estudio_id, terminado_en=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), proximo_en=None)
    with db.get_connection() as conn:
        conn.execute("""UPDATE rgm_cola SET estado = 'ERROR', error = 'Estudio cancelado', terminado = datetime('now', 'localtime')
                        WHERE estudio_id = ? AND estado = 'PENDIENTE'""", (estudio_id,))
    db.registrar_log(usuario_id, "ESTUDIO_MASIVO_CANCELADO", observaciones=f"Estudio #{estudio_id} cancelado.")
    _emitir_progreso(estudio_id)


def priorizar(estudio_id: int, placa: str) -> str:
    return db.priorizar_placa_en_cola(estudio_id, placa)


def _fmt_mmss(segundos: float) -> str:
    segundos = max(int(math.ceil(segundos)), 0)
    return f"{segundos // 60}:{segundos % 60:02d}"


def _con_financiera(estudio_id: int) -> int:
    with db.get_connection() as conn:
        return conn.execute(
            """SELECT COUNT(DISTINCT c.placa) FROM cola_estudio c JOIN resumen_placa r ON r.placa = c.placa
               WHERE c.estudio_id = ? AND c.estado = 'COMPLETADO' AND r.procesos_financiera > 0""",
            (estudio_id,)).fetchone()[0]


def progreso(estudio_id: int, ahora: Optional[float] = None) -> Optional[dict]:
    """Todo lo que muestra la barra en vivo."""
    import rgm_cola

    ahora = time.time() if ahora is None else ahora
    e = db.obtener_estudio(estudio_id)
    if not e:
        return None
    total = e["total_placas"] or 0
    hechas = min(e["procesadas"] or 0, total)
    restantes = total - hechas
    lote = e.get("lote_tamano") or ESTUDIO_LOTE
    lotes_total = max(math.ceil(total / lote), 1) if total else 0
    lote_actual = min(e.get("lote_actual") or 1, lotes_total or 1)
    en_lote = e.get("en_lote") or 0
    item = _item_en_curso(estudio_id)
    placa_del_lote = min(en_lote + (1 if item else 0), lote) or 1
    texto = f"Lote {lote_actual} de {lotes_total} · placa {placa_del_lote} de {min(lote, total - (lote_actual - 1) * lote)}"
    espera = (e.get("proximo_en") or 0) - ahora
    if e["estado"] == "EN_PROGRESO" and not item and espera > 0 and restantes:
        texto += (f" · siguiente lote en {_fmt_mmss(espera)}" if en_lote == 0 and hechas
                  else f" · siguiente placa en {_fmt_mmss(espera)}")
    elif e["estado"] == "EN_PROGRESO" and item:
        texto += f" · consultando {item['placa']}"
        rgm = db.obtener_item_rgm(item["rgm_item_id"]) if item.get("rgm_item_id") else None
        if rgm and rgm["alcance"] == "RGM" and rgm["estado"] == "PENDIENTE" and not rgm_cola.trabajador_conectado():
            texto += " (esperando que la página Consulta esté abierta para el RGM)"
    pausas_restantes = max(lotes_total - lote_actual, 0)
    media = ((e.get("espera_min") or ESTUDIO_ESPERA_MIN) + (e.get("espera_max") or ESTUDIO_ESPERA_MAX)) / 2
    segundos = restantes * (media + SEGUNDOS_POR_CONSULTA_ESTIMADOS) + pausas_restantes * (e.get("pausa_lote_seg") or ESTUDIO_PAUSA_LOTE)
    return {
        "id": e["id"], "estado": e["estado"], "alcance": e.get("alcance"),
        "alcance_texto": ALCANCES.get(e.get("alcance") or "", "Local"),
        "total": total, "procesadas": hechas, "restantes": restantes, "con_error": e["con_error"] or 0,
        "correctas": hechas - (e["con_error"] or 0), "omitidas": e.get("omitidas") or 0,
        "pct": round(hechas * 100 / total, 1) if total else 0,
        "con_financiera": _con_financiera(estudio_id),
        "texto": texto if e["estado"] == "EN_PROGRESO" else (e.get("motivo_pausa") or "Pausado") if e["estado"] == "PAUSADO" else "",
        "resumen": f"{hechas} de {total} · quedan ~{max(math.ceil(segundos / 60), 1) if restantes else 0} min",
        "motivo_pausa": e.get("motivo_pausa"),
        "placa_actual": item["placa"] if item else None,
        "fin": texto_fin(estudio_id) if e["estado"] == "COMPLETADO" else None,
    }


def texto_fin(estudio_id: int) -> str:
    e = db.obtener_estudio(estudio_id)
    with db.get_connection() as conn:
        con_rgm = conn.execute(
            """SELECT COUNT(DISTINCT c.placa) FROM cola_estudio c JOIN resumen_placa r ON r.placa = c.placa
               WHERE c.estudio_id = ? AND c.estado = 'COMPLETADO' AND r.rgm_en IS NOT NULL""", (estudio_id,)).fetchone()[0]
    return (f"📊 Estudio terminado · {e['procesadas']} placa(s) · {con_rgm} con RGM · "
            f"🏦 {_con_financiera(estudio_id)} con demanda de la financiera · {e['con_error']} con error")


def historial(limite: int = 20) -> list:
    with db.get_connection() as conn:
        filas = conn.execute(
            """SELECT e.*, u.nombre AS admin_nombre FROM estudios_masivos e LEFT JOIN usuarios u ON u.id = e.admin_id
               ORDER BY e.id DESC LIMIT ?""", (limite,)).fetchall()
    return [{**dict(f), "alcance_texto": ALCANCES.get(f["alcance"] or "", "Local (Etapa 5)")} for f in filas]


def terminado_sin_ver() -> Optional[dict]:
    with db.get_connection() as conn:
        fila = conn.execute("SELECT id FROM estudios_masivos WHERE alcance IS NOT NULL AND estado = 'COMPLETADO' "
                            "AND aviso_visto = 0 ORDER BY id DESC LIMIT 1").fetchone()
    return {"id": fila["id"], "texto": texto_fin(fila["id"])} if fila else None


def marcar_aviso_visto():
    with db.get_connection() as conn:
        conn.execute("UPDATE estudios_masivos SET aviso_visto = 1 WHERE aviso_visto = 0")


def _emitir_progreso(estudio_id: int):
    """Barra en vivo (SSE de la web, /rgm/stream). Nunca Telegram: el bot
    no atiende este evento."""
    try:
        import nexcam_api
        datos = progreso(estudio_id)
        if datos:
            nexcam_api.broadcast("estudio.progreso", datos)
    except Exception:  # noqa: BLE001 -- la barra nunca tumba el estudio
        pass


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

COLUMNAS_EXCEL = ["Placa", "Grado", "Vehículo", "Fecha ingreso", "Acreedor", "Deudor", "Documento",
                  "Procesos de la financiera", "Radicado", "Juzgado", "Ciudad", "Última actuación",
                  "Total procesos", "Fecha RGM", "Fecha Judicial"]


def filas_excel(placas: list) -> list:
    """Una fila por placa con lo pedido (Prompt 10 punto 5). Deudor y
    documento: la ruta que la usa ya es solo Admin. Los procesos de la
    financiera van separados por " | " dentro de la misma celda."""
    import camara

    filas = []
    for placa in placas:
        v = db.buscar_placa(placa) or {"placa": placa}
        rgm = _leer_json(db.obtener_ultimo_snapshot_por_fuente(placa, "RGM"))
        snap_rgm = db.obtener_ultimo_snapshot_por_fuente(placa, "RGM")
        snap_jud = db.obtener_ultimo_snapshot_por_fuente(placa, "JUDICIAL")
        procesos = procesos_marcados(placa) if snap_jud else []
        fin = [p for p in procesos if p.get("coincide_acreedor")]
        deudor = rgm.get("deudor_garante") or {}
        vehiculo = " ".join(str(x) for x in (v.get("marca"), v.get("linea"), v.get("modelo")) if x)
        filas.append([
            placa,
            camara.grado_efectivo(v.get("fecha_ingreso"), v.get("grado_asignado")) if v.get("fecha_ingreso") else "",
            vehiculo,
            (v.get("fecha_ingreso") or "")[:10],
            _acreedor_para_excel(placa, rgm, v),
            deudor.get("nombre") or v.get("deudor_nombre") or "",
            deudor.get("documento") or v.get("deudor_documento") or "",
            len(fin),
            " | ".join(p.get("radicado") or "" for p in fin),
            " | ".join((p.get("despacho") or "").strip() for p in fin),
            " | ".join(p.get("departamento") or "" for p in fin),
            " | ".join(p.get("fecha_ultima_actuacion") or "" for p in fin),
            len(procesos),
            (snap_rgm["creado_en"][:16] if snap_rgm else ""),
            (snap_jud["creado_en"][:16] if snap_jud else ""),
        ])
    return filas


def _acreedor_para_excel(placa: str, rgm: dict, v: dict) -> str:
    """El del RGM (normalizado) o, sin RGM, el de la carga "(según carga)"."""
    import acreedores

    if db.obtener_ultimo_snapshot_por_fuente(placa, "RGM"):
        return acreedores.normalizar(acreedor_de_rgm(rgm)) or ""
    carga = acreedores.normalizar(v.get("banco"))
    return acreedores.texto_acreedor(carga, "carga") or ""


def generar_excel(placas: list, titulo: str = "Estudio masivo", columnas: Optional[list] = None,
                  filas: Optional[list] = None) -> bytes:
    import openpyxl
    from openpyxl.styles import Font

    libro = openpyxl.Workbook()
    hoja = libro.active
    hoja.title = titulo[:31]
    hoja.append(columnas or COLUMNAS_EXCEL)
    for celda in hoja[1]:
        celda.font = Font(bold=True)
    for fila in (filas if filas is not None else filas_excel(placas)):
        # Radicados y documentos siempre como texto (nunca número).
        hoja.append([str(x) if isinstance(x, str) else x for x in fila])
    for col in hoja.columns:
        ancho = max(len(str(c.value or "")) for c in col)
        hoja.column_dimensions[col[0].column_letter].width = min(max(ancho + 2, 8), 60)
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


# ---------------------------------------------------------------------------
# Hilo del servidor
# ---------------------------------------------------------------------------

_hilo = None


def _pruebas_activas() -> bool:
    return os.environ.get("NEXORA_PRUEBAS") == "1" or "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def arrancar_hilo(intervalo: float = 2.0):
    """Corre paso() cada `intervalo` segundos mientras viva el servidor.
    Nunca bajo pytest (las pruebas llaman paso() con reloj simulado)."""
    global _hilo
    if _pruebas_activas() or (_hilo and _hilo.is_alive()):
        return

    def bucle():
        while True:
            try:
                paso()
            except Exception as e:  # noqa: BLE001
                print(f"AVISO: estudio masivo: {e}")
            time.sleep(intervalo)

    _hilo = threading.Thread(target=bucle, name="estudio-masivo", daemon=True)
    _hilo.start()
