"""
acreedores.py
Prompt 21c punto 3: PLACAS DIVIDIDAS POR ACREEDOR.

- Acreedor normalizado: "BANCO FINANDINA S.A. BIC" y "FINANDINA" -> Finandina,
  "RCI COLOMBIA S.A. COMPAÑIA DE FINANCIAMIENTO" -> RCI, etc. Sale de una
  tabla de equivalencias EDITABLE (acreedores_equivalencias: "si el
  nombre contiene X, es Y"); el texto original del RGM se guarda siempre
  (resumen_placa.acreedor_original). Sin equivalencia: el nombre limpio
  (sin S.A., BIC, puntos...) con mayúscula inicial.
- Se actualiza con cada RGM que llega (estudio_masivo.actualizar_resumen)
  y, si cambia la tabla, se recalcula todo.
- Conteos por acreedor, placas de un acreedor y su Excel.

Acreedor, deudor y documento son SOLO de Admin: nunca a un Operador ni a la
app NEXCAM (nexcam_db._vehiculo_para_app es una lista blanca y no los tiene).
"""

import re
from typing import Optional

import database as db

SIN_RGM = "__sin__"          # sin acreedor: ni RGM ni banco de la carga
RGM_SIN_ACREEDOR = "__ninguno__"  # RGM consultado pero sin acreedor (sin prenda)
ETIQUETA_SIN_RGM = "Sin acreedor"
SEGUN_CARGA = "(según carga)"

# Prompt 21d: el acreedor que vale. El RGM SIEMPRE manda (si hay RGM, es
# el suyo, aunque no traiga acreedor); si no hay RGM, el banco que vino
# en la carga, normalizado con la misma tabla. Sobre `r` = resumen_placa.
EXPR_ACREEDOR = "(CASE WHEN r.rgm_en IS NOT NULL THEN r.acreedor ELSE r.acreedor_carga END)"
EXPR_FUENTE = ("(CASE WHEN r.rgm_en IS NOT NULL THEN (CASE WHEN r.acreedor IS NOT NULL THEN 'rgm' END) "
               "WHEN r.acreedor_carga IS NOT NULL THEN 'carga' END)")
ETIQUETA_RGM_SIN_ACREEDOR = "RGM sin acreedor"

# (el nombre contiene..., se muestra como...). Primero las más largas.
EQUIVALENCIAS_INICIALES = (
    ("FINANDINA", "Finandina"),
    ("RCI", "RCI"),
    ("GM FINANCIAL", "GM Financial"),
    ("GMAC", "GM Financial"),
    ("GM", "GM Financial"),
    ("DAVIVIENDA", "Davivienda"),
    ("BANCOLOMBIA", "Bancolombia"),
    ("SUFI", "Bancolombia"),
    ("BANCO W", "Banco W"),
    ("SANTANDER", "Santander"),
    ("BANCO DE BOGOTA", "Banco de Bogotá"),
    ("OCCIDENTE", "Banco de Occidente"),
    ("BANCO POPULAR", "Banco Popular"),
    ("AV VILLAS", "AV Villas"),
    ("CAJA SOCIAL", "Banco Caja Social"),
    ("BBVA", "BBVA"),
    ("BILBAO VIZCAYA", "BBVA"),
    ("CARROFACIL", "Carrofacil"),
    ("CHEVYPLAN", "Chevyplan"),
    ("FINANZAUTO", "Finanzauto"),
    ("TOYOTA", "Toyota Financial"),
    ("MOVIAVAL", "Moviaval"),
)

# Prompt 21d: las que llegaron después (bases que ya tenían la tabla).
EQUIVALENCIAS_NUEVAS_21D = (("BILBAO VIZCAYA", "BBVA"), ("CARROFACIL", "Carrofacil"))

