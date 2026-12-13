"""
database.py
Módulo de acceso a datos para MasterPlacas.db

Responsabilidad única: inicializar el esquema y exponer funciones CRUD
básicas sobre las tablas vehiculos, usuarios y logs_auditoria.

No contiene lógica de scraping ni de consulta a portales externos.
Toda la información de vehículos se ingresa manualmente por usuarios
autorizados (Admin/Operador) a través del bot/dashboard.
"""

import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).parent / "MasterPlacas.db"

# Valores permitidos (se validan en Python porque SQLite no tiene ENUM nativo)
TIPOS_VEHICULO = ("carro", "moto")
ESTADOS_VEHICULO = ("activo", "baja")

# Prompt 21b: por qué se dio de baja una placa (lista fija + Otro) y desde
# dónde. "Sin motivo registrado" solo para las bajas de antes de este cambio.
MOTIVOS_BAJA = (
    "Pagó / Al día",
    "Capturado / Recuperado",
    "Cancelada por el banco",
    "Insolvencia",
    "Error de carga / placa mal escrita",
    "Duplicada",
    "Otro",
)
SIN_MOTIVO_BAJA = "Sin motivo registrado"
ORIGENES_BAJA = ("Ficha", "Baja masiva", "Telegram", "Importación WhatsApp", "NEXDOC", "Sistema")
# Motivos que merecen el aviso "Ojo" antes de reactivar.
MOTIVOS_BAJA_CON_AVISO = {
    "Capturado / Recuperado": "Ojo: se dio de baja porque ya fue capturada / recuperada.",
    "Pagó / Al día": "Ojo: se dio de baja porque el deudor pagó / está al día.",
}
ROLES_USUARIO = ("Admin", "Operador")
ESTADOS_USUARIO = ("activo", "inactivo")

# Etapa 4.6: el Grado Operativo pertenece al Operador (nunca a la placa) y
# el estado del servicio CAMARA es independiente del estado del usuario
# (ver camara.py para la lógica de cálculo de ambos).
GRADOS_OPERATIVOS = ("Grado 1", "Grado 2", "Grado 3")
ESTADOS_CAMARA = ("ACTIVA", "EN_ALERTA", "SUSPENDIDA")

# Tipos de evento que camara.py/usuarios.py encolan en `eventos_notificacion`
# para que el futuro bot de Telegram los consuma. No se implementa ningún
# consumidor todavía (Etapa 4.6 §27): esto es solo la cola/registro.
TIPOS_EVENTO_NOTIFICACION = (
    "USER_DEACTIVATED",
    "USER_REACTIVATED",
    "CAMERA_WARNING",
    "CAMERA_SUSPENDED",
    "CAMERA_REACTIVATED",
    "CAMERA_ACTIVITY_REGISTERED",
)

# Etapa 5: Gestión Masiva. Ver gestion_masiva.py para la lógica de
# períodos, estados de información y cola de trabajo; estas tuplas solo
# fijan los valores permitidos (mismo patrón que el resto del archivo).
ESTADOS_INFORMACION_PLACA = ("ACTUALIZADA", "PENDIENTE", "SIN_DATOS")
ESTADOS_ESTUDIO = ("EN_PROGRESO", "PAUSADO", "CANCELADO", "COMPLETADO")
ESTADOS_ITEM_COLA = ("PENDIENTE", "PROCESANDO", "COMPLETADO", "ERROR")

# FASE 6/7 (NEXCAM): cola de consultas RGM/Judicial reales a través del
# Connector. Ver rgm_cola.py para la lógica (reserva de a una, sin
# duplicados, reintentos, encadenar Judicial tras RGM). Estas tuplas solo
# fijan los valores permitidos, mismo patrón que el resto de este archivo.
# "alcance" (antes "tipo"): qué parte del flujo real se pide al Connector
# -- RGM sola, Judicial sola (con el nombre de un snapshot RGM reciente) o
# COMPLETO (RGM + Judicial encadenado, comportamiento histórico único).
ALCANCES_CONSULTA_RGM = ("RGM", "JUDICIAL", "COMPLETO")
ORIGENES_CONSULTA_RGM = ("camara", "telegram", "panel")
ESTADOS_ITEM_RGM = ("PENDIENTE", "EN_CURSO", "OK", "ERROR")
MAX_INTENTOS_RGM = 2
VIGENCIA_SNAPSHOT_RGM_HORAS = 24
# Si la página Consulta se recarga a mitad de un ítem EN_CURSO, o el hilo
# de Judicial directo se cae a mitad de una consulta, ese ítem queda
# huérfano (nadie va a completarlo ni a reportar error): se libera solo
# pasado este tiempo (Prompt 8d punto 5: "sin latido ni resultado por más
# de 3 min" -- ver rgm_cola._hilo_vigilante_colgados, que corre solo,
# sin depender de que alguien vuelva a pedir trabajo de la cola).
MINUTOS_ABANDONO_ITEM_RGM = 3

# Prompt 7 bloque A: prioridad explícita de rgm_cola (antes el orden era
# un FIFO puro por `id`, sin distinguir quién la pidió -- un ítem de
# cámara/estudio (automático) encolado antes dejaba esperando detrás a un
# pedido de Telegram/panel). Número más bajo = se atiende primero.
PRIORIDAD_TELEGRAM = 0
PRIORIDAD_PANEL = 1
PRIORIDAD_AUTOMATICA = 2  # camara
# Prompt 10 / 21c punto 2: el estudio masivo va DETRÁS de la cámara y de
# Telegram (lo último de la cola). En la base el ítem se guarda con
# origen "camara" (el CHECK viejo de rgm_cola no admite otro valor y
# cambiarlo obliga a rehacer la tabla) y con `estudio_id` puesto: eso es
# lo que lo marca como "estudio". Telegram nunca avisa de un ítem así
# (no tiene avisos ni es "panel").
PRIORIDAD_ESTUDIO = 3
PRIORIDAD_POR_ORIGEN = {"telegram": PRIORIDAD_TELEGRAM, "panel": PRIORIDAD_PANEL,
                         "camara": PRIORIDAD_AUTOMATICA, "estudio": PRIORIDAD_ESTUDIO}
# A los 3 min de pedirla sin resultado, se avisa una vez "sigue en cola".
MINUTOS_AVISO_ESPERA_RGM = 3

# Un snapshot se considera "vigente" (ACTUALIZADA) si tiene menos de este
# número de días; más viejo que esto es PENDIENTE de actualizar. La Etapa
# 4.6 no definió ningún umbral de vigencia, así que se documenta aquí como
# la interpretación adoptada: reutiliza el mismo umbral de 30 días que ya
# se usa para el Grado Operativo (Etapa 4.6 §12), por consistencia y para
# no inventar un número arbitrario nuevo. Es un valor puro de lectura (no
# se persiste), así que cambiarlo no requiere ninguna migración.
VIGENCIA_INFORMACION_DIAS = 30

# Duración de una sesión de login (horas) antes de requerir volver a iniciar sesión.
DURACION_SESION_HORAS = 12


# ---------------------------------------------------------------------------
# Conexión
# ---------------------------------------------------------------------------

# Prompt 8b punto 3: "database is locked" venía del hilo de Judicial directo
# (rgm_cola._hilo_judicial_directo) escribiendo cada 0.5-3 s mientras el
# servidor web también escribe -- SQLite, sin WAL ni busy_timeout, falla
# al instante con "locked" en vez de esperar a que el otro termine (las
# escrituras de este proyecto son cortas, casi nunca más de unos ms).
# BUSY_TIMEOUT_MS: cuánto espera SQLite antes de levantar "locked" de
# verdad. REINTENTOS_SI_BLOQUEADA/ESPERA_REINTENTO_SEGUNDOS: red de
# seguridad por si, aun así, sigue bloqueada (ver get_connection).
BUSY_TIMEOUT_MS = 10_000
REINTENTOS_SI_BLOQUEADA = 3
ESPERA_REINTENTO_SEGUNDOS = 0.3


@contextmanager
def get_connection():
    """
    Context manager para obtener una conexión SQLite con:
    - row_factory como sqlite3.Row (acceso a columnas por nombre)
    - claves foráneas habilitadas (SQLite las trae desactivadas por defecto)
    - busy_timeout de BUSY_TIMEOUT_MS (Prompt 8b punto 3): si otra conexión
      tiene la base ocupada escribiendo, espera en vez de fallar al instante
    - commit automático al salir sin errores, rollback si hay excepción;
      si el commit sigue topando con "database is locked" después del
      busy_timeout (muy raro: significaría una escritura larga de verdad),
      reintenta unas pocas veces con una espera corta antes de rendirse
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    try:
        yield conn
        for intento in range(REINTENTOS_SI_BLOQUEADA + 1):
            try:
                conn.commit()
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or intento == REINTENTOS_SI_BLOQUEADA:
                    raise
                time.sleep(ESPERA_REINTENTO_SEGUNDOS * (intento + 1))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Esquema
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS usuarios (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL UNIQUE,
    nombre      TEXT NOT NULL,
    rol         TEXT NOT NULL CHECK (rol IN ('Admin', 'Operador')),
    estado      TEXT NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo', 'inactivo')),
    fecha_creacion TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS vehiculos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    placa          TEXT NOT NULL UNIQUE,
    tipo_vehiculo  TEXT NOT NULL CHECK (tipo_vehiculo IN ('carro', 'moto')),
    estado         TEXT NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo', 'baja')),
    fecha_ingreso  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    fecha_baja     TEXT,
    observaciones  TEXT
);

CREATE TABLE IF NOT EXISTS logs_auditoria (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario_id     INTEGER NOT NULL,
    accion         TEXT NOT NULL,
    placa_afectada TEXT,
    fecha_hora     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);

CREATE TABLE IF NOT EXISTS sesiones (
    token       TEXT PRIMARY KEY,
    usuario_id  INTEGER NOT NULL,
    creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    expira_en   TEXT NOT NULL,
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);

-- Etapa 4.6: cola de eventos para el futuro bot de Telegram (no hay
-- ningún consumidor todavía). Cada fila es un hecho ya ocurrido
-- (desactivación, alerta/suspensión de CAMARA, etc.) pendiente de
-- notificar; `entregado` lo marcará el consumidor cuando exista.
CREATE TABLE IF NOT EXISTS eventos_notificacion (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario_id  INTEGER NOT NULL,
    tipo_evento TEXT NOT NULL,
    datos       TEXT,
    creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    entregado   INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);

-- Etapa 5: snapshots de información externa por placa. Cada consulta
-- (futura: RGM/Judicial; hoy: solo lo que un Admin registre manualmente,
-- ya que ninguna fuente externa real está implementada todavía) es un
-- INSERT nuevo, nunca un UPDATE: el historial anterior nunca se destruye
-- (Etapa 5 §30). El estado "vigente" de una placa se calcula a partir del
-- snapshot más reciente (ver gestion_masiva.calcular_estado_informacion),
-- nunca se guarda como columna aparte para no desincronizarse.
-- Prompt 8b punto 2: SIN FOREIGN KEY a vehiculos.placa a propósito -- una
-- consulta RGM/Judicial a pedido (Telegram /buscar, Consulta, estudio) de
-- una placa que todavía no está en la lista debe poder guardar su
-- snapshot igual (ver _migrar_snapshots_sin_fk para bases ya existentes).
CREATE TABLE IF NOT EXISTS snapshots_placa (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    placa       TEXT NOT NULL,
    fuente      TEXT NOT NULL,
    datos       TEXT,
    creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Etapa 5: Job Manager de estudios masivos. Un estudio agrupa una cola de
-- placas a estudiar (cola_estudio) armada a partir de un período+filtro
-- concretos. NO hay ningún proceso en segundo plano: el progreso avanza
-- por lotes acotados vía peticiones HTTP explícitas (ver
-- gestion_masiva.procesar_siguiente_lote), nunca un loop gigante dentro
-- de una sola petición.
CREATE TABLE IF NOT EXISTS estudios_masivos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id       INTEGER NOT NULL,
    periodo        TEXT NOT NULL,
    filtro_estado  TEXT,
    busqueda       TEXT,
    total_placas   INTEGER NOT NULL DEFAULT 0,
    procesadas     INTEGER NOT NULL DEFAULT 0,
    con_error      INTEGER NOT NULL DEFAULT 0,
    estado         TEXT NOT NULL DEFAULT 'EN_PROGRESO',
    creado_en      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    actualizado_en TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (admin_id) REFERENCES usuarios (id)
);

CREATE TABLE IF NOT EXISTS cola_estudio (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    estudio_id     INTEGER NOT NULL,
    placa          TEXT NOT NULL,
    prioridad      INTEGER NOT NULL DEFAULT 0,
    orden          INTEGER NOT NULL,
    estado         TEXT NOT NULL DEFAULT 'PENDIENTE',
    intentos       INTEGER NOT NULL DEFAULT 0,
    procesado_en   TEXT,
    error_detalle  TEXT,
    FOREIGN KEY (estudio_id) REFERENCES estudios_masivos (id)
);

-- FASE 6/7 (NEXCAM): cola de consultas RGM/Judicial reales a través del
-- Connector (ver rgm_cola.py). avistamiento_id es NULL cuando el origen
-- es 'telegram'/'panel' (una placa suelta, no ligada a una lectura de
-- cámara). nombre_judicial solo aplica a alcance='JUDICIAL' (lo que se
-- le manda al Connector en vez de la placa). encadenar_judicial: cuando
-- un alcance='RGM' terminó con este flag en 1, al completarse se encola
-- automáticamente un 'JUDICIAL' con el nombre recién obtenido (pedido
-- "Judicial sola: si no hay snapshot RGM reciente, hace RGM primero").
CREATE TABLE IF NOT EXISTS rgm_cola (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    placa          TEXT NOT NULL,
    alcance        TEXT NOT NULL CHECK (alcance IN ('RGM', 'JUDICIAL', 'COMPLETO')),
    origen         TEXT NOT NULL CHECK (origen IN ('camara', 'telegram', 'panel')),
    avistamiento_id INTEGER,
    solicitado_por INTEGER NOT NULL,
    estado         TEXT NOT NULL DEFAULT 'PENDIENTE' CHECK (estado IN ('PENDIENTE', 'EN_CURSO', 'OK', 'ERROR')),
    intentos       INTEGER NOT NULL DEFAULT 0,
    error          TEXT,
    nombre_judicial     TEXT,
    encadenar_judicial  INTEGER NOT NULL DEFAULT 0,
    creado         TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    reservado_en   TEXT,
    terminado      TEXT,
    FOREIGN KEY (solicitado_por) REFERENCES usuarios (id)
);
CREATE INDEX IF NOT EXISTS idx_rgm_cola_estado ON rgm_cola (placa, alcance, estado);

-- Prompt 7 bloque A: quién pidió cada consulta (reemplaza el diccionario
-- en memoria _chat_por_item_rgm de nexcam_telegram.py -- si NEXORA se
-- reinicia entre el pedido y el resultado, esto sigue en la base). Un
-- mismo item_id puede tener VARIOS avisos (cámara lo encoló, Telegram
-- también lo pidió). alerta_chat_id/alerta_message_id identifican el
-- mensaje de una alerta EN VIVO para poder editarla al terminar (Prompt 6
-- punto 1); si están vacíos, o ya no existen en memoria (reinicio de
-- por medio), se manda un mensaje nuevo. mensaje_espera_id es el "🔎
-- Consultando…" que se edita a los MINUTOS_AVISO_ESPERA_RGM si no hay
-- resultado.
CREATE TABLE IF NOT EXISTS rgm_avisos (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id            INTEGER NOT NULL,
    chat_id            INTEGER NOT NULL,
    usuario_id         INTEGER NOT NULL,
    alerta_chat_id     INTEGER,
    alerta_message_id  INTEGER,
    mensaje_espera_id  INTEGER,
    avisado_espera     INTEGER NOT NULL DEFAULT 0,
    creado_en          TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (item_id) REFERENCES rgm_cola (id),
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);
CREATE INDEX IF NOT EXISTS idx_rgm_avisos_item ON rgm_avisos (item_id);

-- Prompt 7 bloque A: diagnóstico de cada paso de una consulta (pedido,
-- reservado, resultado, aviso) con su hora -- página pequeña "Consulta
-- -> Diagnóstico" (últimos 50), nunca Telegram.
CREATE TABLE IF NOT EXISTS rgm_diagnostico (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    INTEGER,
    placa      TEXT,
    paso       TEXT NOT NULL,
    detalle    TEXT,
    creado_en  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_rgm_diagnostico_creado ON rgm_diagnostico (creado_en);

-- Prompt 8d punto 3: "Proceso completo (PDF)" generado por NEXORA (detalle +
-- TODAS las actuaciones) -- se guarda en disco (judicial_pdf.CARPETA_PDF) y
-- aquí queda el registro para no regenerarlo cada vez y mostrar el enlace
-- en la ficha del vehículo (sección Procesos).
CREATE TABLE IF NOT EXISTS procesos_pdf (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    placa       TEXT NOT NULL,
    id_proceso  INTEGER,
    radicado    TEXT,
    ruta        TEXT NOT NULL,
    creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_procesos_pdf_placa ON procesos_pdf (placa, id_proceso);

-- Índices para las búsquedas más frecuentes
CREATE INDEX IF NOT EXISTS idx_vehiculos_placa  ON vehiculos (placa);
CREATE INDEX IF NOT EXISTS idx_vehiculos_estado ON vehiculos (estado);
CREATE INDEX IF NOT EXISTS idx_logs_usuario     ON logs_auditoria (usuario_id);
CREATE INDEX IF NOT EXISTS idx_logs_placa       ON logs_auditoria (placa_afectada);
CREATE INDEX IF NOT EXISTS idx_sesiones_usuario ON sesiones (usuario_id);
CREATE INDEX IF NOT EXISTS idx_eventos_usuario   ON eventos_notificacion (usuario_id);
CREATE INDEX IF NOT EXISTS idx_eventos_entregado ON eventos_notificacion (entregado);
CREATE INDEX IF NOT EXISTS idx_snapshots_placa   ON snapshots_placa (placa);
CREATE INDEX IF NOT EXISTS idx_cola_estudio_id   ON cola_estudio (estudio_id, estado, prioridad, orden);
"""


