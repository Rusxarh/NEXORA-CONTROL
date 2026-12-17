"""
nexcam_db.py
Capa de datos para la integración de NEXCAM (cámara lectora de placas en
Android) con NEXORA-CONTROL — FASE 1.

Mismo patrón que database.py: tablas nuevas con prefijo `nexcam_`,
migraciones aditivas sobre MasterPlacas.db, nunca sobre `usuarios`/
`vehiculos` directamente. Especificación de referencia (solo lectura, no
se modifica): C:\\...\\NEXORA\\NEXCAM\\mock-api\\server.js + datos.js.

Decisiones de diseño registradas aquí (no silenciosas):
- Prompt 11 punto 1: el "cambió desde `since`" sale de
  `vehiculos.actualizado_en` (con índice), que se pone en CADA escritura
  de la fila (ver database._migrar_actualizado_en_vehiculos y sus
  triggers). Antes se derivaba de fecha_ingreso/fecha_baja/logs con
  placa_afectada, y la carga por archivo (fechas históricas, un solo log
  sin placa) dejaba fuera de la sincronización a casi toda la base.
- El Grado Operativo de un Operador también puede hacer que una placa
  entre o salga de su vista SOLO por el paso del calendario, sin que la
  fila cambie en absoluto (camara.calcular_grado_placa es función del
  tiempo). `placas_cambiadas_desde` lo resuelve detectando cuándo el umbral de
  15/30 días de una placa activa cae dentro de (since, ahora].
"""

import base64
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import camara
import database as db

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

# Solo carros, 3 letras + 3 números exactos (igual que RE_PLACA en
# mock-api/datos.js). La app NO conoce motos ni el formato más amplio que
# acepta el resto de NEXORA (vehiculos.PATRON_PLACA): una placa que no
# cumpla este patrón estricto simplemente no se sincroniza a los teléfonos.
RE_PLACA_NEXCAM = re.compile(r"^[A-Z]{3}[0-9]{3}$")
GLOB_PLACA_NEXCAM = "[A-Z][A-Z][A-Z][0-9][0-9][0-9]"

# Letras que el OCR confunde aunque diga estar seguro (igual que GEMELOS
# en datos.js).
GEMELOS = (("O", "Q", "D"), ("0",))

TOKEN_TTL_HORAS = 12
FORMATO_FECHA = "%Y-%m-%d %H:%M:%S"

# "En línea" (Hoy y NEXCAM -> Teléfonos, mismo campo d["online"] para los
# dos): último latido (/api/operator/status), upload o camera/state hace
# menos de esto. autenticar() ya actualiza last_seen en CUALQUIER llamada
# autenticada (plates/upload/operator-status/camera-state), así que no
# hace falta distinguir el tipo de llamada aquí, solo el tiempo.
VENTANA_EN_LINEA_SEGUNDOS = 2 * 60

# Carpeta de fotos, configurable por variable de entorno (igual patrón que
# NEXCAM_DATOS/DIAS_FOTOS en server.js). No se versiona (ver .gitignore).
import os  # noqa: E402  (después de las constantes por legibilidad)

NEXCAM_FOTOS_DIR = Path(
    os.environ.get("NEXCAM_FOTOS_DIR", str(Path(__file__).parent / "datos_nexcam" / "fotos"))
)
# Prompt 6 punto 7: "al menos 180 días" -- verificado que podar_fotos()
# no se llama en ningún lado hoy (no hay limpieza automática corriendo),
# pero si alguna vez se programa, su piso por defecto debe cumplir esto.
DIAS_RETENCION_FOTOS = int(os.environ.get("NEXCAM_DIAS_FOTOS", "180"))

_RE_RUTA_FOTO = re.compile(r"^(\d{4}-\d{2}-\d{2})/([\w.-]+\.jpg)$")


def normalizar_placa(valor: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (valor or "").upper())


# ---------------------------------------------------------------------------
# Errores (con `code`/`status`, el mismo vocabulario que el contrato HTTP)
# ---------------------------------------------------------------------------

class ErrorNexcamAPI(Exception):
    def __init__(self, code: str, message: str, status: int = 401):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


# ---------------------------------------------------------------------------
# Esquema
# ---------------------------------------------------------------------------

SCHEMA_NEXCAM_SQL = """
CREATE TABLE IF NOT EXISTS nexcam_dispositivos (
    device_uuid   TEXT PRIMARY KEY,
    android_id    TEXT,
    brand         TEXT,
    model         TEXT,
    os_version    TEXT,
    app_version   TEXT,
    authorized    INTEGER NOT NULL DEFAULT 0,
    revoked       INTEGER NOT NULL DEFAULT 0,
    last_seen     TEXT,
    pending       INTEGER NOT NULL DEFAULT 0,
    user_name     TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    cam_modelo      TEXT,
    cam_perfil      TEXT,
    cam_resolucion  TEXT,
    cam_lecturas_s  REAL,
    cam_ms_cuadro   REAL,
    cam_actualizado TEXT
);

CREATE TABLE IF NOT EXISTS nexcam_tokens (
    token_hash    TEXT PRIMARY KEY,
    usuario_id    INTEGER NOT NULL,
    rol           TEXT NOT NULL,
    nombre        TEXT NOT NULL,
    device_uuid   TEXT,
    creado_en     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    expira_en     TEXT NOT NULL,
    ended_code    TEXT,
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);

CREATE TABLE IF NOT EXISTS nexcam_avistamientos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    placa         TEXT NOT NULL,
    leida         TEXT,
    match_type    TEXT,
    en_lista      INTEGER NOT NULL DEFAULT 0,
    motivo        TEXT,
    confidence    REAL,
    sharpness     REAL,
    frames        INTEGER,
    source        TEXT,
    lat           REAL,
    lng           REAL,
    ts            INTEGER,
    recibido_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    device_uuid   TEXT,
    usuario_id    INTEGER,
    operador      TEXT,
    foto_placa    TEXT,
    foto_vehiculo TEXT,
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);
CREATE INDEX IF NOT EXISTS idx_nexcam_avist_placa ON nexcam_avistamientos (placa);
CREATE INDEX IF NOT EXISTS idx_nexcam_avist_leida ON nexcam_avistamientos (leida);
CREATE INDEX IF NOT EXISTS idx_nexcam_avist_ts    ON nexcam_avistamientos (ts);
-- Prompt 6b punto 3: resumen_avistamientos_hoy/avistamientos_en_lista_hoy
-- (la página "Hoy") filtran con `recibido_en LIKE 'AAAA-MM-DD%'` -- sin
-- este índice era un recorrido completo de la tabla en cada carga.
CREATE INDEX IF NOT EXISTS idx_nexcam_avist_recibido ON nexcam_avistamientos (recibido_en);

CREATE TABLE IF NOT EXISTS nexcam_confusiones (
    leido TEXT NOT NULL,
    real  TEXT NOT NULL,
    n     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (leido, real)
);

CREATE TABLE IF NOT EXISTS nexcam_feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    leida       TEXT,
    real        TEXT,
    signo       INTEGER,
    ts          INTEGER,
    operador    TEXT,
    device_uuid TEXT,
    creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Fila única (id=1): resultado del último cruce "lista del día vs.
-- historial" (ver vehiculos.carga_masiva_procesar). No es historial -- solo
-- el más reciente, para la pestaña "Ya vistas" del panel (FASE 2).
CREATE TABLE IF NOT EXISTS nexcam_ultimo_cruce (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    datos     TEXT NOT NULL,
    creado_en TEXT NOT NULL
);
"""


