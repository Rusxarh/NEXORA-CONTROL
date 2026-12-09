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

SIN_RGM = "__sin__"          # placas sin RGM
RGM_SIN_ACREEDOR = "__ninguno__"  # RGM consultado pero sin acreedor (sin prenda)
ETIQUETA_SIN_RGM = "Sin RGM"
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
    ("CHEVYPLAN", "Chevyplan"),
    ("FINANZAUTO", "Finanzauto"),
    ("TOYOTA", "Toyota Financial"),
    ("MOVIAVAL", "Moviaval"),
)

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
    """Vuelve a normalizar el acreedor de todas las placas con RGM (al
    cambiar la tabla de equivalencias). Devuelve cuántas cambiaron."""
    eqs = _equivalencias()
    cambios = 0
    with db.get_connection() as conn:
        filas = conn.execute("SELECT placa, acreedor_original, acreedor FROM resumen_placa").fetchall()
        for f in filas:
            nuevo = normalizar(f["acreedor_original"], eqs)
            if nuevo != f["acreedor"]:
                conn.execute("UPDATE resumen_placa SET acreedor = ? WHERE placa = ?", (nuevo, f["placa"]))
                cambios += 1
    return cambios


# ---------------------------------------------------------------------------
# Tabla editable
# ---------------------------------------------------------------------------

def listar_equivalencias() -> list:
    with db.get_connection() as conn:
        filas = [dict(f) for f in conn.execute("SELECT * FROM acreedores_equivalencias ORDER BY nombre, contiene")]
        usos = dict(conn.execute("SELECT acreedor, COUNT(*) FROM resumen_placa WHERE acreedor IS NOT NULL GROUP BY acreedor").fetchall())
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
        return "r.rgm_en IS NULL", []
    if acreedor == RGM_SIN_ACREEDOR:
        return "r.rgm_en IS NOT NULL AND r.acreedor IS NULL", []
    return "r.acreedor = ?", [acreedor]


def contar(where: str = "v.estado = 'activo'", params: Optional[list] = None) -> list:
    """[{"clave", "nombre", "n"}] de mayor a menor, con "Sin RGM" (y "RGM
    sin acreedor" si hay) al final. `where`/`params`: filtros de la lista
    (estudio_masivo._where sin el acreedor)."""
    params = params or []
    with db.get_connection() as conn:
        filas = conn.execute(
            f"""SELECT CASE WHEN r.rgm_en IS NULL THEN '{SIN_RGM}'
                            WHEN r.acreedor IS NULL THEN '{RGM_SIN_ACREEDOR}' ELSE r.acreedor END AS clave,
                       COUNT(*) AS n
                FROM vehiculos v
                LEFT JOIN resumen_placa r ON r.placa = v.placa
                LEFT JOIN placas_revisadas pr ON pr.placa = v.placa
                WHERE {where} GROUP BY clave""", params).fetchall()
    con_nombre = sorted((f for f in filas if f["clave"] not in (SIN_RGM, RGM_SIN_ACREEDOR)),
                        key=lambda f: (-f["n"], f["clave"]))
    resto = [f for clave in (RGM_SIN_ACREEDOR, SIN_RGM) for f in filas if f["clave"] == clave]
    return [{"clave": f["clave"], "nombre": etiqueta(f["clave"]), "n": f["n"]} for f in con_nombre + resto]


def placas_de(acreedor: str, limite: Optional[int] = None, desde: int = 0) -> tuple:
    """(filas, total) de las placas activas de un acreedor, más recientes
    primero. Cada fila: placa, fecha_ingreso, grado, vehículo."""
    import camara

    cond, params = condicion_sql(acreedor)
    base = f"""FROM vehiculos v LEFT JOIN resumen_placa r ON r.placa = v.placa
               WHERE v.estado = 'activo' AND {cond}"""
    with db.get_connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        sql = f"""SELECT v.placa, v.fecha_ingreso, v.grado_asignado, v.marca, v.linea, v.modelo, r.rgm_en,
                         r.procesos_financiera {base} ORDER BY v.fecha_ingreso DESC, v.placa"""
        if limite:
            sql += f" LIMIT {int(limite)} OFFSET {int(desde)}"
        filas = [dict(f) for f in conn.execute(sql, params)]
    for f in filas:
        f["grado"] = camara.grado_efectivo(f["fecha_ingreso"], f.get("grado_asignado"))
        f["vehiculo"] = " ".join(str(x) for x in (f.get("marca"), f.get("linea"), f.get("modelo")) if x)
    return filas, total


def acreedor_por_placa(placas: list) -> dict:
    """{placa: acreedor normalizado} (las que tienen RGM con acreedor)."""
    placas = [p for p in placas if p]
    if not placas:
        return {}
    with db.get_connection() as conn:
        return {f["placa"]: f["acreedor"] for f in conn.execute(
            f"SELECT placa, acreedor FROM resumen_placa WHERE acreedor IS NOT NULL AND placa IN ({','.join('?' * len(placas))})",
            placas)}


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


COLUMNAS_EXCEL = ["Placa", "Grado", "Vehículo", "Fecha ingreso", "Última vez vista", "Deudor", "Documento",
                  "Procesos de la financiera", "Fecha RGM"]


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
        datos.append([
            f["placa"], f["grado"], f["vehiculo"], (f["fecha_ingreso"] or "")[:10],
            (vistas.get(f["placa"]) or "")[:16],
            deudor.get("nombre") or "", deudor.get("documento") or "",
            f.get("procesos_financiera") or 0, (f.get("rgm_en") or "")[:16],
        ])
    return estudio_masivo.generar_excel([], titulo=etiqueta(acreedor), columnas=COLUMNAS_EXCEL, filas=datos)