def _migrar_columnas_login(conn):
    """
    Migración aditiva: agrega `username` y `password_hash` a `usuarios` si
    todavía no existen. No borra ni modifica ninguna fila existente; los
    usuarios creados antes de esta etapa simplemente quedan con estos dos
    campos en NULL (pueden seguir usándose para el bot, pero no podrán
    iniciar sesión en el dashboard web hasta que se les asignen credenciales
    con crear_admin.py o vía /usuarios/alta).
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(usuarios)")}

    if "username" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN username TEXT")
    if "password_hash" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN password_hash TEXT")

    # UNIQUE se crea como índice aparte: SQLite no permite agregar la
    # restricción UNIQUE directamente en un ALTER TABLE ADD COLUMN.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_usuarios_username ON usuarios (username)"
    )


def _migrar_columnas_logs(conn):
    """
    Migración aditiva: agrega `observaciones` a `logs_auditoria` si todavía
    no existe. Los eventos ya registrados quedan con este campo en NULL
    (no había forma de saber su observación original); los eventos nuevos
    de alta/baja sí la guardan, para que el Historial (Etapa 4) pueda
    mostrarla sin inventar una segunda tabla de historial.
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(logs_auditoria)")}
    if "observaciones" not in columnas:
        conn.execute("ALTER TABLE logs_auditoria ADD COLUMN observaciones TEXT")


def _migrar_rol_operador():
    """
    Migración Etapa 4.5: renombra el rol 'Colaborador' a 'Operador' en todo
    el sistema.

    SQLite no permite modificar un CHECK constraint con ALTER TABLE, así
    que hace falta el procedimiento oficial de SQLite para cambios de
    esquema: crear una tabla nueva con el CHECK actualizado, copiar todas
    las filas conservando exactamente su `id` (para no romper las
    referencias existentes desde sesiones.usuario_id ni
    logs_auditoria.usuario_id), eliminar la tabla vieja y renombrar la
    nueva. No se pierde ningún usuario, columna ni historial.

    Usa su propia conexión (en vez de reutilizar get_connection) porque
    necesita desactivar temporalmente `PRAGMA foreign_keys` durante la
    reconstrucción: SQLite exige que ese pragma se cambie fuera de una
    transacción, y get_connection lo deja siempre en ON.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    try:
        fila = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='usuarios'"
        ).fetchone()
        if fila is None or "'Colaborador'" not in fila["sql"]:
            # Tabla nueva (ya creada con el CHECK actual) o ya migrada
            # en una ejecución anterior: no hay nada que hacer.
            return

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")
        conn.execute(
            """
            CREATE TABLE usuarios_nueva (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id    INTEGER NOT NULL UNIQUE,
                nombre         TEXT NOT NULL,
                rol            TEXT NOT NULL CHECK (rol IN ('Admin', 'Operador')),
                estado         TEXT NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo', 'inactivo')),
                fecha_creacion TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                username       TEXT,
                password_hash  TEXT
            )
            """
        )
        # El rol se convierte aquí, dentro del SELECT que alimenta la
        # tabla nueva: un UPDATE previo sobre la tabla vieja fallaría,
        # porque su CHECK original todavía solo permite
        # ('Admin', 'Colaborador') y rechazaría el valor 'Operador'.
        conn.execute(
            """
            INSERT INTO usuarios_nueva
                (id, telegram_id, nombre, rol, estado, fecha_creacion, username, password_hash)
            SELECT
                id, telegram_id, nombre,
                CASE WHEN rol = 'Colaborador' THEN 'Operador' ELSE rol END,
                estado, fecha_creacion, username, password_hash
            FROM usuarios
            """
        )
        conn.execute("DROP TABLE usuarios")
        conn.execute("ALTER TABLE usuarios_nueva RENAME TO usuarios")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_usuarios_username ON usuarios (username)"
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()


def _migrar_columnas_operativas(conn):
    """
    Migración aditiva (Etapa 4.6): agrega a `usuarios` las columnas de
    Grado Operativo y control de actividad CAMARA. Los usuarios existentes
    quedan con grado_operativo=NULL (no aplica a Admin; un Operador
    existente lo tendrá sin asignar hasta que el Admin lo asigne desde su
    ficha) y estado_camara='ACTIVA' por defecto: ningún usuario arranca
    en alerta o suspendido por el solo hecho de migrar.
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(usuarios)")}
    if "grado_operativo" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN grado_operativo TEXT")
    if "estado_camara" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN estado_camara TEXT NOT NULL DEFAULT 'ACTIVA'")
    if "ultima_actividad_camara" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN ultima_actividad_camara TEXT")
    if "ultimo_acceso" not in columnas:
        conn.execute("ALTER TABLE usuarios ADD COLUMN ultimo_acceso TEXT")


def _migrar_codigo_operativo(conn):
    """
    Migración aditiva (Etapa 5 §35): agrega `codigo_operativo`, un código
    de 4 dígitos independiente del id interno de SQLite, asignado
    secuencialmente y que la desactivación lógica NUNCA libera.

    Los usuarios existentes (creados antes de esta etapa) reciben su
    código en el mismo orden en que fueron creados (id ascendente), una
    sola vez, la primera vez que esta migración corre. `crear_usuario`
    asigna el siguiente código disponible a los usuarios nuevos.
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(usuarios)")}
    es_columna_nueva = "codigo_operativo" not in columnas
    if es_columna_nueva:
        conn.execute("ALTER TABLE usuarios ADD COLUMN codigo_operativo TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_usuarios_codigo ON usuarios (codigo_operativo)"
    )
    if es_columna_nueva:
        filas = conn.execute("SELECT id FROM usuarios ORDER BY id ASC").fetchall()
        for i, fila in enumerate(filas, start=1):
            conn.execute(
                "UPDATE usuarios SET codigo_operativo = ? WHERE id = ?",
                (f"{i:04d}", fila["id"]),
            )


def _migrar_columnas_vehiculo_nexcam(conn):
    """
    Migración aditiva (integración NEXCAM, FASE 1): agrega marca/línea/
    color/modelo a `vehiculos`, TEXT NULL. La app NEXCAM nunca escribe
    estos campos (solo los lee); llegan por la lista del día o por el alta
    manual (FASE 2). Los vehículos existentes quedan con estos 4 campos en
    NULL hasta que alguna de esas dos vías los complete.
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(vehiculos)")}
    for columna in ("marca", "linea", "color", "modelo"):
        if columna not in columnas:
            conn.execute(f"ALTER TABLE vehiculos ADD COLUMN {columna} TEXT")


def _migrar_columnas_vehiculo_rgm(conn):
    """
    Prompt 2b/5 (NEXCAM-PROMPTS-Y-PRUEBAS.md): el RGM llena TODAS las
    partes del vehículo, no solo marca/modelo. tipo_servicio/numero_serie
    vienen directo del bloque `vehiculo` del RGM; chasis/motor se extraen
    de `vehiculo.descripcion_bien` (ver rgm_cola._datos_vehiculo_desde_rgm).
    rgm_actualizado_en guarda cuándo se completó por última vez con un RGM
    real, para que la ficha pueda mostrar "según RGM del <fecha>" (línea y
    color NUNCA se tocan aquí: línea ya existía desde FASE 1, color no
    viene del RGM).
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(vehiculos)")}
    for columna in ("tipo_servicio", "numero_serie", "chasis", "motor", "rgm_actualizado_en"):
        if columna not in columnas:
            conn.execute(f"ALTER TABLE vehiculos ADD COLUMN {columna} TEXT")


def _migrar_columnas_vehiculo_consolidado(conn):
    """
    Prompt 3 bloque A / archivo "CARGAR_base_consolidada.csv": banco,
    deudor_nombre, deudor_documento y direcciones son datos SENSIBLES --
    solo se muestran a Admin (web/ficha) y NUNCA llegan a la app NEXCAM ni
    a un Operador (nexcam_db._vehiculo_para_app es una lista blanca
    explícita de campos: basta con no agregarlos ahí, no hace falta
    ningún filtro adicional). "clase" (AUTOMOVIL, CAMPERO...) no es
    sensible, viene del mismo archivo.
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(vehiculos)")}
    for columna in ("banco", "deudor_nombre", "deudor_documento", "direcciones", "clase"):
        if columna not in columnas:
            conn.execute(f"ALTER TABLE vehiculos ADD COLUMN {columna} TEXT")


def _migrar_rgm_cola_alcance(conn):
    """
    FASE 6/7: `rgm_cola` nació con la columna `tipo` (solo RGM/JUDICIAL) en
    un primer intento de esta integración; el plan vigente la renombra a
    `alcance` y agrega COMPLETO/nombre_judicial/encadenar_judicial. SQLite
    no permite renombrar una columna con CHECK ni ampliar un CHECK con
    ALTER TABLE, así que se reconstruye la tabla -- pero SOLO si está
    vacía (nunca hubo una consulta real completada con el esquema viejo;
    confirmado antes de escribir esta migración). Si alguna vez tuviera
    filas, no se toca y se registra en el log para decidir a mano: esta
    migración jamás descarta datos reales en silencio.
    """
    fila = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='rgm_cola'"
    ).fetchone()
    if fila is None or "tipo" not in fila["sql"] or "alcance" in fila["sql"]:
        return  # tabla nueva (ya con el esquema actual) o no existe todavía
    total = conn.execute("SELECT COUNT(*) AS n FROM rgm_cola").fetchone()["n"]
    if total > 0:
        print(
            f"AVISO: rgm_cola tiene {total} fila(s) con el esquema viejo (columna 'tipo') "
            "y no se migró automáticamente para no perder datos. Revisar a mano."
        )
        return
    conn.execute("DROP TABLE rgm_cola")


def _migrar_prioridad_rgm_cola(conn):
    """
    Prompt 7 bloque A: agrega `prioridad` a rgm_cola (antes el orden era
    un FIFO puro por `id`). Los ítems ya existentes se backfillean según
    su `origen` (PENDIENTE o no: no importa para items ya terminados,
    pero se hace parejo igual).
    """
    columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(rgm_cola)")}
    if "prioridad" in columnas:
        return
    conn.execute(f"ALTER TABLE rgm_cola ADD COLUMN prioridad INTEGER NOT NULL DEFAULT {PRIORIDAD_AUTOMATICA}")
    for origen, prioridad in PRIORIDAD_POR_ORIGEN.items():
        conn.execute("UPDATE rgm_cola SET prioridad = ? WHERE origen = ?", (prioridad, origen))


def _migrar_backfill_rgm_a_vehiculos():
    """
    Prompt 6 punto 2 (NEXCAM-PROMPTS-Y-PRUEBAS.md): el Prompt 2b agregó la
    regla "el RGM sobrescribe `vehiculos`", pero solo se aplica cuando
    LLEGA un resultado nuevo -- los snapshots RGM guardados ANTES de esa
    regla nunca llegaron a escribir la placa (ej. GCT 953 se quedó en
    "CHEVROLET / —" aunque su snapshot ya traía línea TRACKER y modelo
    2021). Esto corre UNA SOLA VEZ (idempotente: se detecta por el log
    centinela RGM_BACKFILL_PROMPT6 en logs_auditoria, sin tabla nueva) y
    aplica a cada placa su último snapshot RGM con estado "OK", con la
    MISMA regla de rgm_cola._actualizar_vehiculo_desde_rgm (sobrescribe,
    deja "antes -> después" en auditoría por placa). Copia MasterPlacas.db
    antes de tocar nada (regla de CLAUDE.md para una migración que cambia
    datos reales en volumen).

    Se llama DESPUÉS de que _migrar_columnas_vehiculo_rgm ya agregó las
    columnas (mismo bloque de inicializar_db) y con su PROPIA conexión,
    nunca anidada dentro del `with get_connection()` de otra migración:
    rgm_cola._actualizar_vehiculo_desde_rgm abre su propia conexión de
    escritura, y dos conexiones escribiendo la misma transacción abierta
    de SQLite se pisan entre sí.
    """
    with get_connection() as conn:
        ya_corrido = conn.execute(
            "SELECT 1 FROM logs_auditoria WHERE accion = 'RGM_BACKFILL_PROMPT6' LIMIT 1"
        ).fetchone()
        if ya_corrido:
            return
        admin = conn.execute(
            "SELECT id FROM usuarios WHERE rol = 'Admin' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if admin is None:
            return  # base nueva, sin ningún Admin todavía: no hay nada real que migrar
        usuario_id = admin["id"]
        filas = conn.execute(
            """SELECT s.placa, s.datos FROM snapshots_placa s
               WHERE s.fuente = 'RGM' AND s.id = (
                   SELECT s2.id FROM snapshots_placa s2
                   WHERE s2.placa = s.placa AND s2.fuente = 'RGM'
                   ORDER BY s2.creado_en DESC, s2.id DESC LIMIT 1
               )"""
        ).fetchall()

    if filas:
        try:
            import shutil

            shutil.copy2(DB_PATH, ruta_respaldo("antes-backfill-rgm-prompt6"))
        except Exception as e:
            print(f"AVISO: no se pudo copiar {DB_PATH.name} antes del backfill de RGM: {e}")

    import json

    import rgm_cola  # import perezoso: evita el ciclo rgm_cola <-> database al importar el módulo

    total_actualizadas = 0
    for fila in filas:
        try:
            datos = json.loads(fila["datos"] or "{}")
        except Exception:
            continue
        if datos.get("estado") != "OK":
            continue
        cambios = rgm_cola._actualizar_vehiculo_desde_rgm(fila["placa"], datos.get("vehiculo") or {}, usuario_id)
        if cambios:
            total_actualizadas += 1

    with get_connection() as conn:
        conn.execute(
            "INSERT INTO logs_auditoria (usuario_id, accion, observaciones) VALUES (?, 'RGM_BACKFILL_PROMPT6', ?)",
            (usuario_id, f"Arreglo de datos viejos del RGM (Prompt 6): {total_actualizadas} placa(s) de "
                         f"{len(filas)} con snapshot RGM actualizada(s) con su último snapshot OK."),
        )


def _migrar_journal_mode_wal():
    """
    Prompt 8b punto 3: cambia el journal mode de SQLite a WAL (el modo por
    defecto, "rollback journal", deja un único escritor que bloquea a
    cualquier otro de inmediato; WAL permite que lecturas sigan mientras
    alguien escribe y que escrituras cortas se encolen en vez de chocar).
    Solo agrega los archivos -wal/-shm junto a MasterPlacas.db: no reescribe
    ninguna fila, pero de todos modos se copia la base antes (regla de
    CLAUDE.md), por si el cambio de modo coincidiera con algo ya corrupto.
    Idempotente: PRAGMA journal_mode ya devuelve 'wal' si esta migración
    corrió antes, así que no vuelve a copiar nada.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        modo_actual = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(modo_actual).lower() == "wal":
            return
        try:
            import shutil

            shutil.copy2(DB_PATH, ruta_respaldo("antes-wal-prompt8b"))
        except Exception as e:
            print(f"AVISO: no se pudo copiar {DB_PATH.name} antes de activar WAL: {e}")
        conn.execute("PRAGMA journal_mode = WAL")
    finally:
        conn.close()


def _migrar_snapshots_sin_fk():
    """
    Prompt 8b punto 2: quita la FOREIGN KEY de snapshots_placa.placa hacia
    vehiculos.placa. Antes, consultar RGM/Judicial de una placa que no
    está en la lista (por /buscar en Telegram, Consulta o el estudio
    masivo -- ej. NHP973 en la prueba real) hacía que crear_snapshot
    reventara con sqlite3.IntegrityError y el ítem se quedara sin
    completar ni marcar error (500 en /rgm/trabajador/resultado, y la cola
    mostraba "En curso" para siempre en vez de reflejar el resultado real).

    snapshots_placa ya no necesita esa referencia: es solo un historial de
    lo que se consultó, por diseño nunca se borra ni se actualiza (ver su
    comentario en SCHEMA_SQL), y una placa que no esté en vehiculos sigue
    siendo una placa válida para consultar a pedido. Mismo procedimiento
    oficial de SQLite para cambios de esquema que _migrar_rol_operador
    (tabla nueva sin la FK, copiar filas conservando id, DROP + RENAME),
    con copia de MasterPlacas.db antes (regla de CLAUDE.md).
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    try:
        fila = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots_placa'"
        ).fetchone()
        if fila is None or "FOREIGN KEY" not in (fila["sql"] or ""):
            # Tabla nueva (ya sin FK) o ya migrada antes: nada que hacer.
            return

        hay_filas = conn.execute("SELECT 1 FROM snapshots_placa LIMIT 1").fetchone() is not None
        if hay_filas:
            try:
                import shutil

                shutil.copy2(DB_PATH, ruta_respaldo("antes-snapshots-sin-fk-prompt8b"))
            except Exception as e:
                print(f"AVISO: no se pudo copiar {DB_PATH.name} antes de quitar la FK de snapshots_placa: {e}")

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")
        conn.execute(
            """
            CREATE TABLE snapshots_placa_nueva (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                placa       TEXT NOT NULL,
                fuente      TEXT NOT NULL,
                datos       TEXT,
                creado_en   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
            """
        )
        conn.execute(
            """
            INSERT INTO snapshots_placa_nueva (id, placa, fuente, datos, creado_en)
            SELECT id, placa, fuente, datos, creado_en FROM snapshots_placa
            """
        )
        conn.execute("DROP TABLE snapshots_placa")
        conn.execute("ALTER TABLE snapshots_placa_nueva RENAME TO snapshots_placa")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_placa ON snapshots_placa (placa)")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()