def inicializar_nexcam_db():
    """Crea las tablas nexcam_ si no existen. Seguro llamarla varias veces."""
    with db.get_connection() as conn:
        conn.executescript(SCHEMA_NEXCAM_SQL)
    _migrar_columnas_camara()
    _migrar_recuadro_placa()
    _migrar_correccion()


# App 0.6.2: datos TÉCNICOS de la cámara de cada teléfono (NEXCAM → Teléfonos).
# Nada personal: modelo, perfil de lectura, resolución, lecturas/s, ms por cuadro.
COLUMNAS_CAMARA = {
    "cam_modelo": "TEXT",
    "cam_perfil": "TEXT",
    "cam_resolucion": "TEXT",
    "cam_lecturas_s": "REAL",
    "cam_ms_cuadro": "REAL",
    "cam_actualizado": "TEXT",
}
# App 0.6.3: desglose de ms por cuadro (medianas) y lecturas/s medidas y pedidas
# por la calibración, para comparar teléfonos.
COLUMNAS_CAMARA_063 = {
    "cam_ms_conversion": "REAL",
    "cam_ms_giro": "REAL",
    "cam_ms_detector": "REAL",
    "cam_ms_ocr": "REAL",
    "cam_lecturas_medidas": "REAL",
    "cam_lecturas_pedidas": "REAL",
    "cam_escala": "REAL",
}
# App 0.6.3.1: reinicios del análisis (vigilante de la cámara) y temperatura
# del teléfono (PowerManager: −1 no lo informa, 0 normal … 6 a punto de apagarse).
COLUMNAS_CAMARA_0631 = {
    "cam_reinicios_analisis": "INTEGER",
    "cam_termico": "INTEGER",
}
PERFILES_CAMARA = ("normal", "detalle", "rapida", "respaldo")
_RE_RESOLUCION = re.compile(r"^\d{2,5}x\d{2,5}$")


def _migrar_columnas_camara():
    """Aditiva e idempotente; copia de la base antes, solo si falta alguna columna."""
    with db.get_connection() as conn:
        existentes = {f["name"] for f in conn.execute("PRAGMA table_info(nexcam_dispositivos)")}
    todas = {**COLUMNAS_CAMARA, **COLUMNAS_CAMARA_063, **COLUMNAS_CAMARA_0631}
    faltan = [c for c in todas if c not in existentes]
    if not faltan:
        return
    if any(c in COLUMNAS_CAMARA for c in faltan):
        version = "0.6.2"
    elif any(c in COLUMNAS_CAMARA_063 for c in faltan):
        version = "0.6.3"
    else:
        version = "0.6.3.1"
    db.respaldar_base(f"antes-camara-telefonos-{version}")
    with db.get_connection() as conn:
        for columna in faltan:
            conn.execute(f"ALTER TABLE nexcam_dispositivos ADD COLUMN {columna} {todas[columna]}")


# Prompt 29 (entrenar el detector de placas): desde ahora cada lectura puede
# traer DÓNDE está la placa en la foto del vehículo (px de la foto enviada),
# cuánto hay que girar la foto para verla derecha (grados en sentido
# ANTIHORARIO: 0, 90, 180, 270; el modo casco la guarda de lado) y el zoom.
# Todo opcional: los teléfonos que no lo mandan siguen igual.
COLUMNAS_RECUADRO = {
    "placa_x": "INTEGER",
    "placa_y": "INTEGER",
    "placa_ancho": "INTEGER",
    "placa_alto": "INTEGER",
    "foto_rotacion": "INTEGER",
    "zoom": "REAL",
}


def _migrar_recuadro_placa():
    """Aditiva e idempotente (columnas nuevas que aceptan vacío); copia de la base antes."""
    with db.get_connection() as conn:
        existentes = {f["name"] for f in conn.execute("PRAGMA table_info(nexcam_avistamientos)")}
    faltan = [c for c in COLUMNAS_RECUADRO if c not in existentes]
    if not faltan:
        return
    db.respaldar_base("antes-recuadro-placa-prompt29")
    with db.get_connection() as conn:
        for columna in faltan:
            conn.execute(f"ALTER TABLE nexcam_avistamientos ADD COLUMN {columna} {COLUMNAS_RECUADRO[columna]}")


# Prompt 30 (NEXCAM 0.6.5): la votación del teléfono puede CORREGIR una placa que
# ya avisó (leyó JVY815 y, con más cuadros, resultó JVV815). La app manda la
# lectura nueva con `reemplaza` (la placa vieja) y `reemplazaTs` (su ts): NEXORA
# cambia ESA fila en vez de sumar otra. En `corregida_de` queda la primera
# lectura (nada se pierde).
COLUMNA_CORRECCION = {"corregida_de": "TEXT"}


def _migrar_correccion():
    """Aditiva e idempotente (columna nueva que acepta vacío); copia de la base antes."""
    with db.get_connection() as conn:
        existentes = {f["name"] for f in conn.execute("PRAGMA table_info(nexcam_avistamientos)")}
    faltan = [c for c in COLUMNA_CORRECCION if c not in existentes]
    if not faltan:
        return
    db.respaldar_base("antes-correccion-placa-prompt30")
    with db.get_connection() as conn:
        for columna in faltan:
            conn.execute(f"ALTER TABLE nexcam_avistamientos ADD COLUMN {columna} {COLUMNA_CORRECCION[columna]}")


def datos_de_correccion(cuerpo: dict) -> Optional[dict]:
    """`reemplaza` + `reemplazaTs` de la app (0.6.5), validados; None si no es una corrección."""
    if not isinstance(cuerpo, dict) or not cuerpo.get("reemplaza"):
        return None
    vieja = normalizar_placa(cuerpo.get("reemplaza"))
    ts = _entero(cuerpo.get("reemplazaTs"), 1, 10**14)
    if not RE_PLACA_NEXCAM.match(vieja or "") or ts is None:
        return None
    return {"placa": vieja, "ts": ts}