TABLA_SQL = """
CREATE TABLE IF NOT EXISTS acreedores_equivalencias (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    contiene   TEXT NOT NULL UNIQUE,
    nombre     TEXT NOT NULL,
    creado_en  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""


def _clave(texto: Optional[str]) -> str:
    import judicial_directo

    return judicial_directo.normalizar_nombre_financiero(texto)


def _equivalencias(conn=None) -> list:
    if conn is None:
        with db.get_connection() as c:
            return _equivalencias(c)
    try:
        filas = [dict(f) for f in conn.execute("SELECT id, contiene, nombre FROM acreedores_equivalencias")]
    except Exception:  # noqa: BLE001 -- la tabla llega en la migración siguiente
        return []
    filas.sort(key=lambda f: (-len(f["contiene"]), f["contiene"]))
    return filas


def normalizar(texto: Optional[str], equivalencias: Optional[list] = None) -> Optional[str]:
    """Nombre corto del acreedor, o None si no hay texto."""
    clave = _clave(texto)
    if not clave:
        return None
    for eq in (equivalencias if equivalencias is not None else _equivalencias()):
        patron = _clave(eq["contiene"])
        if patron and re.search(rf"(^| ){re.escape(patron)}( |$)", clave):
            return eq["nombre"]
    conectores = {"DE", "DEL", "LA", "LAS", "LOS", "Y", "E"}
    return " ".join(p.lower() if p in conectores and i else p if len(p) <= 3 else p.capitalize()
                    for i, p in enumerate(clave.split()))


def recalcular_todos() -> int:
    """Vuelve a normalizar el acreedor (del RGM y de la carga) de todas las
    placas (al cambiar la tabla de equivalencias). Devuelve cuántas
    cambiaron."""
    eqs = _equivalencias()
    cambios = 0
    with db.get_connection() as conn:
        columnas = {f["name"] for f in conn.execute("PRAGMA table_info(resumen_placa)")}
        con_carga = "acreedor_carga" in columnas
        sql = ("SELECT placa, acreedor_original, acreedor" + (", banco_original, acreedor_carga" if con_carga else "")
               + " FROM resumen_placa")
        for f in conn.execute(sql).fetchall():
            nuevo = normalizar(f["acreedor_original"], eqs)
            nuevo_carga = normalizar(f["banco_original"], eqs) if con_carga else None
            if nuevo != f["acreedor"] or (con_carga and nuevo_carga != f["acreedor_carga"]):
                if con_carga:
                    conn.execute("UPDATE resumen_placa SET acreedor = ?, acreedor_carga = ? WHERE placa = ?",
                                 (nuevo, nuevo_carga, f["placa"]))
                else:
                    conn.execute("UPDATE resumen_placa SET acreedor = ? WHERE placa = ?", (nuevo, f["placa"]))
                cambios += 1
    return cambios


def actualizar_carga(placas: Optional[list] = None) -> int:
    """Prompt 21d: copia a resumen_placa el banco que vino en la carga
    (vehiculos.banco, texto tal cual) y su nombre normalizado. Sin `placas`,
    todas las que tienen banco. Devuelve cuántas filas tocó."""
    eqs = _equivalencias()
    with db.get_connection() as conn:
        if placas is None:
            filas = conn.execute("SELECT placa, banco FROM vehiculos WHERE TRIM(COALESCE(banco, '')) <> ''").fetchall()
        else:
            filas = []
            placas = list(dict.fromkeys(p.strip().upper() for p in placas if p))
            for i in range(0, len(placas), 500):
                trozo = placas[i:i + 500]
                filas += conn.execute(f"SELECT placa, banco FROM vehiculos WHERE placa IN ({','.join('?' * len(trozo))})",
                                      trozo).fetchall()
        for f in filas:
            banco = (f["banco"] or "").strip() or None
            conn.execute(
                """INSERT INTO resumen_placa (placa, banco_original, acreedor_carga) VALUES (?, ?, ?)
                   ON CONFLICT(placa) DO UPDATE SET banco_original = excluded.banco_original,
                                                    acreedor_carga = excluded.acreedor_carga""",
                (f["placa"], banco, normalizar(banco, eqs)))
    return len(filas)


# ---------------------------------------------------------------------------
# Tabla editable
# ---------------------------------------------------------------------------

def listar_equivalencias() -> list:
    with db.get_connection() as conn:
        filas = [dict(f) for f in conn.execute("SELECT * FROM acreedores_equivalencias ORDER BY nombre, contiene")]
        usos = dict(conn.execute(f"SELECT {EXPR_ACREEDOR} AS a, COUNT(*) FROM resumen_placa r WHERE {EXPR_ACREEDOR} IS NOT NULL "
                                 "GROUP BY a").fetchall())
    for f in filas:
        f["placas"] = usos.get(f["nombre"], 0)
    return filas


def guardar_equivalencia(contiene: str, nombre: str, usuario_id: int, equivalencia_id: Optional[int] = None) -> int:
    contiene = _clave(contiene)
    nombre = (nombre or "").strip()
    if not contiene or not nombre:
        raise db.ValorInvalidoError("Escribe qué contiene el nombre y cómo se debe mostrar.")
    with db.get_connection() as conn:
        try:
            if equivalencia_id:
                conn.execute("UPDATE acreedores_equivalencias SET contiene = ?, nombre = ? WHERE id = ?",
                             (contiene, nombre, equivalencia_id))
            else:
                conn.execute("INSERT INTO acreedores_equivalencias (contiene, nombre) VALUES (?, ?)", (contiene, nombre))
        except Exception as e:
            if "UNIQUE" in str(e):
                raise db.ValorInvalidoError(f"Ya hay una equivalencia para «{contiene}».")
            raise
    cambios = recalcular_todos()
    db.registrar_log(usuario_id, "ACREEDOR_EQUIVALENCIA",
                     observaciones=f"«{contiene}» → {nombre} ({cambios} placa(s) cambiaron de acreedor).")
    return cambios


def borrar_equivalencia(equivalencia_id: int, usuario_id: int) -> int:
    with db.get_connection() as conn:
        fila = conn.execute("SELECT contiene, nombre FROM acreedores_equivalencias WHERE id = ?", (equivalencia_id,)).fetchone()
        if fila is None:
            raise db.RegistroNoEncontradoError("Esa equivalencia no existe.")
        conn.execute("DELETE FROM acreedores_equivalencias WHERE id = ?", (equivalencia_id,))
    cambios = recalcular_todos()
    db.registrar_log(usuario_id, "ACREEDOR_EQUIVALENCIA",
                     observaciones=f"Se quitó «{fila['contiene']}» → {fila['nombre']} ({cambios} placa(s) cambiaron).")
    return cambios


# ---------------------------------------------------------------------------
# Conteos y listas
# ---------------------------------------------------------------------------

def etiqueta(clave: str) -> str:
    return {SIN_RGM: ETIQUETA_SIN_RGM, RGM_SIN_ACREEDOR: ETIQUETA_RGM_SIN_ACREEDOR}.get(clave, clave)


def condicion_sql(acreedor: str) -> tuple:
    """Condición sobre `r` (resumen_placa con LEFT JOIN) para un acreedor."""
    if acreedor == SIN_RGM:
        return "r.rgm_en IS NULL AND r.acreedor_carga IS NULL", []
    if acreedor == RGM_SIN_ACREEDOR:
        return "r.rgm_en IS NOT NULL AND r.acreedor IS NULL", []
    return f"{EXPR_ACREEDOR} = ?", [acreedor]


def contar(where: str = "e.estado = 'activo'", params: Optional[list] = None) -> list:
    """[{"clave", "nombre", "n", "n_rgm", "n_carga"}] de mayor a menor, con
    "RGM sin acreedor" (si hay) y "Sin acreedor" al final. `n` cuenta las
    dos fuentes (Prompt 21d: "N por RGM · M según carga"). `where`/`params`:
    filtros de la lista sobre `e` = resumen_estudio (estudio_masivo._where
    sin el acreedor). Prompt 27 A2: la clave y la fuente ya vienen
    calculadas en resumen_estudio (con índice), sin unir tablas."""
    params = params or []
    with db.get_connection() as conn:
        filas = conn.execute(
            f"""SELECT e.acreedor_clave AS clave,
                       COUNT(*) AS n,
                       SUM(e.acreedor_fuente = 'rgm') AS n_rgm,
                       SUM(e.acreedor_fuente = 'carga') AS n_carga
                FROM resumen_estudio e
                WHERE {where} GROUP BY clave""", params).fetchall()
    con_nombre = sorted((f for f in filas if f["clave"] not in (SIN_RGM, RGM_SIN_ACREEDOR)),
                        key=lambda f: (-f["n"], f["clave"]))
    resto = [f for clave in (RGM_SIN_ACREEDOR, SIN_RGM) for f in filas if f["clave"] == clave]
    return [{"clave": f["clave"], "nombre": etiqueta(f["clave"]), "n": f["n"], "n_rgm": int(f["n_rgm"] or 0),
             "n_carga": int(f["n_carga"] or 0)} for f in con_nombre + resto]


def detalle_fuentes(a: dict) -> str:
    """"N por RGM · M según carga" (vacío para las tarjetas sin nombre)."""
    if a["clave"] in (SIN_RGM, RGM_SIN_ACREEDOR):
        return ""
    partes = []
    if a["n_rgm"]:
        partes.append(f"{a['n_rgm']} por RGM")
    if a["n_carga"]:
        partes.append(f"{a['n_carga']} según carga")
    return " · ".join(partes)


def placas_de(acreedor: str, limite: Optional[int] = None, desde: int = 0) -> tuple:
    """(filas, total) de las placas activas de un acreedor, más recientes
    primero. Cada fila: placa, fecha_ingreso, grado, vehículo."""
    import camara

    # Prompt 27 A2: se filtra y ordena en resumen_estudio (índice por
    # acreedor); solo las filas que salen se unen con vehiculos.
    params = [acreedor]
    donde = "WHERE e.estado = 'activo' AND e.acreedor_clave = ?"
    with db.get_connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM resumen_estudio e {donde}", params).fetchone()[0]
        sql = f"""SELECT v.placa, v.fecha_ingreso, v.grado_asignado, v.marca, v.linea, v.modelo, r.rgm_en,
                         r.procesos_financiera, v.deudor_nombre, v.deudor_documento,
                         {EXPR_ACREEDOR} AS acreedor, {EXPR_FUENTE} AS fuente
                  FROM resumen_estudio e JOIN vehiculos v ON v.placa = e.placa
                  LEFT JOIN resumen_placa r ON r.placa = e.placa
                  {donde} ORDER BY e.fecha_ingreso DESC, e.placa"""
        if limite:
            sql += f" LIMIT {int(limite)} OFFSET {int(desde)}"
        filas = [dict(f) for f in conn.execute(sql, params)]
    for f in filas:
        f["grado"] = camara.grado_efectivo(f["fecha_ingreso"], f.get("grado_asignado"))
        f["vehiculo"] = " ".join(str(x) for x in (f.get("marca"), f.get("linea"), f.get("modelo")) if x)
        f["acreedor_texto"] = texto_acreedor(f.get("acreedor"), f.get("fuente"))
    return filas, total


def texto_acreedor(acreedor: Optional[str], fuente: Optional[str]) -> Optional[str]:
    if not acreedor:
        return None
    return f"{acreedor} {SEGUN_CARGA}" if fuente == "carga" else acreedor


def acreedor_por_placa(placas: list) -> dict:
    """{placa: "Finandina" | "Finandina (según carga)"} (las que tienen
    acreedor: el del RGM, o si no hay RGM, el de la carga)."""
    placas = [p for p in placas if p]
    if not placas:
        return {}
    with db.get_connection() as conn:
        return {f["placa"]: texto_acreedor(f["acreedor"], f["fuente"]) for f in conn.execute(
            f"""SELECT r.placa, {EXPR_ACREEDOR} AS acreedor, {EXPR_FUENTE} AS fuente FROM resumen_placa r
                WHERE {EXPR_ACREEDOR} IS NOT NULL AND r.placa IN ({','.join('?' * len(placas))})""", placas)}


def ultima_vez_vista(placas: list) -> dict:
    """{placa: recibido_en} de la última lectura NEXCAM exacta de cada placa."""
    vistas = {}
    with db.get_connection() as conn:
        for i in range(0, len(placas), 500):
            trozo = placas[i:i + 500]
            for f in conn.execute(
                    f"SELECT placa, MAX(recibido_en) AS ultima FROM nexcam_avistamientos "
                    f"WHERE placa IN ({','.join('?' * len(trozo))}) GROUP BY placa", trozo):
                vistas[f["placa"]] = f["ultima"]
    return vistas


COLUMNAS_EXCEL = ["Placa", "Grado", "Vehículo", "Acreedor", "Fecha ingreso", "Última vez vista", "Deudor",
                  "Documento", "Procesos de la financiera", "Fecha RGM"]


def excel_de(acreedor: str) -> bytes:
    """Excel de un acreedor (solo Admin): placa, grado, vehículo, fecha
    ingreso, última vez vista (NEXCAM), deudor y documento, procesos de la
    financiera y fecha del RGM."""
    import json

    import estudio_masivo

    filas, _total = placas_de(acreedor)
    vistas = ultima_vez_vista([f["placa"] for f in filas])
    datos = []
    for f in filas:
        snap = db.obtener_ultimo_snapshot_por_fuente(f["placa"], "RGM")
        deudor = {}
        if snap:
            try:
                deudor = (json.loads(snap["datos"] or "{}").get("deudor_garante") or {})
            except ValueError:
                deudor = {}
        if not snap:  # sin RGM: lo que vino en la carga
            deudor = {"nombre": f.get("deudor_nombre"), "documento": f.get("deudor_documento")}
        datos.append([
            f["placa"], f["grado"], f["vehiculo"], f["acreedor_texto"] or etiqueta(acreedor),
            (f["fecha_ingreso"] or "")[:10], (vistas.get(f["placa"]) or "")[:16],
            deudor.get("nombre") or "", deudor.get("documento") or "",
            f.get("procesos_financiera") or 0, (f.get("rgm_en") or "")[:16],
        ])
    return estudio_masivo.generar_excel([], titulo=etiqueta(acreedor), columnas=COLUMNAS_EXCEL, filas=datos)