# ---------------------------------------------------------------------------
# Prompt 27 A3: las copias .bak van a respaldos\ (junto a la base, ignorada
# por git), no sueltas junto a MasterPlacas.db. Se conservan las 10 más
# recientes; de las demás, las de más de 30 días pasan a respaldos\viejas\
# y el Diagnóstico avisa "N copias viejas: puedes borrarlas". NUNCA se
# borra ninguna sola: borrar es decisión de una persona.
# ---------------------------------------------------------------------------

CARPETA_RESPALDOS = "respaldos"
CARPETA_RESPALDOS_VIEJOS = "viejas"
RESPALDOS_A_CONSERVAR = 10
DIAS_RESPALDO_VIEJO = 30
_EXTRAS_SQLITE = ("-wal", "-shm", "-journal")


def carpeta_respaldos() -> Path:
    return Path(DB_PATH).parent / CARPETA_RESPALDOS


def ruta_respaldo(sufijo: str) -> Path:
    """respaldos/MasterPlacas.<sufijo>.bak (crea la carpeta si falta)."""
    carpeta = carpeta_respaldos()
    carpeta.mkdir(parents=True, exist_ok=True)
    return carpeta / f"{Path(DB_PATH).stem}.{sufijo}.bak"


def _mover_con_extras(archivo: Path, carpeta_destino: Path) -> Path:
    """Mueve `archivo` (y sus -wal/-shm, si hay) a `carpeta_destino` sin
    pisar nada: si el nombre ya existe allá, le agrega un número."""
    import shutil

    carpeta_destino.mkdir(parents=True, exist_ok=True)
    destino = carpeta_destino / archivo.name
    n = 2
    while destino.exists():
        destino = carpeta_destino / f"{archivo.stem}.{n}{archivo.suffix}"
        n += 1
    shutil.move(str(archivo), str(destino))
    for extra in _EXTRAS_SQLITE:
        suelto = archivo.with_name(archivo.name + extra)
        if suelto.exists():
            shutil.move(str(suelto), str(destino.with_name(destino.name + extra)))
    return destino


def mover_respaldos_sueltos() -> int:
    """Pasa a respaldos/ las copias .bak que quedaron junto a la base (las
    de antes del Prompt 27). Devuelve cuántas movió."""
    base = Path(DB_PATH)
    sueltas = sorted(base.parent.glob(f"{base.stem}.*.bak"))
    for archivo in sueltas:
        _mover_con_extras(archivo, carpeta_respaldos())
    return len(sueltas)