def datos_de_foto(cuerpo: dict) -> dict:
    """
    Lo que manda la app (opcional) sobre la foto del vehículo, validado:
    placaRecuadro {x, y, ancho, alto} en px, rotacion (0/90/180/270) y zoom (1-10).
    Un valor raro se ignora (nunca rechaza la lectura).
    """
    out = {}
    caja = cuerpo.get("placaRecuadro") if isinstance(cuerpo, dict) else None
    if isinstance(caja, dict):
        vals = {k: _entero(caja.get(k), 0, 20000) for k in ("x", "y", "ancho", "alto")}
        if all(v is not None for v in vals.values()) and vals["ancho"] > 0 and vals["alto"] > 0:
            out.update(placa_x=vals["x"], placa_y=vals["y"], placa_ancho=vals["ancho"], placa_alto=vals["alto"])
    rot = _entero(cuerpo.get("rotacion"), 0, 270) if isinstance(cuerpo, dict) else None
    if rot in (0, 90, 180, 270):
        out["foto_rotacion"] = rot
    zoom = cuerpo.get("zoom") if isinstance(cuerpo, dict) else None
    if isinstance(zoom, (int, float)) and not isinstance(zoom, bool) and 1 <= zoom <= 10:
        out["zoom"] = round(float(zoom), 2)
    return out


def _entero(valor, minimo: int, maximo: int) -> Optional[int]:
    if isinstance(valor, bool) or not isinstance(valor, (int, float)) or valor != int(valor):
        return None
    n = int(valor)
    return n if minimo <= n <= maximo else None


def _numero(valor, maximo: float) -> Optional[float]:
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    return round(n, 1) if 0 <= n <= maximo else None


def guardar_datos_camara(device_uuid: str, datos) -> bool:
    """
    Lo que manda la app 0.6.2 junto con el latido (/api/operator/status).
    Lista blanca y validación: lo que no cumple se guarda como vacío; si no
    llega nada válido, no se toca la fila. Devuelve True si guardó algo.
    """
    if not isinstance(datos, dict):
        return False
    modelo = datos.get("modelo")
    modelo = modelo.strip()[:80] if isinstance(modelo, str) and modelo.strip() else None
    perfil = datos.get("perfil") if datos.get("perfil") in PERFILES_CAMARA else None
    resolucion = datos.get("resolucion")
    resolucion = resolucion if isinstance(resolucion, str) and _RE_RESOLUCION.match(resolucion) else None
    lecturas = _numero(datos.get("lecturas_s"), 30)
    ms = _numero(datos.get("ms_cuadro"), 10_000)
    # 0.6.3 (opcionales: la app 0.6.2 no los manda y quedan vacíos).
    desglose = tuple(_numero(datos.get(k), 10_000) for k in ("ms_conversion", "ms_giro", "ms_detector", "ms_ocr"))
    medidas = _numero(datos.get("lecturas_medidas"), 30)
    pedidas = _numero(datos.get("lecturas_pedidas"), 30)
    escala = datos.get("escala")
    escala = float(escala) if isinstance(escala, (int, float)) and 0.5 <= escala <= 1 else None
    # 0.6.3.1 (opcionales).
    reinicios = _entero(datos.get("reinicios_analisis"), 0, 1_000_000)
    termico = _entero(datos.get("termico"), -1, 6)
    if all(v is None for v in (modelo, perfil, resolucion, lecturas, ms, *desglose, medidas, pedidas, reinicios)):
        return False
    with db.get_connection() as conn:
        conn.execute(
            """UPDATE nexcam_dispositivos SET cam_modelo = ?, cam_perfil = ?, cam_resolucion = ?,
               cam_lecturas_s = ?, cam_ms_cuadro = ?, cam_ms_conversion = ?, cam_ms_giro = ?,
               cam_ms_detector = ?, cam_ms_ocr = ?, cam_lecturas_medidas = ?, cam_lecturas_pedidas = ?,
               cam_escala = ?, cam_reinicios_analisis = ?, cam_termico = ?, cam_actualizado = ? WHERE device_uuid = ?""",
            (modelo, perfil, resolucion, lecturas, ms, *desglose, medidas, pedidas, escala, reinicios, termico,
             datetime.now().strftime(FORMATO_FECHA), device_uuid),
        )
    return True


# ---------------------------------------------------------------------------
# Dispositivos
# ---------------------------------------------------------------------------

def _fila_dispositivo(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    d["authorized"] = bool(d["authorized"])
    d["revoked"] = bool(d["revoked"])
    ultimo = d.get("last_seen")
    d["online"] = bool(ultimo and (datetime.now() - datetime.strptime(ultimo, FORMATO_FECHA)) < timedelta(seconds=VENTANA_EN_LINEA_SEGUNDOS))
    return d


def obtener_dispositivo(device_uuid: str) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM nexcam_dispositivos WHERE device_uuid = ?", (device_uuid,)
        ).fetchone()
        return _fila_dispositivo(row)


def descripcion_dispositivo(device_uuid: str) -> Optional[str]:
    """
    "marca modelo" del teléfono, o None si no hay registro -- la misma
    idea que arma mock-api/server.js a partir de brand/model del
    dispositivo. Lo usan los eventos que el bot de Telegram muestra en la
    cámara en vivo (camera.started/stopped, detection.hit): sin este
    campo, el bot cae siempre al "Teléfono" genérico.
    """
    dispositivo = obtener_dispositivo(device_uuid)
    if not dispositivo:
        return None
    texto = f"{dispositivo.get('brand') or ''} {dispositivo.get('model') or ''}".strip()
    return texto or None


def listar_dispositivos() -> list:
    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM nexcam_dispositivos ORDER BY created_at DESC").fetchall()
        return [_fila_dispositivo(r) for r in rows]