def rotar_respaldos(ahora: float | None = None) -> int:
    """Deja las RESPALDOS_A_CONSERVAR más recientes en respaldos/ y pasa a
    respaldos/viejas/ las demás que tengan más de DIAS_RESPALDO_VIEJO días.
    No borra nada. Devuelve cuántas movió."""
    carpeta = carpeta_respaldos()
    if not carpeta.is_dir():
        return 0
    ahora = time.time() if ahora is None else ahora
    copias = sorted(carpeta.glob("*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)
    limite = ahora - DIAS_RESPALDO_VIEJO * 86400
    movidas = 0
    for archivo in copias[RESPALDOS_A_CONSERVAR:]:
        if archivo.stat().st_mtime < limite:
            _mover_con_extras(archivo, carpeta / CARPETA_RESPALDOS_VIEJOS)
            movidas += 1
    return movidas


def respaldos_viejos() -> dict:
    """{"n": copias en respaldos/viejas/, "mb": tamaño, "carpeta": ruta}
    para el aviso del Diagnóstico."""
    carpeta = carpeta_respaldos() / CARPETA_RESPALDOS_VIEJOS
    copias = list(carpeta.glob("*.bak")) if carpeta.is_dir() else []
    return {"n": len(copias), "mb": round(sum(p.stat().st_size for p in copias) / 1048576),
            "carpeta": str(carpeta)}


def ordenar_respaldos():
    """Al arrancar: mueve las sueltas y rota. Nunca impide el arranque."""
    try:
        sueltas = mover_respaldos_sueltos()
        viejas = rotar_respaldos()
        if sueltas or viejas:
            print(f"Copias de la base: {sueltas} movida(s) a {CARPETA_RESPALDOS}/, "
                  f"{viejas} pasada(s) a {CARPETA_RESPALDOS}/{CARPETA_RESPALDOS_VIEJOS}/.")
        n = respaldos_viejos()["n"]
        if n:
            print(f"AVISO: {n} copias viejas en {CARPETA_RESPALDOS}/{CARPETA_RESPALDOS_VIEJOS}/: puedes borrarlas.")
    except Exception as e:
        print(f"AVISO: no se pudieron ordenar las copias de la base: {e}")


def respaldar_base(sufijo: str):
    """
    Copia MasterPlacas.db a respaldos/MasterPlacas.<sufijo>.bak (ignorada
    por git) ANTES de una migración o de un cambio de
    datos en volumen (regla de CLAUDE.md). Usa la API de copia de SQLite
    (Connection.backup) en vez de copiar el archivo: con WAL activo, lo
    más reciente puede estar todavía en MasterPlacas.db-wal y una copia
    del archivo solo lo perdería. Devuelve la ruta de la copia, o None si
    la base no existe todavía o la copia falló (avisa, nunca revienta: la
    migración que la pide decide si sigue).
    """
    if not Path(DB_PATH).exists():
        return None
    try:
        destino = ruta_respaldo(sufijo)
        origen = sqlite3.connect(DB_PATH)
        copia = sqlite3.connect(destino)
        try:
            origen.backup(copia)
        finally:
            copia.close()
            origen.close()
        rotar_respaldos()
        return destino
    except Exception as e:
        print(f"AVISO: no se pudo copiar {Path(DB_PATH).name} a {CARPETA_RESPALDOS}/ ({sufijo}): {e}")
        return None


# Prompt 11 punto 1 (Prompt 10 punto 0c): `actualizado_en` de vehiculos se
# pone en CADA escritura de la fila. Las funciones de este proyecto la
# ponen explícitamente en su mismo INSERT/UPDATE; estos dos triggers son la
# red de seguridad para cualquier escritura que no lo haga (una futura, una
# migración vieja, un UPDATE a mano): si la sentencia no cambió
# actualizado_en, el trigger la pone en "ahora". recursive_triggers está
# apagado por defecto en SQLite, así que el UPDATE interno no se dispara
# a sí mismo.
TRIGGERS_ACTUALIZADO_EN_SQL = """
CREATE INDEX IF NOT EXISTS idx_vehiculos_actualizado ON vehiculos (actualizado_en);
CREATE TRIGGER IF NOT EXISTS trg_vehiculos_actualizado_alta
AFTER INSERT ON vehiculos WHEN NEW.actualizado_en IS NULL
BEGIN
    UPDATE vehiculos SET actualizado_en = datetime('now', 'localtime') WHERE id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_vehiculos_actualizado_cambio
AFTER UPDATE ON vehiculos WHEN NEW.actualizado_en IS OLD.actualizado_en
BEGIN
    UPDATE vehiculos SET actualizado_en = datetime('now', 'localtime') WHERE id = NEW.id;
END;
"""


def _migrar_actualizado_en_vehiculos():
    """
    Prompt 11 punto 1 (bug de sincronización confirmado el 24/11/2026: tras
    cargar el CSV consolidado, la app solo recibió 2.556 de 108.680 placas).
    nexcam_db.placas_cambiadas_desde decidía "cambió desde since" con
    fecha_ingreso/fecha_baja/logs con placa_afectada; la carga por archivo
    pone fechas históricas y un solo log sin placa, así que esas placas
    nunca entraban en la sincronización incremental.

    Agrega vehiculos.actualizado_en (TEXT, migración aditiva) con índice y
    los triggers de TRIGGERS_ACTUALIZADO_EN_SQL. Al agregarla, la pone en
    "ahora" en TODAS las filas: así cada teléfono recibe la base completa
    en su próxima sincronización incremental, sin tener que borrar nada en
    la app. Copia la base antes (respaldar_base). Idempotente: si la
    columna ya existe, solo se asegura de que índice y triggers existan.
    """
    with get_connection() as conn:
        columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(vehiculos)")}
        if "actualizado_en" in columnas:
            conn.executescript(TRIGGERS_ACTUALIZADO_EN_SQL)
            return
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None

    if hay_filas:
        respaldar_base("antes-actualizado-en-prompt11")

    with get_connection() as conn:
        conn.execute("ALTER TABLE vehiculos ADD COLUMN actualizado_en TEXT")
        total = conn.execute(
            "UPDATE vehiculos SET actualizado_en = datetime('now', 'localtime')"
        ).rowcount
        conn.executescript(TRIGGERS_ACTUALIZADO_EN_SQL)
    if hay_filas:
        print(f"Migración Prompt 11: actualizado_en agregada y puesta en 'ahora' en {total} placa(s) "
              "(cada teléfono recibirá la base completa en su próxima sincronización).")


# Prompt 11 punto 3 (Prompt 10 punto 0d): índices para que ninguna página ni
# la sincronización de la app recorran las 108.700 placas. (actualizado_en
# ya tiene el suyo, ver TRIGGERS_ACTUALIZADO_EN_SQL.)
INDICES_VELOCIDAD = {
    "idx_vehiculos_fecha_ingreso": "vehiculos (fecha_ingreso)",
    "idx_vehiculos_estado_fecha": "vehiculos (estado, fecha_ingreso)",
    "idx_logs_placa_fecha": "logs_auditoria (placa_afectada, fecha_hora)",
    "idx_snapshots_placa_fuente_fecha": "snapshots_placa (placa, fuente, creado_en)",
    # Prompt 27 A2: "Estudiadas" de Hoy (COUNT con rgm_actualizado_en) sin
    # recorrer la tabla.
    "idx_vehiculos_estado_rgm": "vehiculos (estado, rgm_actualizado_en)",
}


def _migrar_indices_velocidad():
    """Crea los índices que falten (aditivo: no cambia ninguna fila). Copia
    la base antes, solo la vez que de verdad hay algo que crear."""
    with get_connection() as conn:
        existentes = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        faltan = {n: d for n, d in INDICES_VELOCIDAD.items() if n not in existentes}
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not faltan:
        return
    if hay_filas:
        respaldar_base("antes-indices-prompt11")
    with get_connection() as conn:
        for nombre, definicion in faltan.items():
            conn.execute(f"CREATE INDEX IF NOT EXISTS {nombre} ON {definicion}")
        conn.execute("ANALYZE")


def optimizar_db():
    """PRAGMA optimize al arrancar (recomendación oficial de SQLite):
    actualiza las estadísticas que lo necesiten para que use los índices.
    Nunca impide el arranque."""
    try:
        with get_connection() as conn:
            conn.execute("PRAGMA optimize")
    except Exception as e:
        print(f"AVISO: PRAGMA optimize falló: {e}")


def _migrar_grado_asignado():
    """
    Prompt 21: vehiculos.grado_asignado (INTEGER NULL, migración aditiva).
    Es el grado que el Admin elige al cargar placas ("Grado de las
    placas"). Prompt 21c: si hay grado asignado, manda ese (fijo); si es
    NULL, la placa va por tiempo (camara.grado_efectivo). Agregar la columna no cambia ninguna fila ni
    su actualizado_en. Copia la base antes, solo la vez que se agrega.
    """
    with get_connection() as conn:
        columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(vehiculos)")}
        if "grado_asignado" in columnas:
            return
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if hay_filas:
        respaldar_base("antes-grado-asignado-prompt21")
    with get_connection() as conn:
        conn.execute("ALTER TABLE vehiculos ADD COLUMN grado_asignado INTEGER")


def _migrar_motivo_baja():
    """
    Prompt 21b (migración aditiva, copia de la base antes, solo la vez que
    hay algo que agregar):
    - vehiculos: baja_motivo, baja_detalle, baja_usuario_id, baja_origen.
    - logs_auditoria.motivo (para mostrar y filtrar en Auditoría).
    - tabla historial_estado_placa: cada baja y reactivación de cada placa
      con quién, cuándo, motivo, detalle y origen (la Baja masiva deja UN
      solo log en Auditoría; el historial por placa vive aquí).
    Las bajas de ANTES de este cambio se completan desde logs_auditoria
    (BAJA_PLACA por placa; BAJA_MASIVA por la hora) con motivo "Sin motivo
    registrado". Ese relleno NO toca actualizado_en (se apaga el trigger
    mientras tanto): los teléfonos no tienen nada nuevo que recibir.
    """
    with get_connection() as conn:
        col_v = {f["name"] for f in conn.execute("PRAGMA table_info(vehiculos)")}
        col_l = {f["name"] for f in conn.execute("PRAGMA table_info(logs_auditoria)")}
        tablas = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        faltan_v = [c for c in ("baja_motivo", "baja_detalle", "baja_usuario_id", "baja_origen") if c not in col_v]
        falta_l = "motivo" not in col_l
        falta_t = "historial_estado_placa" not in tablas
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not (faltan_v or falta_l or falta_t):
        return
    if hay_filas:
        respaldar_base("antes-motivo-baja-prompt21b")
    with get_connection() as conn:
        for columna in faltan_v:
            tipo = "INTEGER" if columna == "baja_usuario_id" else "TEXT"
            conn.execute(f"ALTER TABLE vehiculos ADD COLUMN {columna} {tipo}")
        if falta_l:
            conn.execute("ALTER TABLE logs_auditoria ADD COLUMN motivo TEXT")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS historial_estado_placa (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                placa       TEXT NOT NULL,
                accion      TEXT NOT NULL CHECK (accion IN ('BAJA', 'REACTIVACION')),
                motivo      TEXT,
                detalle     TEXT,
                usuario_id  INTEGER,
                origen      TEXT,
                fecha       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_historial_estado_placa ON historial_estado_placa (placa, fecha);
        """)
    if "baja_motivo" in faltan_v:
        _completar_bajas_viejas()


def _completar_bajas_viejas():
    """Bajas hechas antes del Prompt 21b: quién (desde Auditoría), origen y
    "Sin motivo registrado". Ver _migrar_motivo_baja."""
    with get_connection() as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_vehiculos_actualizado_cambio")
        try:
            # 1) Baja individual: el último BAJA_PLACA de la placa.
            for f in conn.execute(
                """SELECT l.placa_afectada AS placa, l.usuario_id, l.observaciones, l.fecha_hora
                   FROM logs_auditoria l
                   WHERE l.accion = 'BAJA_PLACA' AND l.placa_afectada IS NOT NULL
                   ORDER BY l.fecha_hora""").fetchall():
                origen = "Telegram" if "telegram" in (f["observaciones"] or "").lower() else "Ficha"
                conn.execute(
                    """INSERT INTO historial_estado_placa (placa, accion, motivo, detalle, usuario_id, origen, fecha)
                       VALUES (?, 'BAJA', ?, ?, ?, ?, ?)""",
                    (f["placa"], SIN_MOTIVO_BAJA, f["observaciones"], f["usuario_id"], origen, f["fecha_hora"]))
                conn.execute(
                    """UPDATE vehiculos SET baja_motivo = ?, baja_usuario_id = ?, baja_origen = ?
                       WHERE placa = ? AND estado = 'baja' AND ? >= datetime(fecha_baja, '-1 minutes')""",
                    (SIN_MOTIVO_BAJA, f["usuario_id"], origen, f["placa"], f["fecha_hora"]))
            # 2) Baja masiva: un solo log sin placa, escrito al terminar el
            #    lote -- se toma el primero dentro de los 30 min siguientes.
            for v in conn.execute(
                """SELECT placa, fecha_baja FROM vehiculos
                   WHERE estado = 'baja' AND baja_usuario_id IS NULL AND fecha_baja IS NOT NULL""").fetchall():
                log = conn.execute(
                    """SELECT usuario_id, fecha_hora FROM logs_auditoria
                       WHERE accion = 'BAJA_MASIVA' AND fecha_hora >= ?
                         AND fecha_hora <= datetime(?, '+30 minutes')
                       ORDER BY fecha_hora LIMIT 1""", (v["fecha_baja"], v["fecha_baja"])).fetchone()
                if log:
                    conn.execute(
                        """INSERT INTO historial_estado_placa (placa, accion, motivo, usuario_id, origen, fecha)
                           VALUES (?, 'BAJA', ?, ?, 'Baja masiva', ?)""",
                        (v["placa"], SIN_MOTIVO_BAJA, log["usuario_id"], v["fecha_baja"]))
                    conn.execute(
                        """UPDATE vehiculos SET baja_motivo = ?, baja_usuario_id = ?, baja_origen = 'Baja masiva'
                           WHERE placa = ?""", (SIN_MOTIVO_BAJA, log["usuario_id"], v["placa"]))
            # 3) El resto de bajas: sin registro de quién.
            conn.execute("UPDATE vehiculos SET baja_motivo = ? WHERE estado = 'baja' AND baja_motivo IS NULL",
                         (SIN_MOTIVO_BAJA,))
        finally:
            conn.executescript(TRIGGERS_ACTUALIZADO_EN_SQL)


# Prompt 10 / 21c punto 2 -- columnas nuevas (todas aditivas).
_COLUMNAS_ESTUDIO_P10 = {
    "estudios_masivos": (
        ("alcance", "TEXT"),                       # RGM / JUDICIAL / COMPLETO (NULL = estudio viejo Etapa 5)
        ("lote_tamano", "INTEGER"),
        ("pausa_lote_seg", "INTEGER"),
        ("espera_min", "INTEGER"),
        ("espera_max", "INTEGER"),
        ("errores_seguidos", "INTEGER NOT NULL DEFAULT 0"),
        ("proximo_en", "REAL"),                    # segundos epoch: cuándo puede salir la siguiente placa
        ("en_lote", "INTEGER NOT NULL DEFAULT 0"),  # placas ya hechas del lote actual
        ("lote_actual", "INTEGER NOT NULL DEFAULT 1"),
        ("motivo_pausa", "TEXT"),
        ("omitidas", "INTEGER NOT NULL DEFAULT 0"),
        ("terminado_en", "TEXT"),
        ("aviso_visto", "INTEGER NOT NULL DEFAULT 1"),
    ),
    "cola_estudio": (("rgm_item_id", "INTEGER"),),
    "rgm_cola": (("estudio_id", "INTEGER"),),
}

ESTUDIO_P10_TABLAS_SQL = """
-- Prompt 10: lo último que se sabe de cada placa consultada (RGM,
-- Judicial, error), para filtrar y contar las ~108.000 placas sin abrir
-- cada snapshot. Se actualiza en cada resultado (rgm_cola.completar_item)
-- y en cada error final. acreedor_original = texto tal cual del RGM.
CREATE TABLE IF NOT EXISTS resumen_placa (
    placa               TEXT PRIMARY KEY,
    rgm_en              TEXT,
    rgm_estado          TEXT,
    acreedor_original   TEXT,
    acreedor            TEXT,
    banco_original      TEXT,
    acreedor_carga      TEXT,
    judicial_en         TEXT,
    procesos            INTEGER NOT NULL DEFAULT 0,
    procesos_financiera INTEGER NOT NULL DEFAULT 0,
    error_en            TEXT,
    error_texto         TEXT,
    actualizado_en      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_resumen_placa_rgm ON resumen_placa (rgm_en);

-- Prompt 10 punto 0b: "Revisada" a mano (la automática sale de tener RGM
-- o Judicial). Quién y cuándo; el log de Auditoría es uno por grupo.
CREATE TABLE IF NOT EXISTS placas_revisadas (
    placa       TEXT PRIMARY KEY,
    revisada_en TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    usuario_id  INTEGER,
    FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
);
"""


def _migrar_estudio_prompt10():
    """
    Prompt 10 / 21c punto 2 (aditiva; copia de la base antes, solo la vez
    que hay algo que agregar): columnas de ritmo del estudio, el enlace
    cola_estudio -> rgm_cola, el `estudio_id` de rgm_cola, y las tablas
    resumen_placa y placas_revisadas. resumen_placa se llena una vez con
    los snapshots que ya existen. Los estudios viejos (Etapa 5, sin
    alcance) no se tocan: el estudio nuevo los ignora.
    """
    with get_connection() as conn:
        faltan = []
        for tabla, columnas in _COLUMNAS_ESTUDIO_P10.items():
            existentes = {f["name"] for f in conn.execute(f"PRAGMA table_info({tabla})")}
            faltan += [(tabla, c, t) for c, t in columnas if c not in existentes]
        tablas = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        falta_resumen = "resumen_placa" not in tablas
        falta_tablas = falta_resumen or "placas_revisadas" not in tablas
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not (faltan or falta_tablas):
        return
    if hay_filas:
        respaldar_base("antes-estudio-masivo-prompt21c")
    with get_connection() as conn:
        for tabla, columna, tipo in faltan:
            conn.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {tipo}")
        conn.executescript(ESTUDIO_P10_TABLAS_SQL)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rgm_cola_estudio ON rgm_cola (estudio_id)")
    if falta_resumen:
        import estudio_masivo
        estudio_masivo.reconstruir_resumen()


def _migrar_acreedores_prompt21c():
    """
    Prompt 21c punto 3 (aditiva; copia de la base antes, solo la vez que
    hay algo que agregar): resumen_placa.acreedor (nombre normalizado; el
    texto original sigue en acreedor_original) y la tabla editable
    acreedores_equivalencias con las equivalencias de arranque.
    """
    import acreedores

    with get_connection() as conn:
        columnas = {f["name"] for f in conn.execute("PRAGMA table_info(resumen_placa)")}
        tablas = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        falta_col = "acreedor" not in columnas
        falta_tabla = "acreedores_equivalencias" not in tablas
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not (falta_col or falta_tabla):
        return
    if hay_filas:
        respaldar_base("antes-acreedores-prompt21c")
    with get_connection() as conn:
        if falta_col:
            conn.execute("ALTER TABLE resumen_placa ADD COLUMN acreedor TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resumen_placa_acreedor ON resumen_placa (acreedor)")
        conn.executescript(acreedores.TABLA_SQL)
        if falta_tabla:
            conn.executemany("INSERT OR IGNORE INTO acreedores_equivalencias (contiene, nombre) VALUES (?, ?)",
                             acreedores.EQUIVALENCIAS_INICIALES)
    acreedores.recalcular_todos()


def _migrar_acreedor_carga_prompt21d():
    """
    Prompt 21d (aditiva; copia de la base antes, solo la vez que hay algo
    que agregar): resumen_placa.banco_original (el banco que vino en la
    carga, tal cual) y acreedor_carga (normalizado con la misma tabla de
    equivalencias), llenados desde vehiculos.banco. Se usa solo cuando la
    placa no tiene RGM: el RGM siempre manda.
    """
    import acreedores

    with get_connection() as conn:
        columnas = {f["name"] for f in conn.execute("PRAGMA table_info(resumen_placa)")}
        faltan = [c for c in ("banco_original", "acreedor_carga") if c not in columnas]
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not faltan:
        return
    if hay_filas:
        respaldar_base("antes-acreedor-carga-prompt21d")
    with get_connection() as conn:
        for columna in faltan:
            conn.execute(f"ALTER TABLE resumen_placa ADD COLUMN {columna} TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resumen_placa_acreedor_carga ON resumen_placa (acreedor_carga)")
        # Equivalencias que se agregaron en el 21d (una sola vez; si ya
        # existen, no se tocan).
        conn.executemany("INSERT OR IGNORE INTO acreedores_equivalencias (contiene, nombre) VALUES (?, ?)",
                         acreedores.EQUIVALENCIAS_NUEVAS_21D)
    acreedores.recalcular_todos()
    acreedores.actualizar_carga()


# ---------------------------------------------------------------------------
# Prompt 27 A2: resumen_estudio -- una fila por placa (activa o no) con lo
# que cuentan y filtran Estudio masivo y las tarjetas de acreedor, para no
# unir vehiculos + resumen_placa + placas_revisadas (109.000 filas) en cada
# página. La mantienen triggers en cada escritura de esas tres tablas, y se
# rehace entera al arrancar (por si algo la desvió). El grado NO se guarda:
# cambia con el día (sale de fecha_ingreso y grado_asignado al consultar).
# ---------------------------------------------------------------------------

RESUMEN_ESTUDIO_TABLA_SQL = """
CREATE TABLE IF NOT EXISTS resumen_estudio (
    placa               TEXT PRIMARY KEY,
    estado              TEXT,
    fecha_ingreso       TEXT,
    grado_asignado      INTEGER,
    rgm_en              TEXT,
    judicial_en         TEXT,
    error_en            TEXT,
    procesos            INTEGER NOT NULL DEFAULT 0,
    tiene_rgm           INTEGER NOT NULL DEFAULT 0,
    tiene_judicial      INTEGER NOT NULL DEFAULT 0,
    demanda_financiera  INTEGER NOT NULL DEFAULT 0,
    revisada            INTEGER NOT NULL DEFAULT 0,
    acreedor            TEXT,
    acreedor_fuente     TEXT,
    acreedor_clave      TEXT NOT NULL DEFAULT '__sin__'
);
CREATE INDEX IF NOT EXISTS idx_resumen_estudio_estado_fecha ON resumen_estudio (estado, fecha_ingreso, revisada);
CREATE INDEX IF NOT EXISTS idx_resumen_estudio_estado_acreedor
    ON resumen_estudio (estado, acreedor_clave, acreedor_fuente);
"""

# La fila de una placa sale de sus tres tablas (misma regla que antes en
# estudio_masivo y acreedores: el RGM manda; sin RGM, el banco de la carga).
_RESUMEN_ESTUDIO_SELECT = """
SELECT v.placa, v.estado, v.fecha_ingreso, v.grado_asignado,
       r.rgm_en, r.judicial_en, r.error_en, COALESCE(r.procesos, 0),
       r.rgm_en IS NOT NULL, r.judicial_en IS NOT NULL, COALESCE(r.procesos_financiera, 0) > 0,
       (r.rgm_en IS NOT NULL OR r.judicial_en IS NOT NULL OR pr.placa IS NOT NULL),
       CASE WHEN r.rgm_en IS NOT NULL THEN r.acreedor ELSE r.acreedor_carga END,
       CASE WHEN r.rgm_en IS NOT NULL THEN (CASE WHEN r.acreedor IS NOT NULL THEN 'rgm' END)
            WHEN r.acreedor_carga IS NOT NULL THEN 'carga' END,
       CASE WHEN r.rgm_en IS NOT NULL AND r.acreedor IS NULL THEN '__ninguno__'
            WHEN (CASE WHEN r.rgm_en IS NOT NULL THEN r.acreedor ELSE r.acreedor_carga END) IS NULL THEN '__sin__'
            ELSE (CASE WHEN r.rgm_en IS NOT NULL THEN r.acreedor ELSE r.acreedor_carga END) END
FROM vehiculos v
LEFT JOIN resumen_placa r ON r.placa = v.placa
LEFT JOIN placas_revisadas pr ON pr.placa = v.placa
"""
_RESUMEN_ESTUDIO_COLUMNAS = ("placa, estado, fecha_ingreso, grado_asignado, rgm_en, judicial_en, error_en, procesos, "
                             "tiene_rgm, tiene_judicial, demanda_financiera, revisada, acreedor, acreedor_fuente, "
                             "acreedor_clave")


def _refrescar_resumen_estudio_sql(placa: str) -> str:
    # DELETE + INSERT (no INSERT OR REPLACE): dentro de un trigger, el "OR"
    # de la sentencia de afuera (p. ej. INSERT OR IGNORE) reemplaza el del
    # trigger y la fila vieja quedaría sin cambiar.
    return (f"DELETE FROM resumen_estudio WHERE placa = {placa};\n"
            f"    INSERT INTO resumen_estudio ({_RESUMEN_ESTUDIO_COLUMNAS}) {_RESUMEN_ESTUDIO_SELECT}"
            f" WHERE v.placa = {placa};")


# (nombre, cuándo, qué placas refrescar)
_RESUMEN_ESTUDIO_TRIGGERS = (
    ("vehiculos_alta", "AFTER INSERT ON vehiculos", ("NEW.placa",)),
    ("vehiculos_cambio", "AFTER UPDATE OF placa, estado, fecha_ingreso, grado_asignado ON vehiculos",
     ("OLD.placa", "NEW.placa")),
    ("vehiculos_borrado", "AFTER DELETE ON vehiculos", ("OLD.placa",)),
    ("resumen_alta", "AFTER INSERT ON resumen_placa", ("NEW.placa",)),
    ("resumen_cambio", "AFTER UPDATE ON resumen_placa", ("OLD.placa", "NEW.placa")),
    ("resumen_borrado", "AFTER DELETE ON resumen_placa", ("OLD.placa",)),
    ("revisada_alta", "AFTER INSERT ON placas_revisadas", ("NEW.placa",)),
    ("revisada_cambio", "AFTER UPDATE ON placas_revisadas", ("OLD.placa", "NEW.placa")),
    ("revisada_borrado", "AFTER DELETE ON placas_revisadas", ("OLD.placa",)),
)
PREFIJO_TRIGGERS_RESUMEN_ESTUDIO = "trg_resumen_estudio_"


def quitar_triggers_resumen_estudio(conn):
    """Quita los triggers de resumen_estudio (se vuelven a crear al
    arrancar). SQLite no deja quitar una columna que un trigger usa."""
    for (nombre,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE ?",
                                  (PREFIJO_TRIGGERS_RESUMEN_ESTUDIO + "%",)).fetchall():
        conn.execute(f"DROP TRIGGER IF EXISTS {nombre}")


def _crear_triggers_resumen_estudio(conn):
    """Los crea de nuevo cada vez (DROP + CREATE): si la regla cambia en
    una versión nueva, la base usa la nueva al arrancar."""
    quitar_triggers_resumen_estudio(conn)
    for nombre, cuando, placas in _RESUMEN_ESTUDIO_TRIGGERS:
        cuerpo = "\n    ".join(_refrescar_resumen_estudio_sql(p) for p in dict.fromkeys(placas))
        conn.execute(f"CREATE TRIGGER {PREFIJO_TRIGGERS_RESUMEN_ESTUDIO}{nombre} {cuando}\nBEGIN\n    {cuerpo}\nEND")


def reconstruir_resumen_estudio() -> int:
    """Rehace resumen_estudio entera desde vehiculos + resumen_placa +
    placas_revisadas. Devuelve cuántas filas quedaron."""
    with get_connection() as conn:
        conn.execute("DELETE FROM resumen_estudio")
        conn.execute(f"INSERT INTO resumen_estudio ({_RESUMEN_ESTUDIO_COLUMNAS}) {_RESUMEN_ESTUDIO_SELECT}")
        return conn.execute("SELECT COUNT(*) FROM resumen_estudio").fetchone()[0]


def _migrar_resumen_estudio_prompt27():
    """
    Prompt 27 A2 (aditiva; copia de la base antes, solo la vez que la tabla
    no existe): crea resumen_estudio con sus índices. En CADA arranque
    vuelve a crear los triggers y la rehace entera (~1 s con 109.000
    placas), así nunca queda desviada de las tablas de verdad.
    """
    with get_connection() as conn:
        existe = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'resumen_estudio'").fetchone() is not None
        hay_filas = conn.execute("SELECT 1 FROM vehiculos LIMIT 1").fetchone() is not None
    if not existe and hay_filas:
        respaldar_base("antes-resumen-estudio-prompt27")
    with get_connection() as conn:
        conn.executescript(RESUMEN_ESTUDIO_TABLA_SQL)
        _crear_triggers_resumen_estudio(conn)
    reconstruir_resumen_estudio()


def inicializar_db():
    """Crea las tablas e índices si no existen, y aplica migraciones aditivas
    sobre tablas ya existentes. Es seguro llamarla varias veces."""
    ordenar_respaldos()
    _migrar_journal_mode_wal()
    _migrar_snapshots_sin_fk()
    with get_connection() as conn:
        _migrar_rgm_cola_alcance(conn)  # ANTES del executescript: DROP si corresponde
        conn.executescript(SCHEMA_SQL)
        _migrar_columnas_login(conn)
        _migrar_columnas_logs(conn)
    # Se ejecuta con conexión propia (ver docstring) y después de que
    # username/password_hash ya existan, para que la tabla reconstruida
    # las conserve.
    _migrar_rol_operador()
    # Se ejecuta DESPUÉS de _migrar_rol_operador a propósito: si esa
    # migración de rol alguna vez tuviera que reconstruir la tabla
    # `usuarios` (hoy ya no aplica, la base real quedó migrada en la
    # Etapa 4.5), su copia de columnas es una lista fija que no incluye
    # estas nuevas columnas operativas; agregarlas antes se perdería en
    # esa reconstrucción. Corriendo esta migración después, nunca hay
    # nada que perder.
    with get_connection() as conn:
        _migrar_columnas_operativas(conn)
        _migrar_codigo_operativo(conn)
        _migrar_columnas_vehiculo_nexcam(conn)
        _migrar_columnas_vehiculo_rgm(conn)
        _migrar_columnas_vehiculo_consolidado(conn)
        _migrar_prioridad_rgm_cola(conn)
    _migrar_actualizado_en_vehiculos()
    _migrar_grado_asignado()
    _migrar_motivo_baja()
    _migrar_estudio_prompt10()
    _migrar_acreedores_prompt21c()
    _migrar_acreedor_carga_prompt21d()
    _migrar_resumen_estudio_prompt27()
    _migrar_indices_velocidad()
    _migrar_backfill_rgm_a_vehiculos()
    optimizar_db()
    print(f"Base de datos inicializada en: {DB_PATH}")


# ---------------------------------------------------------------------------
# Excepciones propias
# ---------------------------------------------------------------------------

class PlacaDuplicadaError(Exception):
    """Se lanza al intentar insertar una placa que ya existe."""


class RegistroNoEncontradoError(Exception):
    """Se lanza cuando se busca/actualiza un registro que no existe."""


class ValorInvalidoError(Exception):
    """Se lanza cuando un valor no cumple con los valores permitidos."""


# ---------------------------------------------------------------------------
# CRUD: usuarios
# ---------------------------------------------------------------------------

def _normalizar_username(username: str):
    """
    Normaliza el username a minúsculas para que el login sea insensible a
    mayúsculas/minúsculas ('Admin', 'ADMIN' y 'admin' son la misma cuenta).
    Se aplica tanto al guardar como al buscar, así el índice UNIQUE de la
    columna también impide crear dos cuentas que solo difieran en el case.
    """
    return username.strip().lower() if username else None


def crear_usuario(
    telegram_id: int,
    nombre: str,
    rol: str,
    username: str = None,
    password_hash: str = None,
) -> int:
    """
    Registra un nuevo usuario autorizado. Devuelve el id creado.

    `username`/`password_hash` son opcionales: un usuario creado solo para
    el bot de Telegram (por ejemplo, por un caller externo a este dashboard)
    puede omitirlos y simplemente no tendrá acceso de login web hasta que
    se le asignen con `establecer_credenciales`.

    También asigna el siguiente `codigo_operativo` disponible (Etapa 5
    §35): un código de 4 dígitos independiente del id de SQLite, que la
    desactivación lógica nunca libera.
    """
    if rol not in ROLES_USUARIO:
        raise ValorInvalidoError(f"Rol inválido: {rol}. Use uno de {ROLES_USUARIO}")

    with get_connection() as conn:
        fila = conn.execute(
            "SELECT COALESCE(MAX(CAST(codigo_operativo AS INTEGER)), 0) AS maximo FROM usuarios"
        ).fetchone()
        siguiente_codigo = f"{fila['maximo'] + 1:04d}"

        cur = conn.execute(
            """INSERT INTO usuarios (telegram_id, nombre, rol, username, password_hash, codigo_operativo)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (telegram_id, nombre, rol, _normalizar_username(username), password_hash, siguiente_codigo),
        )
        return cur.lastrowid


def telegram_id_provisional() -> int:
    """
    Número provisional para `telegram_id` cuando el usuario se crea sin
    Telegram. La columna es NOT NULL UNIQUE, así que se usan números
    negativos (-1, -2, ...): Telegram nunca asigna IDs negativos a personas,
    así que no chocan con uno real. Se reemplaza cuando se vincule su Telegram.
    """
    with get_connection() as conn:
        fila = conn.execute("SELECT MIN(telegram_id) AS minimo FROM usuarios").fetchone()
    minimo = fila["minimo"] if fila and fila["minimo"] is not None else 0
    return min(minimo, 0) - 1


def obtener_usuario_por_telegram_id(telegram_id: int):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM usuarios WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return dict(row) if row else None


def obtener_usuario_por_username(username: str):
    """
    Busca un usuario por su nombre de login web (no por telegram_id).
    Insensible a mayúsculas/minúsculas: compara con LOWER(username) en vez
    de solo confiar en que el valor guardado ya esté en minúsculas, para
    que también funcione con cuentas creadas antes de esta normalización.
    """
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM usuarios WHERE LOWER(username) = ?",
            (_normalizar_username(username),),
        ).fetchone()
        return dict(row) if row else None


def establecer_credenciales(usuario_id: int, username: str, password_hash: str):
    """
    Asigna o actualiza el username y el hash de contraseña de un usuario
    existente. Usada por crear_admin.py (ejecutado manualmente en la
    terminal) y, más adelante, por la gestión de usuarios del dashboard.
    Nunca recibe la contraseña en texto plano: siempre un hash ya calculado.
    """
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE usuarios SET username = ?, password_hash = ? WHERE id = ?",
            (_normalizar_username(username), password_hash, usuario_id),
        )
        if cur.rowcount == 0:
            raise RegistroNoEncontradoError(f"Usuario id={usuario_id} no existe")


def listar_usuarios(solo_activos: bool = True):
    query = "SELECT * FROM usuarios"
    if solo_activos:
        query += " WHERE estado = 'activo'"
    query += " ORDER BY nombre"

    with get_connection() as conn:
        return [dict(r) for r in conn.execute(query).fetchall()]


def cambiar_estado_usuario(usuario_id: int, nuevo_estado: str):
    if nuevo_estado not in ESTADOS_USUARIO:
        raise ValorInvalidoError(f"Estado inválido: {nuevo_estado}")

    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE usuarios SET estado = ? WHERE id = ?", (nuevo_estado, usuario_id)
        )
        if cur.rowcount == 0:
            raise RegistroNoEncontradoError(f"Usuario id={usuario_id} no existe")