def registrar_dispositivo(device_uuid: str, android_id=None, brand=None, model=None,
                           os_version=None, app_version=None) -> tuple:
    """
    Da de alta (o re-registra) un teléfono. Devuelve (dispositivo, es_nuevo).
    Nunca autoriza por sí mismo: authorized/revoked quedan intactos si el
    dispositivo ya existía (igual que devices.upsert en datos.js).
    """
    ahora = datetime.now().strftime(FORMATO_FECHA)
    with db.get_connection() as conn:
        existente = conn.execute(
            "SELECT device_uuid FROM nexcam_dispositivos WHERE device_uuid = ?", (device_uuid,)
        ).fetchone()
        es_nuevo = existente is None
        if es_nuevo:
            conn.execute(
                """INSERT INTO nexcam_dispositivos
                   (device_uuid, android_id, brand, model, os_version, app_version, last_seen, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (device_uuid, android_id, brand, model, os_version, app_version, ahora, ahora),
            )
        else:
            conn.execute(
                """UPDATE nexcam_dispositivos SET android_id = ?, brand = ?, model = ?,
                   os_version = ?, app_version = ?, last_seen = ? WHERE device_uuid = ?""",
                (android_id, brand, model, os_version, app_version, ahora, device_uuid),
            )
    return obtener_dispositivo(device_uuid), es_nuevo


def autorizar_dispositivo(device_uuid: str) -> Optional[dict]:
    """Autoriza un teléfono (acción de Admin; la ruta HTTP/UI es FASE 2)."""
    with db.get_connection() as conn:
        cur = conn.execute(
            "UPDATE nexcam_dispositivos SET authorized = 1, revoked = 0 WHERE device_uuid = ?",
            (device_uuid,),
        )
        if cur.rowcount == 0:
            return None
    return obtener_dispositivo(device_uuid)


def revocar_dispositivo(device_uuid: str) -> Optional[dict]:
    """
    Revoca un teléfono y cierra TODAS sus sesiones activas (DEVICE_REVOKED):
    la próxima llamada autenticada de ese teléfono recibe ese código y la
    app debe borrar sus datos locales (contrato HTTP, no se hace aquí).
    """
    with db.get_connection() as conn:
        cur = conn.execute(
            "UPDATE nexcam_dispositivos SET authorized = 0, revoked = 1 WHERE device_uuid = ?",
            (device_uuid,),
        )
        if cur.rowcount == 0:
            return None
        conn.execute(
            "UPDATE nexcam_tokens SET ended_code = 'DEVICE_REVOKED' WHERE device_uuid = ? AND ended_code IS NULL",
            (device_uuid,),
        )
    return obtener_dispositivo(device_uuid)


def marcar_pendientes(device_uuid: str, pending: int):
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE nexcam_dispositivos SET pending = ?, last_seen = ? WHERE device_uuid = ?",
            (pending, datetime.now().strftime(FORMATO_FECHA), device_uuid),
        )


# ---------------------------------------------------------------------------
# Autenticación: login / tokens
# ---------------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def iniciar_sesion(username: str, password: str, device_uuid: Optional[str]) -> dict:
    """
    Login de la app NEXCAM contra la tabla `usuarios` real (independiente
    de la sesión-cookie del dashboard web: aquí siempre se emite un Bearer
    token nuevo, ligado al teléfono).

    Decisión explícita (distinta del mock-api, donde Admin se salta el
    chequeo de dispositivo): aquí TODO rol -- Admin incluido -- requiere un
    `device_uuid` ya registrado y autorizado. Es un cambio deliberado
    pedido para esta integración ("Admin también puede entrar a la app si
    el teléfono está autorizado"), documentado para poder revisarlo.
    """
    import usuarios  # import perezoso: evita el ciclo usuarios -> (nada) -> nexcam_db

    usuario = db.obtener_usuario_por_username(username)
    if usuario is None or usuario["estado"] != "activo" or not usuarios.verificar_password(password, usuario["password_hash"]):
        raise ErrorNexcamAPI("BAD_CREDENTIALS", "Usuario o contraseña incorrectos.", 401)

    if not device_uuid:
        raise ErrorNexcamAPI("DEVICE_UNKNOWN", "Dispositivo no registrado.", 403)
    dispositivo = obtener_dispositivo(device_uuid)
    if dispositivo is None:
        raise ErrorNexcamAPI("DEVICE_UNKNOWN", "Dispositivo no registrado.", 403)
    if not dispositivo["authorized"]:
        raise ErrorNexcamAPI("DEVICE_NOT_AUTHORIZED", "Dispositivo pendiente de autorización.", 403)

    if usuario["rol"] == "Operador":
        usuario = camara.sincronizar_estado_camara(usuario["id"]) or usuario
        if (usuario.get("estado_camara") or "ACTIVA") == "SUSPENDIDA":
            raise ErrorNexcamAPI("CAMERA_SUSPENDED", "CAMARA está suspendida para este usuario.", 403)

    # Una sola sesión activa por teléfono (igual que tokens.endAllOf en el mock).
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE nexcam_tokens SET ended_code = 'SESSION_REPLACED' WHERE device_uuid = ? AND ended_code IS NULL",
            (device_uuid,),
        )
        marcar_pendientes.__wrapped__ = None  # no-op: evita un lint de "unused" en algunos linters

    token = secrets.token_hex(32)
    expira_en = (datetime.now() + timedelta(hours=TOKEN_TTL_HORAS)).strftime(FORMATO_FECHA)
    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO nexcam_tokens (token_hash, usuario_id, rol, nombre, device_uuid, expira_en)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (_hash_token(token), usuario["id"], usuario["rol"], usuario["nombre"], device_uuid, expira_en),
        )
        conn.execute(
            "UPDATE nexcam_dispositivos SET user_name = ? WHERE device_uuid = ?",
            (usuario["nombre"], device_uuid),
        )

    return {
        "token": token,
        "expires_at": expira_en,
        "user": {"id": usuario["id"], "name": usuario["nombre"], "role": usuario["rol"]},
    }


def autenticar(token: Optional[str], device_uuid: Optional[str]) -> dict:
    """
    Valida un Bearer token. Devuelve {usuario_id, rol, nombre, device_uuid,
    token_hash}. Lanza ErrorNexcamAPI con el `code` exacto del contrato.
    """
    if not token:
        raise ErrorNexcamAPI("UNAUTHORIZED", "No autenticado.", 401)
    th = _hash_token(token)
    with db.get_connection() as conn:
        fila = conn.execute("SELECT * FROM nexcam_tokens WHERE token_hash = ?", (th,)).fetchone()
    if fila is None:
        raise ErrorNexcamAPI("UNAUTHORIZED", "No autenticado.", 401)
    sesion = dict(fila)

    if sesion["ended_code"]:
        _borrar_token(th)
        mensaje = "Dispositivo revocado." if sesion["ended_code"] == "DEVICE_REVOKED" else "La sesión fue cerrada."
        raise ErrorNexcamAPI(sesion["ended_code"], mensaje, 401)

    if datetime.now() > datetime.strptime(sesion["expira_en"], FORMATO_FECHA):
        _borrar_token(th)
        raise ErrorNexcamAPI("TOKEN_EXPIRED", "La sesión venció.", 401)

    if sesion["device_uuid"] and sesion["device_uuid"] != (device_uuid or sesion["device_uuid"]):
        pass  # ver chequeo real abajo (se deja explícito para no comparar contra sí mismo)

    if device_uuid is not None and sesion["device_uuid"] and device_uuid != sesion["device_uuid"]:
        raise ErrorNexcamAPI("DEVICE_MISMATCH", "El token pertenece a otro dispositivo.", 401)

    if sesion["device_uuid"]:
        dispositivo = obtener_dispositivo(sesion["device_uuid"])
        if dispositivo is None or not dispositivo["authorized"]:
            _borrar_token(th)
            raise ErrorNexcamAPI("DEVICE_REVOKED", "Dispositivo no autorizado.", 401)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE nexcam_dispositivos SET last_seen = ? WHERE device_uuid = ?",
                (datetime.now().strftime(FORMATO_FECHA), sesion["device_uuid"]),
            )

    return {
        "usuario_id": sesion["usuario_id"],
        "rol": sesion["rol"],
        "nombre": sesion["nombre"],
        "device_uuid": sesion["device_uuid"],
        "token_hash": th,
    }


def _borrar_token(token_hash: str):
    with db.get_connection() as conn:
        conn.execute("DELETE FROM nexcam_tokens WHERE token_hash = ?", (token_hash,))


def cerrar_sesion(token_hash: str):
    _borrar_token(token_hash)


def purgar_tokens_vencidos():
    ahora = datetime.now().strftime(FORMATO_FECHA)
    with db.get_connection() as conn:
        conn.execute("DELETE FROM nexcam_tokens WHERE expira_en < ?", (ahora,))


# ---------------------------------------------------------------------------
# Placas para la app (sync completa e incremental, filtrada por Grado Operativo)
# ---------------------------------------------------------------------------

def _ms_de_texto_fecha(valor: Optional[str]) -> Optional[int]:
    if not valor:
        return None
    return int(datetime.strptime(str(valor)[:19], FORMATO_FECHA).timestamp() * 1000)


# Prompt 11 punto 1: solo las columnas que la app usa (antes SELECT *: con
# 108.700 placas traía también deudor/direcciones/etc. para descartarlas) y
# `updated_at` calculado en SQL desde actualizado_en (antes un strptime en
# Python por fila). 'utc' convierte la hora local guardada a epoch, igual
# que datetime.timestamp() sobre una fecha local.
_COLUMNAS_APP = """placa, observaciones, estado, fecha_ingreso, marca, linea, color, modelo, tipo_servicio,
    CAST(strftime('%s', COALESCE(actualizado_en, fecha_baja, fecha_ingreso), 'utc') AS INTEGER) * 1000 AS updated_ms"""
_FROM_APP = f"FROM vehiculos WHERE tipo_vehiculo = 'carro' AND placa GLOB '{GLOB_PLACA_NEXCAM}'"

# Grado Operativo -> días mínimos de antigüedad de la placa (mismos cortes
# que camara.calcular_grado_placa, Prompt 21c: 0-90 -> 1, 91-180 -> 2,
# más de 180 -> 3).
_DIAS_MINIMOS_POR_GRADO = {1: 0, 2: camara.GRADO_1_HASTA_DIAS + 1, 3: camara.GRADO_2_HASTA_DIAS + 1}
# Placa SIN grado puesto a mano (sigue por tiempo).
_SIN_GRADO_MANUAL = "COALESCE(grado_asignado, 0) NOT IN (1, 2, 3)"


def _vehiculo_para_app(row) -> dict:
    """Lista blanca de campos que salen hacia la app (nunca banco/deudor/
    documento/direcciones/acreedor/radicado/procesos). `updated_at` es
    vehiculos.actualizado_en en ms (Prompt 11 punto 1)."""
    return {
        "placa": row["placa"],
        "motivo": row["observaciones"] or "",
        "activo": row["estado"] == "activo",
        "updated_at": row["updated_ms"],
        "marca": row["marca"],
        "linea": row["linea"],
        "color": row["color"],
        "modelo": row["modelo"],
        # Prompt 2b: la app YA lee tipo_servicio (app/src/services/db.js:
        # `p.tipo_servicio || p.servicio`) -- el RGM lo completa
        # (rgm_cola._actualizar_vehiculo_desde_rgm).
        "tipo_servicio": row["tipo_servicio"],
    }


def _dias_minimos_para(usuario: Optional[dict]) -> Optional[int]:
    """Días mínimos de antigüedad que el usuario puede ver: 0 = todas
    (Admin o Grado 1), None = ninguna (Operador sin grado válido -- igual
    que camara.operador_puede_trabajar_placa, que devuelve False)."""
    if usuario is None or usuario["rol"] == "Admin":
        return 0
    grado = camara.GRADO_A_NUMERO.get(usuario.get("grado_operativo"))
    return _DIAS_MINIMOS_POR_GRADO.get(grado) if grado else None


def _filtro_grado_sql(dias_minimos: Optional[int], hoy: Optional[datetime] = None) -> tuple:
    """(condición SQL, parámetros) equivalente a _visible_para sobre
    fecha_ingreso, para filtrar en SQL y no en Python fila por fila.
    Antigüedad en días de CALENDARIO (como calcular_grado_placa):
    (hoy - fecha(ingreso)).days >= N  <=>  fecha_ingreso < (hoy - N + 1)."""
    if dias_minimos is None:
        return "0 = 1", []
    if dias_minimos == 0:
        return "1 = 1", []
    limite = ((hoy or datetime.now()).date() - timedelta(days=dias_minimos - 1)).isoformat()
    # Prompt 21c (camara.grado_efectivo): si tiene grado puesto a mano,
    # manda ese; si no, el de su tiempo en la lista.
    grado = _GRADO_POR_DIAS_MINIMOS.get(dias_minimos, 3)
    return (f"((grado_asignado IN (1, 2, 3) AND grado_asignado >= ?) OR ({_SIN_GRADO_MANUAL} AND fecha_ingreso < ?))",
            [grado, limite])


_GRADO_POR_DIAS_MINIMOS = {dias: grado for grado, dias in _DIAS_MINIMOS_POR_GRADO.items()}


def _visible_para(usuario: Optional[dict], fecha_ingreso, grado_asignado=None) -> bool:
    if usuario is None or usuario["rol"] == "Admin":
        return True
    return camara.operador_puede_trabajar_placa(usuario.get("grado_operativo"), fecha_ingreso,
                                                grado_asignado=grado_asignado)


def _paginar(sql: str, params: list, limite: Optional[int], despues_de: Optional[str]) -> tuple:
    """Páginas opcionales por cursor (placa): solo si `limite` viene. Sin
    `limite` devuelve todo, como siempre (la app 0.6.0 no pide páginas)."""
    if not limite:
        return sql, params
    if despues_de:
        sql += " AND placa > ?"
        params = [*params, normalizar_placa(despues_de)]
    return sql + " ORDER BY placa LIMIT ?", [*params, int(limite)]


def placas_activas_para_app(usuario: Optional[dict], limite: Optional[int] = None,
                            despues_de: Optional[str] = None) -> list:
    """Primera sincronización (`since` ausente/0): solo activas, filtradas por grado."""
    condicion, params = _condicion_activas(usuario)
    sql, params = _paginar(f"SELECT {_COLUMNAS_APP} {_FROM_APP} AND {condicion}", params, limite, despues_de)
    with db.get_connection() as conn:
        return [_vehiculo_para_app(f) for f in conn.execute(sql, params)]


def _condicion_activas(usuario: Optional[dict]) -> tuple:
    grado_sql, grado_params = _filtro_grado_sql(_dias_minimos_para(usuario))
    return f"(estado = 'activo' AND {grado_sql})", grado_params


def _condicion_cambiadas_desde(since_ms: int, usuario: Optional[dict]) -> tuple:
    """
    Sincronización incremental: placas cuya fila cambió desde `since_ms`
    (actualizado_en >= since, con índice; `>=` y no `>` porque la columna
    guarda segundos: repetir una placa del mismo segundo es inofensivo
    -- la app hace upsert -- y perderla no), MÁS las activas que entraron
    al filtro de Grado Operativo del Operador solo por el paso del
    calendario (su umbral de 15/30 días cayó dentro de (since, ahora]).
    Las dadas de baja salen siempre (activo=false) para que el teléfono
    deje de alertarlas. Admin: sin filtro de grado.
    """
    desde_dt = datetime.fromtimestamp(since_ms / 1000)
    ahora_dt = datetime.now()
    dias_minimos = _dias_minimos_para(usuario)
    grado_sql, grado_params = _filtro_grado_sql(dias_minimos, ahora_dt)

    condiciones = [f"(actualizado_en >= ? AND (estado != 'activo' OR {grado_sql}))"]
    params = [desde_dt.strftime(FORMATO_FECHA), *grado_params]
    if dias_minimos:
        # Umbral = medianoche de (fecha de ingreso + N días). Cae en
        # (desde, ahora]  <=>  fecha de ingreso en (desde - N, ahora - N]
        # contando días de calendario.
        primer_dia = ((desde_dt - timedelta(days=dias_minimos)).date() + timedelta(days=1)).isoformat()
        dia_tope = ((ahora_dt - timedelta(days=dias_minimos)).date() + timedelta(days=1)).isoformat()
        condiciones.append(f"(estado = 'activo' AND {_SIN_GRADO_MANUAL} AND fecha_ingreso >= ? AND fecha_ingreso < ?)")
        params += [primer_dia, dia_tope]

    return f"({' OR '.join(condiciones)})", params


def placas_cambiadas_desde(since_ms: int, usuario: Optional[dict], limite: Optional[int] = None,
                           despues_de: Optional[str] = None) -> list:
    """Ver _condicion_cambiadas_desde."""
    condicion, params = _condicion_cambiadas_desde(since_ms, usuario)
    sql, params = _paginar(f"SELECT {_COLUMNAS_APP} {_FROM_APP} AND {condicion}", params, limite, despues_de)
    with db.get_connection() as conn:
        return [_vehiculo_para_app(f) for f in conn.execute(sql, params)]


def contar_placas_para_app(since_ms: int, usuario: Optional[dict]) -> int:
    """App 0.6.1: cuántas placas trae en total una sincronización (completa
    si since_ms es 0, incremental si no), con el MISMO filtro que las dos
    funciones de arriba -- para que el teléfono muestre "Sincronizando N
    de M". Solo se calcula en la primera página."""
    if since_ms:
        condicion, params = _condicion_cambiadas_desde(since_ms, usuario)
    else:
        condicion, params = _condicion_activas(usuario)
    with db.get_connection() as conn:
        return conn.execute(f"SELECT COUNT(*) {_FROM_APP} AND {condicion}", params).fetchone()[0]


# ---------------------------------------------------------------------------
# Fotos
# ---------------------------------------------------------------------------

def _fecha_col(ts_ms: Optional[int]) -> str:
    momento = datetime.fromtimestamp((ts_ms or int(datetime.now().timestamp() * 1000)) / 1000)
    return momento.strftime("%Y-%m-%d")


def guardar_foto(b64: Optional[str], ts_ms: Optional[int], nombre: str) -> Optional[str]:
    """Guarda una foto en base64 en disco y devuelve su ruta relativa
    (AAAA-MM-DD/nombre.jpg), o None si no había foto. Igual límite de
    tamaño (6 MB en base64) que guardarFoto en datos.js."""
    if not isinstance(b64, str) or not b64 or len(b64) > 6_000_000:
        return None
    dia = _fecha_col(ts_ms)
    carpeta = NEXCAM_FOTOS_DIR / dia
    carpeta.mkdir(parents=True, exist_ok=True)
    relativa = f"{dia}/{nombre}.jpg"
    (carpeta / f"{nombre}.jpg").write_bytes(base64.b64decode(b64))
    return relativa


def ruta_foto_segura(url: str) -> Optional[Path]:
    """Valida `url` contra path traversal (igual que rutaFoto en datos.js):
    solo AAAA-MM-DD/archivo.jpg, nunca '..' ni rutas absolutas."""
    m = _RE_RUTA_FOTO.match((url or "").lstrip("/").removeprefix("fotos/"))
    if not m:
        return None
    ruta = NEXCAM_FOTOS_DIR / m.group(1) / m.group(2)
    return ruta if ruta.is_file() else None


def podar_fotos(dias: int = DIAS_RETENCION_FOTOS) -> int:
    """Borra carpetas de fotos más viejas que `dias` días. Los datos del
    avistamiento (fila en nexcam_avistamientos) se conservan siempre."""
    import shutil

    if not NEXCAM_FOTOS_DIR.is_dir():
        return 0
    limite = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d")
    borradas = 0
    for carpeta in NEXCAM_FOTOS_DIR.iterdir():
        if carpeta.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", carpeta.name) and carpeta.name < limite:
            shutil.rmtree(carpeta, ignore_errors=True)
            borradas += 1
    return borradas


# ---------------------------------------------------------------------------
# Avistamientos
# ---------------------------------------------------------------------------

def registrar_avistamiento(sesion: dict, placa_raw: str, leida_raw: Optional[str], match_type, confidence,
                            sharpness, frames, source, lat, lng, ts_ms, snapshot_b64, vehicle_b64,
                            foto: Optional[dict] = None, correccion: Optional[dict] = None) -> dict:
    placa = normalizar_placa(placa_raw)
    if not RE_PLACA_NEXCAM.match(placa):
        raise ErrorNexcamAPI("INVALID_PLATE", "Placa inválida.", 422)

    ts = int(ts_ms) if ts_ms else int(datetime.now().timestamp() * 1000)

    # Prueba real con el teléfono: si el servidor se demoró (ver el fix de
    # broadcast() en nexcam_api.py), la app se rinde a los 12 s y reintenta
    # el mismo POST -- pero NEXORA ya lo había guardado la primera vez.
    # Mismo (device_uuid, placa, ts) exacto = el mismo avistamiento: se
    # devuelve la fila que ya existe (mismo id, "ok" igual), sin insertar
    # de nuevo ni volver a contarlo en "Coincidencias de hoy". El llamador
    # (nexcam_api.detections_upload) usa "_ya_existia" para tampoco volver
    # a avisar por Telegram ni a encolar RGM otra vez.
    with db.get_connection() as conn:
        fila_existente = conn.execute(
            "SELECT id FROM nexcam_avistamientos WHERE device_uuid = ? AND placa = ? AND ts = ?",
            (sesion["device_uuid"], placa, ts),
        ).fetchone()
    if fila_existente:
        existente = obtener_avistamiento(fila_existente["id"])
        existente["_ya_existia"] = True
        return existente

    vehiculo = db.buscar_placa(placa)
    en_lista = bool(vehiculo and vehiculo["estado"] == "activo")
    motivo = vehiculo["observaciones"] if en_lista else None

    # Prompt 30: corrección de una lectura de ESTE teléfono que ya llegó → se cambia esa fila.
    # Si no está (se perdió, o nunca se subió), la lectura entra como nueva.
    if correccion:
        with db.get_connection() as conn:
            vieja = conn.execute(
                "SELECT id, en_lista, foto_placa, foto_vehiculo FROM nexcam_avistamientos WHERE device_uuid = ? AND placa = ? AND ts = ?",
                (sesion["device_uuid"], correccion["placa"], correccion["ts"]),
            ).fetchone()
        if vieja:
            return _corregir_avistamiento(
                vieja, correccion["placa"], placa, leida_raw, match_type, en_lista, motivo, confidence, sharpness,
                frames, source, ts, snapshot_b64, vehicle_b64, foto,
            )

    with db.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO nexcam_avistamientos
               (placa, leida, match_type, en_lista, motivo, confidence, sharpness, frames, source,
                lat, lng, ts, device_uuid, usuario_id, operador)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (placa, normalizar_placa(leida_raw) or placa, match_type, int(en_lista), motivo, confidence,
             sharpness, frames, source, lat, lng, ts, sesion["device_uuid"], sesion["usuario_id"], sesion["nombre"]),
        )
        avistamiento_id = cur.lastrowid

    # Prompt 29: recuadro de la placa, giro de la foto y zoom (si la app los manda).
    extra = {k: v for k, v in (foto or {}).items() if k in COLUMNAS_RECUADRO}
    if extra:
        with db.get_connection() as conn:
            asignaciones = ", ".join(f"{k} = ?" for k in extra)
            conn.execute(f"UPDATE nexcam_avistamientos SET {asignaciones} WHERE id = ?", (*extra.values(), avistamiento_id))

    foto_placa = guardar_foto(snapshot_b64, ts, f"{avistamiento_id}_{placa}_placa")
    foto_vehiculo = guardar_foto(vehicle_b64, ts, f"{avistamiento_id}_{placa}_vehiculo")
    if foto_placa or foto_vehiculo:
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE nexcam_avistamientos SET foto_placa = ?, foto_vehiculo = ? WHERE id = ?",
                (foto_placa, foto_vehiculo, avistamiento_id),
            )

    resultado = obtener_avistamiento(avistamiento_id)
    resultado["_ya_existia"] = False
    return resultado