# ---------------------------------------------------------------------------
# CRUD: vehiculos
# ---------------------------------------------------------------------------

def insertar_placa(
    placa: str,
    tipo_vehiculo: str,
    usuario_id: int,
    observaciones: str = None,
) -> int:
    """
    Inserta una nueva placa en estado 'activo' y registra el log de auditoría.
    Lanza PlacaDuplicadaError si la placa ya existe.
    """
    placa = placa.strip().upper()

    if tipo_vehiculo not in TIPOS_VEHICULO:
        raise ValorInvalidoError(
            f"Tipo de vehículo inválido. Usa uno de: {', '.join(TIPOS_VEHICULO)}."
        )

    with get_connection() as conn:
        existente = conn.execute(
            "SELECT id FROM vehiculos WHERE placa = ?", (placa,)
        ).fetchone()
        if existente:
            raise PlacaDuplicadaError(f"La placa {placa} ya existe en el sistema.")

        cur = conn.execute(
            """INSERT INTO vehiculos (placa, tipo_vehiculo, observaciones, actualizado_en)
               VALUES (?, ?, ?, datetime('now', 'localtime'))""",
            (placa, tipo_vehiculo, observaciones),
        )
        vehiculo_id = cur.lastrowid

        _registrar_log(conn, usuario_id, "ALTA_PLACA", placa, observaciones)
        return vehiculo_id


# Prompt 3 bloque A: campos del vehículo que una carga masiva puede traer
# además de placa/tipo/observaciones -- banco/deudor_nombre/deudor_documento/
# direcciones son sensibles (solo Admin, ver _migrar_columnas_vehiculo_consolidado);
# marca/linea/modelo/color/tipo_servicio/clase no lo son.
CAMPOS_VEHICULO_CARGA_MASIVA = (
    "banco", "deudor_nombre", "deudor_documento", "direcciones",
    "marca", "linea", "modelo", "color", "tipo_servicio", "clase",
)


def aplicar_carga_masiva(items: list, usuario_id: int, registrar_auditoria_individual: bool = True) -> dict:
    """
    Prompt 3 bloque A: "la MISMA función de carga se usa en la web y en
    Telegram" -- usada tanto por el pegado de texto (vehiculos.
    procesar_carga_masiva_texto) como por la carga desde archivo
    (carga_archivos.py). A diferencia de insertar_placa (que SOLO inserta
    y lanza PlacaDuplicadaError si la placa ya existe, sea cual sea su
    estado), esta:
    - si la placa no existe: la inserta (fecha_ingreso = la que traiga el
      item en "fecha_ingreso_original" -- la fecha real de ingreso que
      traen archivos históricos como CARGAR_base_consolidada.csv -- o
      "ahora" si no trae ninguna).
    - si existe y está ACTIVA: actualiza solo los campos de
      CAMPOS_VEHICULO_CARGA_MASIVA que el item trae con un valor no vacío
      (lo que no traiga se conserva) y NUNCA toca fecha_ingreso ni estado.
    - si existe y está DADA DE BAJA: no la toca (ninguna reactivación es
      automática) -- queda en "de_baja_no_tocadas" para que quien cargó
      decida a mano si debe reactivarla.
    Cada item es un dict: {"placa", "tipo_vehiculo" (por defecto "carro"),
    "observaciones", "fecha_ingreso_original", y cualquiera de
    CAMPOS_VEHICULO_CARGA_MASIVA}. `registrar_auditoria_individual=False`
    deja de registrar un ALTA_PLACA por cada placa nueva -- lo usa
    carga_archivos.py para no escribir cientos de miles de filas en
    logs_auditoria en la carga de un archivo enorme; en su lugar, el
    llamador deja un único log resumen del trabajo completo.
    """
    resumen = {"insertadas": [], "actualizadas": [], "sin_cambios": [], "de_baja_no_tocadas": [], "invalidas": []}
    campos_actualizables_en_existente = (*CAMPOS_VEHICULO_CARGA_MASIVA, "observaciones")

    with get_connection() as conn:
        for item in items:
            placa = (item.get("placa") or "").strip().upper()
            if not placa:
                continue
            tipo_vehiculo = item.get("tipo_vehiculo") or "carro"
            if tipo_vehiculo not in TIPOS_VEHICULO:
                resumen["invalidas"].append(placa)
                continue

            existente = conn.execute("SELECT estado FROM vehiculos WHERE placa = ?", (placa,)).fetchone()
            if existente is None:
                campos_extra = {campo: item[campo] for campo in CAMPOS_VEHICULO_CARGA_MASIVA if item.get(campo)}
                fecha_ingreso = item.get("fecha_ingreso_original") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                # actualizado_en = ahora aunque fecha_ingreso sea histórica:
                # es lo que hace que la app reciba la placa (Prompt 11 punto 1).
                columnas = ["placa", "tipo_vehiculo", "observaciones", "fecha_ingreso", *campos_extra.keys()]
                valores = [placa, tipo_vehiculo, item.get("observaciones"), fecha_ingreso, *campos_extra.values()]
                conn.execute(
                    f"INSERT INTO vehiculos ({', '.join(columnas)}, actualizado_en) "
                    f"VALUES ({', '.join('?' for _ in columnas)}, datetime('now', 'localtime'))",
                    valores,
                )
                if registrar_auditoria_individual:
                    _registrar_log(conn, usuario_id, "ALTA_PLACA", placa, item.get("observaciones"))
                resumen["insertadas"].append(placa)
            elif existente["estado"] == "baja":
                resumen["de_baja_no_tocadas"].append(placa)
            else:
                # "observaciones" sí se puede actualizar en una placa activa
                # (a diferencia de fecha_ingreso_original, que solo cuenta
                # al insertar); el resto son los campos del archivo.
                campos_extra = {campo: item[campo] for campo in campos_actualizables_en_existente if item.get(campo)}
                if campos_extra:
                    asignaciones = ", ".join(f"{c} = ?" for c in campos_extra)
                    conn.execute(f"UPDATE vehiculos SET {asignaciones}, actualizado_en = datetime('now', 'localtime') "
                                 "WHERE placa = ?",
                                 (*campos_extra.values(), placa))
                    resumen["actualizadas"].append(placa)
                else:
                    resumen["sin_cambios"].append(placa)

    # Prompt 21d: el banco de la carga alimenta el acreedor "(según carga)".
    con_banco = [(i.get("placa") or "").strip().upper() for i in items if i.get("banco")]
    if con_banco:
        import acreedores
        acreedores.actualizar_carga(con_banco)
    return resumen


def buscar_placa(placa: str):
    placa = placa.strip().upper()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM vehiculos WHERE placa = ?", (placa,)
        ).fetchone()
        return dict(row) if row else None


def obtener_ficha_vehiculo(placa: str):
    """
    Ficha completa de un vehículo para /consulta: sus propios datos más
    quién lo dio de alta. `vehiculos` no guarda el usuario_id de quien
    registró la placa (por diseño: cualquier usuario_id enviado por el
    cliente sería falsificable), así que ese dato se resuelve leyendo el
    evento ALTA_PLACA correspondiente en logs_auditoria (que sí guarda un
    usuario_id de servidor, nunca de formulario). None si la placa no existe.
    """
    vehiculo = buscar_placa(placa)
    if vehiculo is None:
        return None

    with get_connection() as conn:
        fila_alta = conn.execute(
            """SELECT u.nombre FROM logs_auditoria l
               JOIN usuarios u ON u.id = l.usuario_id
               WHERE l.placa_afectada = ? AND l.accion = 'ALTA_PLACA'
               ORDER BY l.fecha_hora ASC LIMIT 1""",
            (vehiculo["placa"],),
        ).fetchone()

    vehiculo["registrado_por"] = fila_alta["nombre"] if fila_alta else None
    return vehiculo


def listar_logs_de_placa(placa: str):
    """
    Historial de una placa para /historial/{placa}: reutiliza
    logs_auditoria (no crea una tabla de historial nueva), filtrando por
    placa directamente en SQL y resolviendo el nombre del usuario con un
    JOIN, para no mostrar solo un "Usuario ID" en la interfaz. Más
    reciente primero.
    """
    placa = placa.strip().upper()
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT l.*, u.nombre AS usuario_nombre, u.username AS usuario_username
               FROM logs_auditoria l
               LEFT JOIN usuarios u ON u.id = l.usuario_id
               WHERE l.placa_afectada = ?
               ORDER BY l.fecha_hora DESC""",
            (placa,),
        ).fetchall()
        return [dict(f) for f in filas]


VEHICULOS_POR_PAGINA = 100


def _filtro_inventario(query: str = None, estado: str = None, grado: int = None, acreedor: str = None) -> tuple:
    if estado is not None and estado not in ESTADOS_VEHICULO:
        raise ValorInvalidoError(f"Estado inválido: {estado}")
    condiciones, params = [], []
    if acreedor:
        # Prompt 21c punto 3 (solo Admin; vehiculos.py decide quién lo usa).
        # Prompt 21d: el del RGM, o si no hay RGM, el de la carga.
        if acreedor == "__sin__":
            condiciones.append("placa NOT IN (SELECT placa FROM resumen_placa "
                               "WHERE rgm_en IS NOT NULL OR acreedor_carga IS NOT NULL)")
        elif acreedor == "__ninguno__":
            condiciones.append("placa IN (SELECT placa FROM resumen_placa WHERE rgm_en IS NOT NULL AND acreedor IS NULL)")
        else:
            condiciones.append("placa IN (SELECT placa FROM resumen_placa "
                               "WHERE (CASE WHEN rgm_en IS NOT NULL THEN acreedor ELSE acreedor_carga END) = ?)")
            params.append(acreedor)
    if grado in (1, 2, 3):
        # Prompt 21c: grado efectivo (a mano o por tiempo), ver camara.sql_grado_placa.
        import camara

        expresion, params_grado = camara.sql_grado_placa()
        condiciones.append(f"{expresion} = ?")
        params.extend([*params_grado, grado])
    if query:
        condiciones.append("UPPER(placa) LIKE ?")
        params.append(f"%{query.strip().upper()}%")
    if estado:
        condiciones.append("estado = ?")
        params.append(estado)
    return (" WHERE " + " AND ".join(condiciones)) if condiciones else "", params


def buscar_vehiculos(query: str = None, estado: str = None, limite: int = VEHICULOS_POR_PAGINA,
                     desplazamiento: int = 0, grado: int = None, acreedor: str = None):
    """
    Una PÁGINA del Inventario (Prompt 11 punto 3): búsqueda por placa
    (parcial, sin importar mayúsculas) y filtro por estado, más recientes
    primero, nunca más de `limite` filas. Antes traía las 108.700 placas
    de una (7,8 s y ~100 MB de HTML). El total va aparte: contar_vehiculos.
    Solo las columnas que pinta la tabla.
    """
    donde, params = _filtro_inventario(query, estado, grado, acreedor)
    # Con búsqueda, "+fecha_ingreso" impide que SQLite recorra el índice de
    # fecha fila por fila buscando coincidencias (725 ms con "GCT"): filtra
    # primero y ordena solo lo que coincidió. Sin búsqueda, el índice
    # (estado, fecha_ingreso) da la página directo.
    orden = "+fecha_ingreso DESC, id DESC" if query else "fecha_ingreso DESC, id DESC"
    sql = (f"SELECT placa, tipo_vehiculo, estado, marca, linea, fecha_ingreso, fecha_baja, grado_asignado "
           f"FROM vehiculos{donde} ORDER BY {orden} LIMIT ? OFFSET ?")
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, [*params, int(limite), max(int(desplazamiento), 0)])]


def contar_vehiculos(query: str = None, estado: str = None, grado: int = None, acreedor: str = None) -> int:
    """COUNT(*) en SQL con el mismo filtro que buscar_vehiculos."""
    donde, params = _filtro_inventario(query, estado, grado, acreedor)
    with get_connection() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM vehiculos{donde}", params).fetchone()[0]


def buscar_vehiculos_vivo(q: str, estado: str = None, limite: int = 50):
    """
    Búsqueda "mientras se escribe" (Prompt 6c punto 2): por PREFIJO (la
    placa EMPIEZA por q) y por "contiene" (q en cualquier posición), con
    los prefijos primero -- usada tanto por el filtro en vivo de
    Vehículos (con `estado`, para respetar Todos/Activos/Dados de baja)
    como por las sugerencias de Consulta (sin `estado`). Reemplaza a la
    antigua buscar_placas_por_prefijo (solo prefijo, sin "contiene").
    """
    q = (q or "").strip().upper()
    if not q:
        return []
    if estado is not None and estado not in ESTADOS_VEHICULO:
        raise ValorInvalidoError(f"Estado inválido: {estado}")

    comodin = q.replace("%", "\\%").replace("_", "\\_")
    sql = """
        SELECT placa, tipo_vehiculo, estado, marca, linea, fecha_ingreso, fecha_baja, grado_asignado,
               (UPPER(placa) LIKE ? ESCAPE '\\') AS es_prefijo
        FROM vehiculos
        WHERE UPPER(placa) LIKE ? ESCAPE '\\'
    """
    params = [comodin + "%", "%" + comodin + "%"]
    if estado:
        sql += " AND estado = ?"
        params.append(estado)
    sql += " ORDER BY es_prefijo DESC, placa ASC LIMIT ?"
    params.append(limite)

    with get_connection() as conn:
        return [dict(f) for f in conn.execute(sql, params).fetchall()]


def obtener_resumen_vehiculos():
    """
    Conteos agregados de vehículos para el Dashboard, en una sola consulta
    (evita traer todas las filas a Python solo para contarlas). Devuelve
    0 en cada campo cuando la tabla está vacía (COALESCE), nunca None.
    """
    with get_connection() as conn:
        fila = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN estado = 'activo' THEN 1 ELSE 0 END), 0) AS activos,
                COALESCE(SUM(CASE WHEN estado = 'baja' THEN 1 ELSE 0 END), 0) AS bajas,
                COALESCE(SUM(CASE WHEN estado = 'activo' AND tipo_vehiculo = 'carro' THEN 1 ELSE 0 END), 0) AS carros_activos,
                COALESCE(SUM(CASE WHEN estado = 'activo' AND tipo_vehiculo = 'moto' THEN 1 ELSE 0 END), 0) AS motos_activas
            FROM vehiculos
            """
        ).fetchone()
        return dict(fila)


def obtener_resumen_usuarios():
    """Conteos agregados de usuarios para el Dashboard, en una sola consulta."""
    with get_connection() as conn:
        fila = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN estado = 'activo' THEN 1 ELSE 0 END), 0) AS activos
            FROM usuarios
            """
        ).fetchone()
        return dict(fila)


def resumen_camara_operadores():
    """FASE 7 ('Hoy'): cuántos Operadores activos están en cada estado
    CAMARA guardado (lectura directa, perezosa como el resto del
    proyecto -- no recalcula aquí, cada usuario ya se recalculó la
    última vez que se mostró su ficha/lista)."""
    with get_connection() as conn:
        fila = conn.execute(
            """SELECT
                COALESCE(SUM(CASE WHEN estado_camara = 'ACTIVA' THEN 1 ELSE 0 END), 0) AS activa,
                COALESCE(SUM(CASE WHEN estado_camara = 'EN_ALERTA' THEN 1 ELSE 0 END), 0) AS en_alerta,
                COALESCE(SUM(CASE WHEN estado_camara = 'SUSPENDIDA' THEN 1 ELSE 0 END), 0) AS suspendida
               FROM usuarios WHERE rol = 'Operador' AND estado = 'activo'"""
        ).fetchone()
        return dict(fila)


def validar_motivo_baja(motivo: str) -> str:
    motivo = (motivo or "").strip()
    if motivo not in MOTIVOS_BAJA:
        raise ValorInvalidoError("Elige el motivo de la baja.")
    return motivo


def _registrar_historial_estado(conn, placa: str, accion: str, motivo, detalle, usuario_id, origen):
    conn.execute(
        """INSERT INTO historial_estado_placa (placa, accion, motivo, detalle, usuario_id, origen)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (placa, accion, motivo, detalle, usuario_id, origen))


def cambiar_estado_a_baja(placa: str, usuario_id: int, observaciones: str = None, motivo: str = None,
                          detalle: str = None, origen: str = "Ficha"):
    """
    Da de baja una placa. Requiere confirmación manual del usuario que llama
    a esta función (no se invoca automáticamente desde ningún proceso).
    Prompt 21b: guarda motivo (de MOTIVOS_BAJA), detalle, quién y origen
    en la placa, en su historial y en el log BAJA_PLACA. `observaciones`
    (el motivo por el que la placa ESTÁ en la lista) ya no se pisa con el
    texto de la baja salvo que el llamador lo pida explícitamente.
    """
    placa = placa.strip().upper()
    motivo = validar_motivo_baja(motivo) if motivo is not None else SIN_MOTIVO_BAJA
    detalle = (detalle or "").strip() or None
    if origen not in ORIGENES_BAJA:
        raise ValorInvalidoError(f"Origen de baja inválido: {origen}")

    with get_connection() as conn:
        actual = conn.execute(
            "SELECT * FROM vehiculos WHERE placa = ?", (placa,)
        ).fetchone()
        if not actual:
            raise RegistroNoEncontradoError(f"La placa {placa} no existe")
        if actual["estado"] == "baja":
            raise ValorInvalidoError(f"La placa {placa} ya está dada de baja")

        campos = ["estado = 'baja'", "fecha_baja = datetime('now', 'localtime')",
                  "actualizado_en = datetime('now', 'localtime')",
                  "baja_motivo = ?", "baja_detalle = ?", "baja_usuario_id = ?", "baja_origen = ?"]
        params = [motivo, detalle, usuario_id, origen]
        if observaciones is not None:
            campos.append("observaciones = ?")
            params.append(observaciones)
        params.append(placa)

        conn.execute(
            f"UPDATE vehiculos SET {', '.join(campos)} WHERE placa = ?", params
        )
        _registrar_historial_estado(conn, placa, "BAJA", motivo, detalle, usuario_id, origen)
        _registrar_log(conn, usuario_id, "BAJA_PLACA", placa, detalle or observaciones, motivo=motivo)


def reactivar_placa(placa: str, usuario_id: int, motivo: str = None, origen: str = "Ficha"):
    """Reactiva UNA placa dada de baja (conserva fecha de ingreso). El
    motivo de reactivación es libre y opcional; queda en el historial y en
    Auditoría (REACTIVACION_PLACA)."""
    placa = placa.strip().upper()
    motivo = (motivo or "").strip() or None
    with get_connection() as conn:
        actual = conn.execute("SELECT estado FROM vehiculos WHERE placa = ?", (placa,)).fetchone()
        if not actual:
            raise RegistroNoEncontradoError(f"La placa {placa} no existe")
        if actual["estado"] != "baja":
            raise ValorInvalidoError(f"La placa {placa} no está dada de baja")
        conn.execute(
            f"""UPDATE vehiculos SET estado = 'activo', fecha_baja = NULL, {_LIMPIAR_BAJA},
                actualizado_en = datetime('now', 'localtime') WHERE placa = ?""", (placa,))
        _registrar_historial_estado(conn, placa, "REACTIVACION", motivo, None, usuario_id, origen)
        _registrar_log(conn, usuario_id, "REACTIVACION_PLACA", placa, motivo, motivo=motivo)


_LIMPIAR_BAJA = "baja_motivo = NULL, baja_detalle = NULL, baja_usuario_id = NULL, baja_origen = NULL"


def listar_historial_estado(placa: str) -> list:
    """Cada baja y reactivación de la placa, más reciente primero, con el
    nombre de quién lo hizo."""
    with get_connection() as conn:
        return [dict(f) for f in conn.execute(
            """SELECT h.*, u.nombre AS usuario_nombre FROM historial_estado_placa h
               LEFT JOIN usuarios u ON u.id = h.usuario_id
               WHERE h.placa = ? ORDER BY h.fecha DESC, h.id DESC""", (placa.strip().upper(),))]


# ---------------------------------------------------------------------------
# Prompt 11 punto 4 (Prompt 10 punto 0): Baja masiva y Reactivación masiva.
# Solo cambian el ESTADO de filas que ya existen -- nunca borran una fila
# ni tocan la fecha de ingreso. Trabajan por lotes (el llamador decide el
# tamaño y lleva la barra de avance) y NO dejan un log por placa: quien
# llama deja un único registro de auditoría al final con el resumen.
# ---------------------------------------------------------------------------

OPERACIONES_MASIVAS = {
    # operación -> (estado que debe tener la placa para cambiarla, estado nuevo)
    "baja": ("activo", "baja"),
    "reactivacion": ("baja", "activo"),
}


def clasificar_placas_para_operacion(placas: list, operacion: str) -> dict:
    """Sin escribir nada: de `placas` (ya normalizadas, sin repetir),
    cuáles cambiarían con `operacion` ("aplicables"), cuáles ya están en
    el estado final ("ya_estaban") y cuáles no existen en la base. Sirve
    para la confirmación ("Vas a dar de baja 30 placas")."""
    estado_requerido, _ = OPERACIONES_MASIVAS[operacion]
    estados = {}
    with get_connection() as conn:
        for i in range(0, len(placas), 900):
            lote = placas[i:i + 900]
            marcas = ",".join("?" * len(lote))
            for fila in conn.execute(f"SELECT placa, estado FROM vehiculos WHERE placa IN ({marcas})", lote):
                estados[fila["placa"]] = fila["estado"]
    resultado = {"aplicables": [], "ya_estaban": [], "no_existen": []}
    for placa in placas:
        if placa not in estados:
            resultado["no_existen"].append(placa)
        elif estados[placa] == estado_requerido:
            resultado["aplicables"].append(placa)
        else:
            resultado["ya_estaban"].append(placa)
    return resultado


def aplicar_operacion_masiva(placas: list, operacion: str, usuario_id: int = None, motivo: str = None,
                             detalle: str = None, origen: str = None, por_placa: dict = None) -> dict:
    """Un lote (máximo 900 placas, límite de parámetros de SQLite) en UNA
    transacción. Baja: estado='baja', fecha_baja y actualizado_en = ahora.
    Reactivación: estado='activo', fecha_baja=NULL, actualizado_en = ahora
    (la fecha de ingreso original se conserva). Solo toca las placas que
    estaban en el estado de partida: una baja nunca "re-baja" una placa ya
    dada de baja (no le cambia su fecha_baja) y una reactivación solo toca
    las dadas de baja. Devuelve el mismo dict que
    clasificar_placas_para_operacion, con "aplicables" = las que cambiaron.

    Prompt 21b: motivo/detalle/origen/usuario van a cada placa (baja) y a
    su historial (baja y reactivación). `por_placa` = {placa: {"motivo",
    "detalle", "origen"}} pisa lo del lote para esa placa (motivo deducido
    de un chat de WhatsApp, o el motivo de reactivación de cada una)."""
    if len(placas) > 900:
        raise ValorInvalidoError("Un lote de operación masiva admite máximo 900 placas")
    estado_requerido, estado_nuevo = OPERACIONES_MASIVAS[operacion]
    por_placa = por_placa or {}
    if operacion == "baja":
        motivo = validar_motivo_baja(motivo) if motivo is not None else SIN_MOTIVO_BAJA
        origen = origen or "Baja masiva"
    else:
        origen = origen or "Reactivación masiva"
    with get_connection() as conn:
        marcas = ",".join("?" * len(placas)) if placas else "NULL"
        estados = {f["placa"]: f["estado"] for f in conn.execute(
            f"SELECT placa, estado FROM vehiculos WHERE placa IN ({marcas})", placas)}
        aplicables = [p for p in placas if estados.get(p) == estado_requerido]
        for placa in aplicables:
            propio = por_placa.get(placa) or {}
            m = propio.get("motivo", motivo)
            d = (propio.get("detalle", detalle) or "").strip() or None
            o = propio.get("origen", origen)
            if operacion == "baja":
                conn.execute(
                    """UPDATE vehiculos SET estado = 'baja', fecha_baja = datetime('now', 'localtime'),
                           baja_motivo = ?, baja_detalle = ?, baja_usuario_id = ?, baja_origen = ?,
                           actualizado_en = datetime('now', 'localtime')
                       WHERE estado = 'activo' AND placa = ?""", (m, d, usuario_id, o, placa))
                _registrar_historial_estado(conn, placa, "BAJA", m, d, usuario_id, o)
            else:
                conn.execute(
                    f"""UPDATE vehiculos SET estado = 'activo', fecha_baja = NULL, {_LIMPIAR_BAJA},
                           actualizado_en = datetime('now', 'localtime')
                       WHERE estado = 'baja' AND placa = ?""", (placa,))
                _registrar_historial_estado(conn, placa, "REACTIVACION", (m or "").strip() or None, None,
                                            usuario_id, o)
    return {
        "aplicables": aplicables,
        "ya_estaban": [p for p in placas if estados.get(p) == estado_nuevo],
        "no_existen": [p for p in placas if p not in estados],
    }


# ---------------------------------------------------------------------------
# Prompt 21: carga masiva unificada ("limpieza de placas" como Orion)
# ---------------------------------------------------------------------------

def _fuentes_por_placa(conn, placas: list) -> dict:
    """placa -> {fuente: fecha más reciente} con lo último que se supo de
    cada placa por tipo de fuente: "RGM", "Rama Judicial"
    (snapshots_placa), "NEXCAM" (avistamientos) y "Telegram" (registros
    de Auditoría hechos desde el bot). La propia baja no cuenta: no dice
    dónde estuvo la placa. Solo lectura."""
    fuentes = {}

    def poner(placa, fuente, fecha):
        if not fecha:
            return
        actual = fuentes.setdefault(placa, {})
        if fuente not in actual or str(fecha) > actual[fuente]:
            actual[fuente] = str(fecha)

    for i in range(0, len(placas), 900):
        lote = placas[i:i + 900]
        marcas = ",".join("?" * len(lote))
        for f in conn.execute(
            f"""SELECT placa, fuente, MAX(creado_en) AS fecha FROM snapshots_placa
                WHERE placa IN ({marcas}) GROUP BY placa, fuente""", lote):
            poner(f["placa"], "Rama Judicial" if f["fuente"] == "JUDICIAL" else f["fuente"], f["fecha"])
        try:
            for f in conn.execute(
                f"""SELECT placa, MAX(recibido_en) AS fecha FROM nexcam_avistamientos
                    WHERE placa IN ({marcas}) GROUP BY placa""", lote):
                poner(f["placa"], "NEXCAM", f["fecha"])
        except sqlite3.OperationalError:
            pass  # base sin la tabla de NEXCAM todavía
        for f in conn.execute(
            f"""SELECT placa_afectada AS placa, MAX(fecha_hora) AS fecha FROM logs_auditoria
                WHERE placa_afectada IN ({marcas}) AND accion LIKE '%TELEGRAM%' AND accion NOT LIKE '%BAJA%'
                GROUP BY placa_afectada""", lote):
            poner(f["placa"], "Telegram", f["fecha"])
    return fuentes


def detalle_de_bajas(placas: list) -> dict:
    """placa -> datos para el diálogo "Placa previamente dada de baja"
    (Prompt 21b): fechas, quién, motivo, detalle, origen y fuentes. Solo
    lectura; las fechas salen crudas (la web las pone en formato
    colombiano)."""
    resultado = {}
    with get_connection() as conn:
        for i in range(0, len(placas), 900):
            lote = placas[i:i + 900]
            marcas = ",".join("?" * len(lote))
            for f in conn.execute(
                f"""SELECT v.placa, v.fecha_baja, v.fecha_ingreso, v.baja_motivo, v.baja_detalle, v.baja_origen,
                           u.nombre AS baja_por
                    FROM vehiculos v LEFT JOIN usuarios u ON u.id = v.baja_usuario_id
                    WHERE v.placa IN ({marcas})""", lote):
                resultado[f["placa"]] = dict(f)
        fuentes = _fuentes_por_placa(conn, list(resultado))
    for placa, d in resultado.items():
        d["fuentes"] = fuentes.get(placa, {})
    return resultado


def clasificar_placas_para_carga(placas: list, grado: int, con_detalle: bool = False) -> dict:
    """Sin escribir nada: de `placas` (normalizadas, sin repetir) cuáles
    son nuevas, cuáles ya están activas (y de esas, cuáles tienen otro
    grado efectivo que el que quedaría con `grado`) y cuáles estaban dadas
    de baja. Con `con_detalle`, cada dada de baja trae su fecha de baja,
    su fecha de ingreso y la última fuente conocida (para el diálogo
    "¿Volver a activarla?")."""
    import camara

    filas = {}
    with get_connection() as conn:
        for i in range(0, len(placas), 900):
            lote = placas[i:i + 900]
            marcas = ",".join("?" * len(lote))
            for f in conn.execute(
                f"""SELECT placa, estado, fecha_ingreso, fecha_baja, grado_asignado
                    FROM vehiculos WHERE placa IN ({marcas})""", lote):
                filas[f["placa"]] = dict(f)
        resultado = {"nuevas": [], "ya_activas": [], "con_otro_grado": [], "de_baja": []}
        for placa in placas:
            fila = filas.get(placa)
            if fila is None:
                resultado["nuevas"].append(placa)
            elif fila["estado"] == "activo":
                resultado["ya_activas"].append(placa)
                # Prompt 21c: el grado elegido al cargar queda fijo; "otro
                # grado" = el que tiene hoy (a mano o por tiempo) es distinto.
                actual = camara.grado_efectivo(fila["fecha_ingreso"], fila["grado_asignado"])
                # Prompt 21d: con "Automático" (grado None), "otro grado" =
                # las que tienen un grado puesto a mano.
                if (grado is None and fila["grado_asignado"] in (1, 2, 3)) or (grado is not None and actual != grado):
                    resultado["con_otro_grado"].append({"placa": placa, "grado_actual": actual, "grado_nuevo": grado})
            else:
                resultado["de_baja"].append({
                    "placa": placa,
                    "fecha_baja": (fila["fecha_baja"] or "")[:16],
                    "fecha_ingreso": (fila["fecha_ingreso"] or "")[:16],
                })
    if con_detalle and resultado["de_baja"]:
        detalles = detalle_de_bajas([d["placa"] for d in resultado["de_baja"]])
        for d in resultado["de_baja"]:
            d.update(detalles.get(d["placa"], {}))
    return resultado


def asignar_grado(placas: list, grado) -> int:
    """Pone grado_asignado (Prompt 21c: el grado elegido a mano, 1 a 3,
    queda FIJO; None lo quita y la placa vuelve a ir por tiempo) en un
    lote de hasta 900 placas, con actualizado_en = ahora para que NEXCAM
    lo reciba en la próxima sincronización. Nunca toca fecha_ingreso.
    Devuelve cuántas filas cambiaron."""
    if not placas:
        return 0
    if len(placas) > 900:
        raise ValorInvalidoError("Un lote de asignación de grado admite máximo 900 placas")
    valor = grado if grado in (1, 2, 3) else None
    marcas = ",".join("?" * len(placas))
    with get_connection() as conn:
        return conn.execute(
            f"""UPDATE vehiculos SET grado_asignado = ?, actualizado_en = datetime('now', 'localtime')
                WHERE placa IN ({marcas}) AND grado_asignado IS NOT ?""",
            [valor, *placas, valor],
        ).rowcount


# ---------------------------------------------------------------------------
# CRUD: logs_auditoria
# ---------------------------------------------------------------------------

def _registrar_log(conn, usuario_id: int, accion: str, placa_afectada: str = None, observaciones: str = None,
                   motivo: str = None):
    """Versión interna que reutiliza una conexión/transacción ya abierta."""
    conn.execute(
        """INSERT INTO logs_auditoria (usuario_id, accion, placa_afectada, observaciones, motivo)
           VALUES (?, ?, ?, ?, ?)""",
        (usuario_id, accion, placa_afectada, observaciones, motivo),
    )


def registrar_log(usuario_id: int, accion: str, placa_afectada: str = None, observaciones: str = None,
                  motivo: str = None) -> int:
    """Versión pública: abre su propia conexión/transacción."""
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO logs_auditoria (usuario_id, accion, placa_afectada, observaciones, motivo)
               VALUES (?, ?, ?, ?, ?)""",
            (usuario_id, accion, placa_afectada, observaciones, motivo),
        )
        return cur.lastrowid


def listar_logs(placa: str = None, usuario_id: int = None, limite: int = 100, motivo: str = None):
    """Lista logs de auditoría, opcionalmente filtrados por placa, usuario
    o motivo de baja (Prompt 21b), con el nombre de quién lo hizo."""
    query = ("SELECT l.*, u.nombre AS usuario_nombre FROM logs_auditoria l "
             "LEFT JOIN usuarios u ON u.id = l.usuario_id WHERE 1=1")
    params = []

    if placa:
        query += " AND l.placa_afectada = ?"
        params.append(placa.strip().upper())
    if usuario_id:
        query += " AND l.usuario_id = ?"
        params.append(usuario_id)
    if motivo:
        query += " AND l.motivo = ?"
        params.append(motivo)

    query += " ORDER BY l.fecha_hora DESC, l.id DESC LIMIT ?"
    params.append(limite)

    with get_connection() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


# ---------------------------------------------------------------------------
# NUEVO (Paso 6 - Dashboard Web Admin): funciones añadidas a tu database.py
# original. No modifican nada existente, solo agregan lo que el dashboard
# necesita y que el bot de Telegram no requería.
# ---------------------------------------------------------------------------

# Prompt 11 punto 3: se quitaron listar_todas_las_placas() y
# listar_placas_activas() -- traían TODAS las placas sin LIMIT y ya nadie
# las llamaba. Para listar, usar buscar_vehiculos (paginada).


def obtener_usuario_por_id(usuario_id: int):
    """Busca un usuario por su id interno (no por telegram_id)."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM usuarios WHERE id = ?", (usuario_id,)
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Sesiones de login (Etapa 1 — autenticación real)
# ---------------------------------------------------------------------------
#
# El servidor genera un token aleatorio opaco (no el usuario_id) y lo guarda
# aquí junto con su fecha de expiración. El navegador solo recibe el token
# en una cookie httponly; el usuario_id real nunca viaja en el cliente, así
# que no se puede falsificar escribiendo otro id en un campo o cookie.