def _corregir_avistamiento(vieja, placa_vieja: str, placa: str, leida_raw, match_type, en_lista: bool, motivo,
                           confidence, sharpness, frames, source, ts: int, snapshot_b64, vehicle_b64,
                           foto: Optional[dict]) -> dict:
    """Prompt 30: la misma fila pasa a la placa corregida (y al ts nuevo: si la app reenvía
    la corrección, la reconoce como ya recibida). `corregida_de` guarda la PRIMERA lectura."""
    avistamiento_id = vieja["id"]
    extra = {k: v for k, v in (foto or {}).items() if k in COLUMNAS_RECUADRO}
    with db.get_connection() as conn:
        conn.execute(
            f"""UPDATE nexcam_avistamientos
               SET placa = ?, leida = ?, match_type = ?, en_lista = ?, motivo = ?, confidence = ?,
                   sharpness = ?, frames = ?, source = ?, ts = ?, corregida_de = COALESCE(corregida_de, ?)
                   {''.join(f', {k} = ?' for k in extra)}
               WHERE id = ?""",
            (placa, normalizar_placa(leida_raw) or placa, match_type, int(en_lista), motivo, confidence,
             sharpness, frames, source, ts, placa_vieja, *extra.values(), avistamiento_id),
        )
    # Prompt 32: la corrección NO guarda otra copia de la foto con el nombre nuevo (quedaban
    # N_MYL071_* y N_WYL071_* del mismo carro): si la fila ya tiene foto, se sigue usando esa.
    foto_placa = None if vieja["foto_placa"] else guardar_foto(snapshot_b64, ts, f"{avistamiento_id}_{placa}_placa")
    foto_vehiculo = None if vieja["foto_vehiculo"] else guardar_foto(vehicle_b64, ts, f"{avistamiento_id}_{placa}_vehiculo")
    if foto_placa or foto_vehiculo:
        # La fila no tenía foto: se guarda la que trae la corrección.
        with db.get_connection() as conn:
            conn.execute(
                """UPDATE nexcam_avistamientos SET foto_placa = COALESCE(?, foto_placa),
                   foto_vehiculo = COALESCE(?, foto_vehiculo) WHERE id = ?""",
                (foto_placa, foto_vehiculo, avistamiento_id),
            )
    resultado = obtener_avistamiento(avistamiento_id)
    resultado["_ya_existia"] = False
    resultado["_corregida"] = True
    resultado["_estaba_en_lista"] = bool(vieja["en_lista"])
    return resultado