def crear_sesion(usuario_id: int) -> str:
    """Crea una sesión nueva para usuario_id y devuelve el token opaco."""
    token = secrets.token_urlsafe(32)
    expira_en = (
        datetime.now() + timedelta(hours=DURACION_SESION_HORAS)
    ).strftime("%Y-%m-%d %H:%M:%S")

    with get_connection() as conn:
        # Aprovecha para limpiar sesiones vencidas de este mismo usuario,
        # así la tabla no crece sin límite con cada login.
        conn.execute(
            "DELETE FROM sesiones WHERE usuario_id = ? AND expira_en <= datetime('now', 'localtime')",
            (usuario_id,),
        )
        conn.execute(
            "INSERT INTO sesiones (token, usuario_id, expira_en) VALUES (?, ?, ?)",
            (token, usuario_id, expira_en),
        )
    return token


def obtener_usuario_por_token(token: str):
    """
    Devuelve el usuario asociado a un token de sesión vigente (no vencido),
    o None si el token no existe, ya expiró, o el usuario fue borrado.
    Se resuelve con un JOIN "en vivo": si el usuario fue desactivado después
    de crear la sesión, su fila seguirá encontrándose (para poder revisar su
    estado), pero requerir_autenticacion() la rechazará por estado inactivo.
    """
    with get_connection() as conn:
        fila = conn.execute(
            """SELECT u.* FROM sesiones s
               JOIN usuarios u ON u.id = s.usuario_id
               WHERE s.token = ? AND s.expira_en > datetime('now', 'localtime')""",
            (token,),
        ).fetchone()
        return dict(fila) if fila else None


def eliminar_sesion(token: str):
    """Invalida un token de sesión (logout). No falla si el token no existe."""
    with get_connection() as conn:
        conn.execute("DELETE FROM sesiones WHERE token = ?", (token,))


def invalidar_sesiones_de_usuario(usuario_id: int):
    """
    Invalida TODAS las sesiones activas de un usuario (Etapa 4.6): usada al
    desactivarlo o al cambiarle la contraseña, para que una sesión web ya
    abierta no seguir funcionando tras cualquiera de esas dos acciones.
    """
    with get_connection() as conn:
        conn.execute("DELETE FROM sesiones WHERE usuario_id = ?", (usuario_id,))


def actualizar_ultimo_acceso(usuario_id: int, momento: str):
    with get_connection() as conn:
        conn.execute("UPDATE usuarios SET ultimo_acceso = ? WHERE id = ?", (momento, usuario_id))


# ---------------------------------------------------------------------------
# Grado Operativo y estado CAMARA (Etapa 4.6)
#
# El Grado Operativo y el estado_camara viven en `usuarios`, NUNCA en
# `vehiculos`: la antigüedad de una placa se calcula al vuelo a partir de
# su fecha_ingreso (que nunca se modifica), no se le asigna un grado
# guardado. Ver camara.py para el cálculo de ambos.
# ---------------------------------------------------------------------------

def establecer_grado_operativo(usuario_id: int, grado: str):
    if grado not in GRADOS_OPERATIVOS:
        raise ValorInvalidoError(f"Grado operativo inválido: {grado}. Usa uno de {GRADOS_OPERATIVOS}")
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE usuarios SET grado_operativo = ? WHERE id = ?", (grado, usuario_id)
        )
        if cur.rowcount == 0:
            raise RegistroNoEncontradoError(f"Usuario id={usuario_id} no existe")


def actualizar_estado_camara(usuario_id: int, nuevo_estado: str):
    if nuevo_estado not in ESTADOS_CAMARA:
        raise ValorInvalidoError(f"Estado CAMARA inválido: {nuevo_estado}")
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE usuarios SET estado_camara = ? WHERE id = ?", (nuevo_estado, usuario_id)
        )
        if cur.rowcount == 0:
            raise RegistroNoEncontradoError(f"Usuario id={usuario_id} no existe")


def registrar_actividad_camara_db(usuario_id: int, momento: str):
    """
    Escritura cruda de una actividad CAMARA real: siempre guarda el
    momento; solo restaura el estado a ACTIVA si NO estaba SUSPENDIDA
    (Etapa 5 §36: la actividad real ya no levanta una suspensión, solo un
    Admin puede hacerlo vía actualizar_estado_camara/reactivar_camara_manual).
    La orquestación (auditoría, eventos de notificación) vive en
    camara.registrar_actividad_camara, que es quien debe llamarse
    normalmente; esta función es el detalle de persistencia.
    """
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT estado_camara FROM usuarios WHERE id = ?", (usuario_id,)
        ).fetchone()
        if fila is None:
            raise RegistroNoEncontradoError(f"Usuario id={usuario_id} no existe")

        if fila["estado_camara"] == "SUSPENDIDA":
            conn.execute(
                "UPDATE usuarios SET ultima_actividad_camara = ? WHERE id = ?",
                (momento, usuario_id),
            )
        else:
            conn.execute(
                "UPDATE usuarios SET ultima_actividad_camara = ?, estado_camara = 'ACTIVA' WHERE id = ?",
                (momento, usuario_id),
            )


# ---------------------------------------------------------------------------
# Cola de eventos de notificación (Etapa 4.6) — preparación para Telegram
# ---------------------------------------------------------------------------

def crear_evento_notificacion(usuario_id: int, tipo_evento: str, datos: str = None) -> int:
    if tipo_evento not in TIPOS_EVENTO_NOTIFICACION:
        raise ValorInvalidoError(f"Tipo de evento inválido: {tipo_evento}")
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO eventos_notificacion (usuario_id, tipo_evento, datos) VALUES (?, ?, ?)",
            (usuario_id, tipo_evento, datos),
        )
        return cur.lastrowid


def listar_eventos_pendientes(limite: int = 100):
    """Eventos aún no entregados. Consumidos por el bot de Telegram
    (nexcam_telegram.py, FASE 3)."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM eventos_notificacion WHERE entregado = 0 ORDER BY creado_en ASC LIMIT ?",
            (limite,),
        ).fetchall()
        return [dict(r) for r in rows]


def marcar_evento_entregado(evento_id: int):
    with get_connection() as conn:
        conn.execute("UPDATE eventos_notificacion SET entregado = 1 WHERE id = ?", (evento_id,))


# ---------------------------------------------------------------------------
# Snapshots de información externa por placa (Etapa 5)
#
# Cada fila es un hecho histórico inmutable: nunca se actualiza una fila
# existente, solo se inserta una nueva (Etapa 5 §30). "El snapshot vigente
# de una placa" es siempre el de creado_en más reciente para esa placa.
# ---------------------------------------------------------------------------

def crear_snapshot(placa: str, fuente: str, datos: str = None) -> int:
    """
    `datos` es un TEXT (JSON serializado por el caller) con lo que se haya
    obtenido: nunca se interpreta ni se convierte aquí, así que campos
    como el número de radicado viajan intactos como texto (Etapa 5 §20).
    """
    placa = placa.strip().upper()
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO snapshots_placa (placa, fuente, datos) VALUES (?, ?, ?)",
            (placa, fuente, datos),
        )
        return cur.lastrowid


def obtener_ultimo_snapshot(placa: str):
    placa = placa.strip().upper()
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM snapshots_placa WHERE placa = ? ORDER BY creado_en DESC, id DESC LIMIT 1",
            (placa,),
        ).fetchone()
        return dict(fila) if fila else None


def obtener_ultimo_snapshot_por_fuente(placa: str, fuente: str):
    """Igual que obtener_ultimo_snapshot pero filtrado por fuente ('RGM' o
    'JUDICIAL'): necesario porque ambas conviven en la misma tabla."""
    placa = placa.strip().upper()
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM snapshots_placa WHERE placa = ? AND fuente = ? ORDER BY creado_en DESC, id DESC LIMIT 1",
            (placa, fuente),
        ).fetchone()
        return dict(fila) if fila else None


# ---------------------------------------------------------------------------
# Cola RGM/Judicial (FASE 6 NEXCAM) — ver rgm_cola.py para la lógica.
# ---------------------------------------------------------------------------

def crear_item_rgm_cola(placa: str, alcance: str, origen: str, solicitado_por: int, avistamiento_id: int = None,
                         nombre_judicial: str = None, encadenar_judicial: bool = False, estudio_id: int = None) -> int:
    """`estudio_id` (o origen "estudio"): ítem de un estudio masivo --
    prioridad PRIORIDAD_ESTUDIO, guardado con origen "camara" (ver
    PRIORIDAD_ESTUDIO)."""
    if alcance not in ALCANCES_CONSULTA_RGM:
        raise ValorInvalidoError(f"Alcance de consulta RGM inválido: {alcance}")
    if origen != "estudio" and origen not in ORIGENES_CONSULTA_RGM:
        raise ValorInvalidoError(f"Origen de consulta RGM inválido: {origen}")
    if origen == "estudio" or estudio_id is not None:
        origen_guardado, prioridad = "camara", PRIORIDAD_ESTUDIO
    else:
        origen_guardado, prioridad = origen, PRIORIDAD_POR_ORIGEN.get(origen, PRIORIDAD_AUTOMATICA)
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO rgm_cola (placa, alcance, origen, avistamiento_id, solicitado_por, nombre_judicial,
                                     encadenar_judicial, prioridad, estudio_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (placa.strip().upper(), alcance, origen_guardado, avistamiento_id, solicitado_por, nombre_judicial,
             int(encadenar_judicial), prioridad, estudio_id),
        )
        return cur.lastrowid


def subir_prioridad_rgm(item_id: int, prioridad: int):
    """Prompt 7 bloque A, punto 2: un pedido de Telegram/panel sobre un
    ítem YA encolado automáticamente (cámara/estudio) sube su prioridad,
    en vez de quedarse esperando detrás en el FIFO -- solo sube, nunca
    baja (si ya tenía mejor prioridad que la pedida, no se toca)."""
    with get_connection() as conn:
        conn.execute("UPDATE rgm_cola SET prioridad = ? WHERE id = ? AND prioridad > ?", (prioridad, item_id, prioridad))


def posicion_en_cola_rgm(item_id: int) -> int:
    """Puesto de `item_id` entre los PENDIENTE (1 = el próximo que se
    reserva). 0 si ya está EN_CURSO o ya no está pendiente."""
    with get_connection() as conn:
        item = conn.execute("SELECT prioridad, id, estado FROM rgm_cola WHERE id = ?", (item_id,)).fetchone()
        if item is None or item["estado"] != "PENDIENTE":
            return 0
        fila = conn.execute(
            """SELECT COUNT(*) AS n FROM rgm_cola
               WHERE estado = 'PENDIENTE' AND (prioridad < ? OR (prioridad = ? AND id <= ?))""",
            (item["prioridad"], item["prioridad"], item["id"]),
        ).fetchone()
        return fila["n"]


def item_rgm_pendiente_o_en_curso(placa: str, alcance: str):
    with get_connection() as conn:
        fila = conn.execute(
            """SELECT * FROM rgm_cola WHERE placa = ? AND alcance = ? AND estado IN ('PENDIENTE', 'EN_CURSO')
               ORDER BY id DESC LIMIT 1""",
            (placa.strip().upper(), alcance),
        ).fetchone()
        return dict(fila) if fila else None


def obtener_item_rgm(item_id: int):
    with get_connection() as conn:
        fila = conn.execute("SELECT * FROM rgm_cola WHERE id = ?", (item_id,)).fetchone()
        return dict(fila) if fila else None


def reservar_siguiente_item_rgm():
    """
    Toma UNA consulta a la vez: la más vieja en PENDIENTE, la marca
    EN_CURSO (con reservado_en) y la devuelve. Usa una sola transacción
    (UPDATE ... WHERE estado = 'PENDIENTE' seguido del SELECT de esa
    misma fila) para que dos llamadas simultáneas nunca reserven la
    misma fila dos veces.

    Un ítem EN_CURSO abandonado (recarga de la página Consulta a mitad de
    una consulta real) se libera solo, sin depender de esta función: ver
    rgm_cola._hilo_vigilante_colgados (Prompt 8d punto 5), que corre
    aparte y no necesita que nadie vuelva a pedir trabajo de la cola.
    """
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT id FROM rgm_cola WHERE estado = 'PENDIENTE' ORDER BY prioridad ASC, id ASC LIMIT 1"
        ).fetchone()
        if fila is None:
            return None
        cur = conn.execute(
            """UPDATE rgm_cola SET estado = 'EN_CURSO', intentos = intentos + 1, reservado_en = datetime('now', 'localtime')
               WHERE id = ? AND estado = 'PENDIENTE'""",
            (fila["id"],),
        )
        if cur.rowcount == 0:
            return None  # otra llamada la reservó primero
        return dict(conn.execute("SELECT * FROM rgm_cola WHERE id = ?", (fila["id"],)).fetchone())


def reservar_siguiente_item_rgm_judicial():
    """
    Prompt 8: Judicial ya NO depende del Connector/la página Consulta --
    lo atiende un hilo propio de NEXORA-CONTROL (judicial_directo.py)
    contra la API real. Misma mecánica que reservar_siguiente_item_rgm
    pero acotada a alcance='JUDICIAL' (nunca toca ni reserva ítems RGM,
    que siguen siendo del Connector). La liberación de ítems EN_CURSO
    abandonados corre aparte (ver reservar_siguiente_item_rgm arriba).
    """
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT id FROM rgm_cola WHERE alcance = 'JUDICIAL' AND estado = 'PENDIENTE' "
            "ORDER BY prioridad ASC, id ASC LIMIT 1"
        ).fetchone()
        if fila is None:
            return None
        cur = conn.execute(
            """UPDATE rgm_cola SET estado = 'EN_CURSO', intentos = intentos + 1, reservado_en = datetime('now', 'localtime')
               WHERE id = ? AND estado = 'PENDIENTE'""",
            (fila["id"],),
        )
        if cur.rowcount == 0:
            return None
        return dict(conn.execute("SELECT * FROM rgm_cola WHERE id = ?", (fila["id"],)).fetchone())


def marcar_item_rgm_completado(item_id: int):
    with get_connection() as conn:
        conn.execute(
            "UPDATE rgm_cola SET estado = 'OK', terminado = datetime('now', 'localtime') WHERE id = ?",
            (item_id,),
        )


def marcar_item_rgm_error(item_id: int, mensaje: str):
    """
    Si ya se intentó MAX_INTENTOS_RGM veces, queda ERROR (final). Si no,
    vuelve a PENDIENTE para que reservar_siguiente_item_rgm la retome.
    """
    with get_connection() as conn:
        fila = conn.execute("SELECT intentos FROM rgm_cola WHERE id = ?", (item_id,)).fetchone()
        if fila is None:
            return
        if fila["intentos"] >= MAX_INTENTOS_RGM:
            conn.execute(
                "UPDATE rgm_cola SET estado = 'ERROR', error = ?, terminado = datetime('now', 'localtime') WHERE id = ?",
                (mensaje, item_id),
            )
        else:
            conn.execute("UPDATE rgm_cola SET estado = 'PENDIENTE', error = ? WHERE id = ?", (mensaje, item_id))


def listar_items_rgm_en_curso_colgados() -> list:
    """Prompt 8d punto 5: ítems EN_CURSO sin resultado ni heartbeat desde
    hace más de MINUTOS_ABANDONO_ITEM_RGM minutos -- solo LEE, no toca
    nada (rgm_cola._hilo_vigilante_colgados decide qué hacer con cada
    uno, reusando marcar_error() para no duplicar la lógica de
    reintentos de marcar_item_rgm_error)."""
    with get_connection() as conn:
        limite = (datetime.now() - timedelta(minutes=MINUTOS_ABANDONO_ITEM_RGM)).strftime("%Y-%m-%d %H:%M:%S")
        filas = conn.execute(
            "SELECT id, placa, alcance FROM rgm_cola WHERE estado = 'EN_CURSO' AND reservado_en < ?", (limite,)
        ).fetchall()
        return [dict(f) for f in filas]


def listar_items_rgm_activos():
    """Pendientes + en curso (para mostrar la cola en vivo en 'Consulta')."""
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT c.*, u.nombre AS solicitado_por_nombre FROM rgm_cola c
               LEFT JOIN usuarios u ON u.id = c.solicitado_por
               WHERE c.estado IN ('PENDIENTE', 'EN_CURSO')
               ORDER BY c.prioridad ASC, c.id ASC"""
        ).fetchall()
        return [dict(f) for f in filas]


# ---------------------------------------------------------------------------
# Avisos RGM (Prompt 7 bloque A): quién pidió cada consulta por Telegram,
# para poder avisarle al terminar aunque NEXORA se reinicie de por medio.
# ---------------------------------------------------------------------------

def crear_aviso_rgm(item_id: int, chat_id: int, usuario_id: int, alerta_chat_id: int = None,
                     alerta_message_id: int = None, mensaje_espera_id: int = None) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO rgm_avisos (item_id, chat_id, usuario_id, alerta_chat_id, alerta_message_id, mensaje_espera_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (item_id, chat_id, usuario_id, alerta_chat_id, alerta_message_id, mensaje_espera_id),
        )
        return cur.lastrowid