def _fila_avistamiento(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    d["snapshot"] = f"/fotos/{d['foto_placa']}" if d.get("foto_placa") else None
    d["vehiculo"] = f"/fotos/{d['foto_vehiculo']}" if d.get("foto_vehiculo") else None
    return d


def obtener_avistamiento(avistamiento_id: int) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM nexcam_avistamientos WHERE id = ?", (avistamiento_id,)).fetchone()
        return _fila_avistamiento(row)


def resumen_avistamientos_hoy() -> dict:
    """FASE 7 ('Hoy'): leídas hoy y cuántas coincidieron con la lista,
    usando la fecha local de Colombia (recibido_en ya se guarda en hora
    local, igual que el resto de la base)."""
    hoy = datetime.now().strftime("%Y-%m-%d")
    with db.get_connection() as conn:
        fila = conn.execute(
            """SELECT COUNT(*) AS leidas, SUM(en_lista) AS coincidencias
               FROM nexcam_avistamientos WHERE recibido_en LIKE ?""",
            (f"{hoy}%",),
        ).fetchone()
        return {"leidas": fila["leidas"] or 0, "coincidencias": fila["coincidencias"] or 0}


def avistamientos_en_lista_hoy(limite: int = 20) -> list:
    hoy = datetime.now().strftime("%Y-%m-%d")
    with db.get_connection() as conn:
        filas = conn.execute(
            """SELECT * FROM nexcam_avistamientos WHERE en_lista = 1 AND recibido_en LIKE ?
               ORDER BY id DESC LIMIT ?""",
            (f"{hoy}%", limite),
        ).fetchall()
        return [_fila_avistamiento(f) for f in filas]


def avistamientos_recientes(n: int = 200, offset: int = 0) -> list:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM nexcam_avistamientos ORDER BY id DESC LIMIT ? OFFSET ?", (n, offset)
        ).fetchall()
        return [_fila_avistamiento(r) for r in rows]


def contar_avistamientos() -> int:
    """Para la paginación de NEXCAM -> En vivo (Prompt 5 punto 4)."""
    with db.get_connection() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM nexcam_avistamientos").fetchone()["n"]


# ---------------------------------------------------------------------------
# Confusiones del OCR / feedback
# ---------------------------------------------------------------------------

def _confusiones_aprendidas() -> list:
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT leido, real, n FROM nexcam_confusiones WHERE n >= 2"
        ).fetchall()]


def listar_confusiones() -> list:
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT leido, real, n FROM nexcam_confusiones").fetchall()]


def _ajustar_confusion(conn, leido: str, real: str, delta: int):
    conn.execute(
        """INSERT INTO nexcam_confusiones (leido, real, n) VALUES (?, ?, MAX(0, ?))
           ON CONFLICT(leido, real) DO UPDATE SET n = MAX(0, nexcam_confusiones.n + ?)""",
        (leido, real, delta, delta),
    )


def aprender_confusion(conn, leida: str, real: str, signo) -> bool:
    """Solo se aprende de errores de UN carácter (igual que aprender() en server.js)."""
    a, b = normalizar_placa(leida), normalizar_placa(real)
    if len(a) != len(b):
        return False
    difs = [(x, y) for x, y in zip(a, b) if x != y]
    if len(difs) != 1:
        return False
    _ajustar_confusion(conn, difs[0][0], difs[0][1], -1 if signo == -1 else 1)
    return True