def listar_avisos_rgm(item_id: int) -> list:
    with get_connection() as conn:
        return [dict(f) for f in conn.execute("SELECT * FROM rgm_avisos WHERE item_id = ?", (item_id,)).fetchall()]


def copiar_avisos_rgm(item_id_origen: int, item_id_destino: int):
    """"Judicial sola" sin snapshot RGM reciente encadena una RGM primero
    (ver rgm_cola.solicitar_consulta): los avisos de quien pidió el
    Judicial deben seguir hasta que el Judicial encadenado termine, no
    quedarse colgados en el ítem RGM intermedio."""
    with get_connection() as conn:
        for aviso in conn.execute("SELECT * FROM rgm_avisos WHERE item_id = ?", (item_id_origen,)).fetchall():
            conn.execute(
                """INSERT INTO rgm_avisos (item_id, chat_id, usuario_id, alerta_chat_id, alerta_message_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (item_id_destino, aviso["chat_id"], aviso["usuario_id"], aviso["alerta_chat_id"], aviso["alerta_message_id"]),
            )


def avisos_con_espera_vencida(minutos: int = MINUTOS_AVISO_ESPERA_RGM) -> list:
    """Avisos de ítems que SIGUEN pendientes/en curso, pedidos hace más de
    `minutos` y que todavía no recibieron el aviso único de "sigue en
    cola" (Prompt 7 bloque A, punto 5)."""
    limite = (datetime.now() - timedelta(minutes=minutos)).strftime("%Y-%m-%d %H:%M:%S")
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT a.* FROM rgm_avisos a
               JOIN rgm_cola c ON c.id = a.item_id
               WHERE a.avisado_espera = 0 AND a.creado_en < ? AND c.estado IN ('PENDIENTE', 'EN_CURSO')""",
            (limite,),
        ).fetchall()
        return [dict(f) for f in filas]


def marcar_aviso_espera_notificado(aviso_id: int):
    with get_connection() as conn:
        conn.execute("UPDATE rgm_avisos SET avisado_espera = 1 WHERE id = ?", (aviso_id,))


def actualizar_mensaje_espera_rgm(aviso_id: int, mensaje_espera_id: int):
    """El "🔎 Consultando…" se manda DESPUÉS de crear_aviso_rgm (hace
    falta el id del ítem/puesto en la cola para su texto); esto guarda su
    message_id ya mandado, para poder editarlo a los 3 min si hace falta."""
    with get_connection() as conn:
        conn.execute("UPDATE rgm_avisos SET mensaje_espera_id = ? WHERE id = ?", (mensaje_espera_id, aviso_id))


# ---------------------------------------------------------------------------
# Diagnóstico RGM (Prompt 7 bloque A, punto 6): archivo-de-pasos en la
# base (nunca Telegram), para la página "Consulta -> Diagnóstico".
# ---------------------------------------------------------------------------

def registrar_diagnostico_rgm(paso: str, item_id: int = None, placa: str = None, detalle: str = None):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO rgm_diagnostico (item_id, placa, paso, detalle) VALUES (?, ?, ?, ?)",
            (item_id, placa, paso, detalle),
        )


def listar_diagnostico_rgm(limite: int = 50) -> list:
    with get_connection() as conn:
        filas = conn.execute(
            "SELECT * FROM rgm_diagnostico ORDER BY id DESC LIMIT ?", (limite,)
        ).fetchall()
        return [dict(f) for f in filas]


def registrar_pdf_proceso(placa: str, id_proceso, radicado, ruta: str) -> int:
    """Prompt 8d punto 3: deja constancia del PDF generado para que la
    ficha del vehículo pueda mostrar "ya generado" sin regenerarlo."""
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO procesos_pdf (placa, id_proceso, radicado, ruta) VALUES (?, ?, ?, ?)",
            (placa.strip().upper(), id_proceso, radicado, ruta),
        )
        return cur.lastrowid


def obtener_ultimo_pdf_proceso(placa: str, id_proceso):
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM procesos_pdf WHERE placa = ? AND id_proceso = ? ORDER BY id DESC LIMIT 1",
            (placa.strip().upper(), id_proceso),
        ).fetchone()
        return dict(fila) if fila else None


def listar_ultimos_items_rgm(limite: int = 20):
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT c.*, u.nombre AS solicitado_por_nombre FROM rgm_cola c
               LEFT JOIN usuarios u ON u.id = c.solicitado_por
               ORDER BY c.id DESC LIMIT ?""",
            (limite,),
        ).fetchall()
        return [dict(f) for f in filas]


# Prompt 11 punto 3: antes cada consulta hacía vehiculos LEFT JOIN
# snapshots_placa + GROUP BY v.placa -- agrupar las ~106.000 placas del
# período "6 meses+" tardaba ~600 ms por consulta (y la pestaña hace dos).
# Ahora se agrupa solo snapshots_placa (pocas filas, una por placa
# consultada) y se junta por placa: mismo resultado, sin agrupar vehiculos.
_EXPR_ESTADO_INFORMACION = f"""
    CASE
        WHEN sm.ultimo IS NULL THEN 'SIN_DATOS'
        WHEN julianday('now', 'localtime') - julianday(sm.ultimo) <= {VIGENCIA_INFORMACION_DIAS}
            THEN 'ACTUALIZADA'
        ELSE 'PENDIENTE'
    END
"""


def _columna_fecha(con_busqueda: bool) -> str:
    """Con texto de búsqueda, "+v.fecha_ingreso" hace que SQLite lea la
    tabla de corrido (filtrando placa y fecha a la vez) en vez de saltar
    por el índice de fecha a cada una de las ~98.000 placas de un período
    largo (1,3 s -> decenas de ms). Sin búsqueda, el índice es lo mejor."""
    return "+v.fecha_ingreso" if con_busqueda else "v.fecha_ingreso"


def _sql_placas_periodo(mayor_o_igual: bool, columnas: str = "v.*", solo_con_snapshot: bool = False,
                        con_busqueda: bool = False) -> str:
    """SELECT de las placas de un período con su último snapshot y su
    estado de información (columnas ultimo_snapshot, estado_informacion).
    Parámetros, en orden: fecha_referencia, q_norm, like_param.
    `mayor_o_igual` es un booleano interno (nunca texto de usuario).
    `solo_con_snapshot` (filtros ACTUALIZADA/PENDIENTE): JOIN en vez de
    LEFT JOIN, para que SQLite parta de las pocas placas consultadas en
    vez de recorrer todo el período. `con_busqueda`: ver _columna_fecha."""
    operador = ">=" if mayor_o_igual else "<="
    union = "JOIN" if solo_con_snapshot else "LEFT JOIN"
    fecha = _columna_fecha(con_busqueda)
    return f"""
        SELECT {columnas}, sm.ultimo AS ultimo_snapshot,
               {_EXPR_ESTADO_INFORMACION} AS estado_informacion
        FROM vehiculos v
        {union} (SELECT placa, MAX(creado_en) AS ultimo FROM snapshots_placa GROUP BY placa) sm
               ON sm.placa = v.placa
        WHERE {fecha} {operador} ?
          AND (? = '' OR UPPER(v.placa) LIKE ?)
    """


def listar_placas_gestion_masiva(
    fecha_referencia: str,
    mayor_o_igual: bool,
    q: str = "",
    filtro_estado: str = "",
    pagina: int = 1,
    por_pagina: int = 10,
):
    """
    Placas cuya fecha_ingreso cumpla la condición de período ya resuelta
    por gestion_masiva.calcular_condicion_periodo: >= fecha_referencia
    para los períodos "recientes" (último día/semana/15 días) o <=
    fecha_referencia para los períodos "3+/6+ meses" (antigüedad mínima).

    Además aplica búsqueda de placa (parcial, insensible a mayúsculas) y
    filtro por estado de información calculado (ACTUALIZADA/PENDIENTE/
    SIN_DATOS a partir del snapshot más reciente, ver
    VIGENCIA_INFORMACION_DIAS). Paginado en SQL: nunca trae más filas de
    las que la página necesita.

    Devuelve (lista_de_placas, total_sin_paginar).
    """
    if filtro_estado and filtro_estado not in ESTADOS_INFORMACION_PLACA:
        raise ValorInvalidoError(f"Estado de información inválido: {filtro_estado}")

    q_norm = q.strip().upper()
    con_snapshot = filtro_estado in ("ACTUALIZADA", "PENDIENTE")
    base_sql = (f"SELECT * FROM ({_sql_placas_periodo(mayor_o_igual, solo_con_snapshot=con_snapshot, con_busqueda=bool(q_norm))}) "
                "WHERE (? = '' OR estado_informacion = ?)")
    # Con búsqueda o con un filtro de pocas placas: filtrar primero y ordenar
    # después ("+" evita que SQLite recorra el índice de fecha de a una).
    orden = "+fecha_ingreso DESC" if (q_norm or con_snapshot) else "fecha_ingreso DESC"
    params_base = [fecha_referencia, q_norm, f"%{q_norm}%", filtro_estado, filtro_estado]

    metricas = obtener_metricas_gestion_masiva(fecha_referencia, mayor_o_igual, q)
    total = metricas[{"": "total", "ACTUALIZADA": "actualizadas", "PENDIENTE": "pendientes",
                      "SIN_DATOS": "sin_datos"}[filtro_estado]]
    with get_connection() as conn:
        offset = max(pagina - 1, 0) * por_pagina
        filas = conn.execute(
            base_sql + f" ORDER BY {orden} LIMIT ? OFFSET ?",
            params_base + [por_pagina, offset],
        ).fetchall()
        return [dict(f) for f in filas], total


def listar_todas_las_placas_periodo(
    fecha_referencia: str, mayor_o_igual: bool, q: str = "", filtro_estado: str = ""
):
    """
    Como listar_placas_gestion_masiva pero SIN paginar y devolviendo solo
    las placas (no el vehículo completo): usada exclusivamente para armar
    la cola completa de un estudio masivo al iniciarlo (Etapa 5 §25/§26),
    donde sí hace falta el conjunto completo, no una página.
    """
    if filtro_estado and filtro_estado not in ESTADOS_INFORMACION_PLACA:
        raise ValorInvalidoError(f"Estado de información inválido: {filtro_estado}")

    q_norm = q.strip().upper()
    sql = (f"SELECT placa FROM ({_sql_placas_periodo(mayor_o_igual, 'v.placa, v.fecha_ingreso', con_busqueda=bool(q_norm))}) "
           "WHERE (? = '' OR estado_informacion = ?) ORDER BY fecha_ingreso DESC")
    with get_connection() as conn:
        filas = conn.execute(sql, [fecha_referencia, q_norm, f"%{q_norm}%", filtro_estado, filtro_estado]).fetchall()
        return [f["placa"] for f in filas]


def obtener_metricas_gestion_masiva(fecha_referencia: str, mayor_o_igual: bool, q: str = ""):
    """
    Conteos agregados (total/actualizadas/pendientes/sin_datos) para las
    tarjetas de métricas: reflejan el período + búsqueda, pero NO el
    filtro de estado (para poder mostrar el desglose completo sin que se
    colapse al aplicar ese mismo filtro).

    Prompt 11 punto 3: sin recorrer las ~106.000 placas con su snapshot.
    total = COUNT(*) con el índice de fecha; actualizadas/pendientes se
    cuentan partiendo de snapshots_placa (pocas placas consultadas);
    sin_datos = el resto. Mismo resultado que antes.
    """
    operador = ">=" if mayor_o_igual else "<="
    q_norm = q.strip().upper()
    params = [fecha_referencia, q_norm, f"%{q_norm}%"]
    filtro_v = f"{_columna_fecha(bool(q_norm))} {operador} ? AND (? = '' OR UPPER(v.placa) LIKE ?)"
    with get_connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM vehiculos v WHERE {filtro_v}", params).fetchone()[0]
        por_estado = dict(conn.execute(
            f"""SELECT estado_informacion, COUNT(*) FROM (
                    SELECT {_EXPR_ESTADO_INFORMACION} AS estado_informacion
                    FROM (SELECT placa, MAX(creado_en) AS ultimo FROM snapshots_placa GROUP BY placa) sm
                    JOIN vehiculos v ON v.placa = sm.placa
                    WHERE {filtro_v}
                ) GROUP BY estado_informacion""",
            params,
        ).fetchall())
    actualizadas = por_estado.get("ACTUALIZADA", 0)
    pendientes = por_estado.get("PENDIENTE", 0)
    return {"total": total, "actualizadas": actualizadas, "pendientes": pendientes,
            "sin_datos": total - actualizadas - pendientes}


# ---------------------------------------------------------------------------
# Job Manager de estudios masivos (Etapa 5)
#
# NO hay ningún proceso en segundo plano: el progreso avanza por lotes
# acotados vía peticiones HTTP explícitas (gestion_masiva.py), nunca un
# loop gigante dentro de una sola petición (Etapa 5 §25).
# ---------------------------------------------------------------------------

def crear_estudio(admin_id: int, periodo: str, filtro_estado: str, busqueda: str, placas: list) -> int:
    """Crea un estudio y encola las placas dadas en el orden recibido
    (prioridad 0 = normal). Devuelve el id del estudio."""
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO estudios_masivos (admin_id, periodo, filtro_estado, busqueda, total_placas)
               VALUES (?, ?, ?, ?, ?)""",
            (admin_id, periodo, filtro_estado or None, busqueda or None, len(placas)),
        )
        estudio_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO cola_estudio (estudio_id, placa, orden) VALUES (?, ?, ?)",
            [(estudio_id, placa, i) for i, placa in enumerate(placas)],
        )
        return estudio_id


def obtener_estudio(estudio_id: int):
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM estudios_masivos WHERE id = ?", (estudio_id,)
        ).fetchone()
        return dict(fila) if fila else None


def obtener_estudio_mas_reciente():
    """El estudio más reciente del sistema (Gestión Masiva es una
    herramienta administrativa compartida, no hay una cola por Admin)."""
    with get_connection() as conn:
        fila = conn.execute(
            "SELECT * FROM estudios_masivos ORDER BY creado_en DESC, id DESC LIMIT 1"
        ).fetchone()
        return dict(fila) if fila else None


def listar_cola_estudio(estudio_id: int, limite: int = 200):
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT * FROM cola_estudio WHERE estudio_id = ?
               ORDER BY prioridad DESC, orden ASC LIMIT ?""",
            (estudio_id, limite),
        ).fetchall()
        return [dict(f) for f in filas]


def cambiar_estado_estudio(estudio_id: int, nuevo_estado: str):
    if nuevo_estado not in ESTADOS_ESTUDIO:
        raise ValorInvalidoError(f"Estado de estudio inválido: {nuevo_estado}")
    with get_connection() as conn:
        cur = conn.execute(
            """UPDATE estudios_masivos SET estado = ?, actualizado_en = datetime('now', 'localtime')
               WHERE id = ?""",
            (nuevo_estado, estudio_id),
        )
        if cur.rowcount == 0:
            raise RegistroNoEncontradoError(f"Estudio id={estudio_id} no existe")


def priorizar_placa_en_cola(estudio_id: int, placa: str) -> str:
    """
    Da prioridad alta a una placa dentro de la cola de un estudio (Etapa 5
    §24): si ya estaba encolada (en cualquier estado), sube su prioridad;
    si no estaba, la agrega al frente. Nunca modifica otras filas.
    Devuelve 'actualizada' o 'agregada'.
    """
    placa = placa.strip().upper()
    with get_connection() as conn:
        existente = conn.execute(
            "SELECT id FROM cola_estudio WHERE estudio_id = ? AND placa = ? AND estado = 'PENDIENTE'",
            (estudio_id, placa),
        ).fetchone()
        if existente:
            conn.execute(
                "UPDATE cola_estudio SET prioridad = 100 WHERE id = ?", (existente["id"],)
            )
            return "actualizada"

        orden_min = conn.execute(
            "SELECT COALESCE(MIN(orden), 0) AS m FROM cola_estudio WHERE estudio_id = ?",
            (estudio_id,),
        ).fetchone()["m"]
        conn.execute(
            """INSERT INTO cola_estudio (estudio_id, placa, prioridad, orden)
               VALUES (?, ?, 100, ?)""",
            (estudio_id, placa, orden_min - 1),
        )
        conn.execute(
            "UPDATE estudios_masivos SET total_placas = total_placas + 1 WHERE id = ?",
            (estudio_id,),
        )
        return "agregada"


def tomar_siguiente_lote(estudio_id: int, tamano: int):
    """Toma (sin marcar todavía) hasta `tamano` items PENDIENTE de la cola,
    en orden de prioridad y luego de encolado."""
    with get_connection() as conn:
        filas = conn.execute(
            """SELECT * FROM cola_estudio WHERE estudio_id = ? AND estado = 'PENDIENTE'
               ORDER BY prioridad DESC, orden ASC LIMIT ?""",
            (estudio_id, tamano),
        ).fetchall()
        return [dict(f) for f in filas]


def marcar_item_cola(item_id: int, nuevo_estado: str, error_detalle: str = None):
    if nuevo_estado not in ESTADOS_ITEM_COLA:
        raise ValorInvalidoError(f"Estado de item de cola inválido: {nuevo_estado}")
    with get_connection() as conn:
        conn.execute(
            """UPDATE cola_estudio
               SET estado = ?, intentos = intentos + 1,
                   procesado_en = datetime('now', 'localtime'), error_detalle = ?
               WHERE id = ?""",
            (nuevo_estado, error_detalle, item_id),
        )


def incrementar_contadores_estudio(estudio_id: int, procesadas_delta: int = 0, con_error_delta: int = 0):
    with get_connection() as conn:
        conn.execute(
            """UPDATE estudios_masivos
               SET procesadas = procesadas + ?, con_error = con_error + ?,
                   actualizado_en = datetime('now', 'localtime')
               WHERE id = ?""",
            (procesadas_delta, con_error_delta, estudio_id),
        )


# ---------------------------------------------------------------------------
# Punto de entrada manual: inicializa la DB al ejecutar el archivo directamente
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    inicializar_db()