def registrar_feedback_ocr(items: list, operador: str, device_uuid: Optional[str]) -> dict:
    aprendidas = 0
    with db.get_connection() as conn:
        for item in items[:200]:
            leida, real, signo = item.get("leida"), item.get("real"), item.get("signo")
            # Prompt 32: la app 0.6.6 mandaba la misma cola varias veces (105 filas, 47 distintas).
            # La misma corrección del mismo teléfono (misma hora `ts`) cuenta una sola vez.
            if item.get("ts") and conn.execute(
                """SELECT 1 FROM nexcam_feedback WHERE leida = ? AND real = ? AND signo = ? AND ts = ?
                   AND COALESCE(device_uuid, '') = COALESCE(?, '') LIMIT 1""",
                (normalizar_placa(leida), normalizar_placa(real), -1 if signo == -1 else 1, item.get("ts"), device_uuid),
            ).fetchone():
                continue
            if aprender_confusion(conn, leida, real, signo):
                aprendidas += 1
                conn.execute(
                    """INSERT INTO nexcam_feedback (leida, real, signo, ts, operador, device_uuid)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (normalizar_placa(leida), normalizar_placa(real), -1 if signo == -1 else 1,
                     item.get("ts") or int(datetime.now().timestamp() * 1000), operador, device_uuid),
                )
    return {"aprendidas": aprendidas, "confusions": listar_confusiones()}


# ---------------------------------------------------------------------------
# Retro-cruce: "¿ya se vio esta placa?"
# ---------------------------------------------------------------------------

def _variantes(placa: str) -> set:
    extra = _confusiones_aprendidas()
    variantes = set()
    for i, c in enumerate(placa):
        alternativas = set()
        for grupo in GEMELOS:
            if c in grupo:
                alternativas.update(x for x in grupo if x != c)
        for fila in extra:
            if fila["real"] == c:
                alternativas.add(fila["leido"])
        for alt in alternativas:
            variante = placa[:i] + alt + placa[i + 1:]
            if RE_PLACA_NEXCAM.match(variante):
                variantes.add(variante)
    return variantes


def vistas_de(placas: list) -> dict:
    """
    Dónde se ha visto cada placa (más reciente primero). 'exacta' si alguna
    lectura coincide tal cual; 'probable' si solo coinciden variantes
    gemelas/aprendidas. Igual contrato que vistasDe en datos.js.
    """
    resultado = {}
    with db.get_connection() as conn:
        for cruda in placas:
            placa = normalizar_placa(cruda)
            if not RE_PLACA_NEXCAM.match(placa):
                continue
            lecturas = [placa, *sorted(_variantes(placa))]
            marcas = ",".join("?" for _ in lecturas)
            filas = conn.execute(
                f"""SELECT * FROM nexcam_avistamientos
                    WHERE placa IN ({marcas}) OR leida IN ({marcas})
                    ORDER BY ts DESC LIMIT 200""",
                (*lecturas, *lecturas),
            ).fetchall()
            if not filas:
                continue
            vistas = []
            for f in filas:
                v = _fila_avistamiento(f)
                v["coincidencia"] = "exacta" if f["placa"] == placa or f["leida"] == placa else "probable"
                vistas.append(v)
            resultado[placa] = {
                "placa": placa,
                "tipo": "exacta" if any(v["coincidencia"] == "exacta" for v in vistas) else "probable",
                "vistas": vistas,
            }
    return resultado


# ---------------------------------------------------------------------------
# Último cruce "lista del día" (usado por vehiculos.carga_masiva_procesar)
# ---------------------------------------------------------------------------

def guardar_cruce_lista_dia(placas: list) -> dict:
    """Cruza `placas` (las de la carga masiva que se acaba de procesar) con
    el historial de avistamientos y guarda el resultado como "el último
    cruce" (fila única) para la pestaña 'Ya vistas' del panel."""
    vistas = vistas_de(placas)
    resultado = {
        "total_cargadas": len(placas),
        "total_ya_vistas": len(vistas),
        "ya_vistas": vistas,
    }
    ahora = datetime.now().strftime(FORMATO_FECHA)
    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO nexcam_ultimo_cruce (id, datos, creado_en) VALUES (1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET datos = excluded.datos, creado_en = excluded.creado_en""",
            (json.dumps(resultado, ensure_ascii=False), ahora),
        )
    resultado["creado_en"] = ahora
    return resultado


def obtener_ultimo_cruce() -> Optional[dict]:
    with db.get_connection() as conn:
        fila = conn.execute("SELECT datos, creado_en FROM nexcam_ultimo_cruce WHERE id = 1").fetchone()
    if fila is None:
        return None
    datos = json.loads(fila["datos"])
    datos["creado_en"] = fila["creado_en"]
    return datos
