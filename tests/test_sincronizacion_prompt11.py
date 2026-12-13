"""
tests/test_sincronizacion_prompt11.py
Prompt 11 punto 1: vehiculos.actualizado_en y la sincronización de la app.
Reproduce el bug del 24/11/2026 (carga por archivo con fechas históricas
que la sincronización incremental nunca mandaba) y cubre la migración,
los triggers, el filtro de Grado Operativo en SQL, gzip y las páginas
opcionales de /api/plates. Base temporal (conftest), nunca la real.
"""

import gzip
import sqlite3
from datetime import datetime, timedelta

import camara
import database as db
import nexcam_db
import usuarios

CLAVE = "clave-prueba-123"
VIEJO = "2026-01-01 00:00:00"


def _admin(username="admin.sync"):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin Sync", "Admin",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _operador(grado, username="oper.sync"):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Oper Sync", "Operador",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    if grado:
        db.establecer_grado_operativo(uid, grado)
    return db.obtener_usuario_por_id(uid)


def _envejecer_todo():
    """Deja todas las filas como 'sin cambios recientes' (lo pone
    explícito, así que el trigger no lo pisa)."""
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET actualizado_en = ?", (VIEJO,))


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _placas(lista):
    return {p["placa"] for p in lista}


# --------------------------------------------------------------------- el bug real

def test_carga_por_archivo_con_fecha_historica_entra_en_la_sincronizacion(cliente):
    admin = _admin()
    desde = _ms(datetime.now() - timedelta(seconds=1))
    # Igual que carga_archivos.py con CARGAR_base_consolidada.csv: fecha de
    # ingreso ORIGINAL (años atrás) y sin log individual por placa.
    db.aplicar_carga_masiva(
        [{"placa": "HIS001", "fecha_ingreso_original": "2021-04-01 00:00:00"},
         {"placa": "HIS002", "fecha_ingreso_original": "2023-07-15 00:00:00"}],
        admin["id"], registrar_auditoria_individual=False,
    )
    assert {"HIS001", "HIS002"} <= _placas(nexcam_db.placas_cambiadas_desde(desde, admin))


def test_actualizacion_por_carga_masiva_de_placa_activa_entra(cliente):
    admin = _admin()
    db.insertar_placa("ACT001", "carro", admin["id"])
    _envejecer_todo()
    desde = _ms(datetime.now() - timedelta(seconds=1))
    assert "ACT001" not in _placas(nexcam_db.placas_cambiadas_desde(desde, admin))

    db.aplicar_carga_masiva([{"placa": "ACT001", "marca": "MAZDA"}], admin["id"],
                            registrar_auditoria_individual=False)
    cambiadas = {p["placa"]: p for p in nexcam_db.placas_cambiadas_desde(desde, admin)}
    assert cambiadas["ACT001"]["marca"] == "MAZDA"


def test_baja_sale_como_inactiva(cliente):
    admin = _admin()
    db.insertar_placa("BAJ001", "carro", admin["id"])
    _envejecer_todo()
    desde = _ms(datetime.now() - timedelta(seconds=1))
    db.cambiar_estado_a_baja("BAJ001", admin["id"], "cancelada")
    cambiadas = {p["placa"]: p for p in nexcam_db.placas_cambiadas_desde(desde, admin)}
    assert cambiadas["BAJ001"]["activo"] is False


def test_sin_cambios_no_manda_nada(cliente):
    admin = _admin()
    for placa in ("NAD001", "NAD002"):
        db.insertar_placa(placa, "carro", admin["id"])
    _envejecer_todo()
    assert nexcam_db.placas_cambiadas_desde(_ms(datetime.now() - timedelta(seconds=1)), admin) == []


def test_trigger_marca_cualquier_escritura_aunque_no_ponga_actualizado_en(cliente):
    admin = _admin()
    db.insertar_placa("TRG001", "carro", admin["id"])
    _envejecer_todo()
    with db.get_connection() as conn:  # un UPDATE "a mano" que olvida actualizado_en
        conn.execute("UPDATE vehiculos SET color = 'ROJO' WHERE placa = 'TRG001'")
        fila = conn.execute("SELECT actualizado_en FROM vehiculos WHERE placa = 'TRG001'").fetchone()
    assert fila["actualizado_en"] > VIEJO


def test_updated_at_es_actualizado_en_en_ms(cliente):
    admin = _admin()
    db.insertar_placa("UPD001", "carro", admin["id"])
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET actualizado_en = '2026-11-30 10:20:30' WHERE placa = 'UPD001'")
    placa = [p for p in nexcam_db.placas_activas_para_app(admin) if p["placa"] == "UPD001"][0]
    assert placa["updated_at"] == _ms(datetime(2026, 11, 30, 10, 20, 30))


# --------------------------------------------------------------------- migración

def _base_vieja(ruta):
    """vehiculos tal como estaba antes del Prompt 11 (sin actualizado_en)."""
    conn = sqlite3.connect(ruta)
    conn.executescript(
        """
        CREATE TABLE vehiculos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            placa TEXT NOT NULL UNIQUE,
            tipo_vehiculo TEXT NOT NULL DEFAULT 'carro',
            estado TEXT NOT NULL DEFAULT 'activo',
            fecha_ingreso TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            fecha_baja TEXT,
            observaciones TEXT
        );
        INSERT INTO vehiculos (placa, fecha_ingreso) VALUES ('VIE001', '2021-04-01 00:00:00');
        INSERT INTO vehiculos (placa, fecha_ingreso) VALUES ('VIE002', '2022-04-01 00:00:00');
        """
    )
    conn.commit()
    conn.close()


def test_migracion_pone_ahora_en_todas_copia_antes_y_es_idempotente(tmp_path, monkeypatch):
    ruta = tmp_path / "vieja.db"
    _base_vieja(ruta)
    monkeypatch.setattr(db, "DB_PATH", ruta)
    antes = datetime.now().replace(microsecond=0) - timedelta(seconds=1)

    db._migrar_actualizado_en_vehiculos()

    respaldo = tmp_path / "respaldos" / "vieja.antes-actualizado-en-prompt11.bak"
    assert respaldo.exists()
    conn = sqlite3.connect(respaldo)
    columnas_respaldo = {f[1] for f in conn.execute("PRAGMA table_info(vehiculos)")}
    conn.close()
    assert "actualizado_en" not in columnas_respaldo  # la copia es la de ANTES

    conn = sqlite3.connect(ruta)
    valores = [f[0] for f in conn.execute("SELECT actualizado_en FROM vehiculos")]
    indices = {f[1] for f in conn.execute("PRAGMA index_list(vehiculos)")}
    triggers = {f[0] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    conn.close()
    assert len(valores) == 2
    assert all(v >= antes.strftime("%Y-%m-%d %H:%M:%S") for v in valores)
    assert "idx_vehiculos_actualizado" in indices
    assert {"trg_vehiculos_actualizado_alta", "trg_vehiculos_actualizado_cambio"} <= triggers

    respaldo.unlink()
    db._migrar_actualizado_en_vehiculos()  # segunda vez: no hace nada, no copia
    assert not respaldo.exists()


# --------------------------------------------------------------------- grado operativo

def test_filtro_grado_en_sql_coincide_con_camara(cliente):
    admin = _admin()
    edades = (0, 1, 13, 14, 15, 16, 29, 30, 31, 400)
    for dias in edades:
        placa = f"GRA{dias:03d}"
        db.insertar_placa(placa, "carro", admin["id"])
        fecha = (datetime.now() - timedelta(days=dias)).replace(hour=23, minute=59, second=0)
        with db.get_connection() as conn:
            conn.execute("UPDATE vehiculos SET fecha_ingreso = ? WHERE placa = ?",
                         (fecha.strftime("%Y-%m-%d %H:%M:%S"), placa))
    for i, grado in enumerate(("Grado 1", "Grado 2", "Grado 3", None)):
        oper = _operador(grado, username=f"oper.{i}")
        esperado = {
            f"GRA{d:03d}" for d in edades
            if grado and camara.operador_puede_trabajar_placa(
                grado, (datetime.now() - timedelta(days=d)).replace(hour=23, minute=59, second=0))
        }
        assert _placas(nexcam_db.placas_activas_para_app(oper)) == esperado, grado


def test_cruce_de_umbral_a_medianoche_llega_al_operador(cliente, monkeypatch):
    admin = _admin()
    oper = _operador("Grado 2")
    db.insertar_placa("CRU001", "carro", admin["id"])
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET fecha_ingreso = '2026-08-17 15:00:00' WHERE placa = 'CRU001'")
    _envejecer_todo()

    class Reloj(datetime):
        actual = datetime(2026, 11, 16, 0, 1, 0)

        @classmethod
        def now(cls, tz=None):
            return cls.actual

    monkeypatch.setattr(nexcam_db, "datetime", Reloj)
    # 15/11 23:59 -> 16/11 00:01: a medianoche cumplió 91 días de calendario (Prompt 21c).
    assert "CRU001" in _placas(nexcam_db.placas_cambiadas_desde(_ms(datetime(2026, 11, 15, 23, 59)), oper))
    # 16/11 00:00:30 -> 00:01: el cruce ya pasó, no se repite.
    assert "CRU001" not in _placas(nexcam_db.placas_cambiadas_desde(_ms(datetime(2026, 11, 16, 0, 0, 30)), oper))


# --------------------------------------------------------------------- /api/plates por HTTP

def _sesion_app(cliente, usuario):
    cliente.post("/api/device/register", json={"device_uuid": "tel-sync"})
    nexcam_db.autorizar_dispositivo("tel-sync")
    r = cliente.post("/api/auth/login", json={"username": usuario["username"], "password": CLAVE,
                                              "device_uuid": "tel-sync"})
    return {"Authorization": f"Bearer {r.json()['token']}", "X-Device-UUID": "tel-sync"}


def test_api_plates_va_comprimida_si_el_telefono_acepta_gzip(cliente):
    admin = _admin()
    for i in range(60):
        db.insertar_placa(f"GZP{i:03d}", "carro", admin["id"])
    cabeceras = _sesion_app(cliente, admin)

    r = cliente.get("/api/plates", headers={**cabeceras, "Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"
    assert len(r.json()["plates"]) == 60 and r.json()["full"] is True

    crudo = cliente.get("/api/plates", headers={**cabeceras, "Accept-Encoding": "identity"})
    assert "content-encoding" not in crudo.headers
    assert crudo.json()["plates"] == r.json()["plates"]
    assert len(gzip.compress(crudo.content)) < len(crudo.content)


def test_api_plates_por_paginas_opcionales(cliente):
    admin = _admin()
    for placa in ("PAG001", "PAG002", "PAG003", "PAG004", "PAG005"):
        db.insertar_placa(placa, "carro", admin["id"])
    cabeceras = _sesion_app(cliente, admin)

    vistas, after, server_times = [], "", []
    for _ in range(5):
        r = cliente.get("/api/plates", params={"limit": 2, "after": after}, headers=cabeceras).json()
        vistas += [p["placa"] for p in r["plates"]]
        server_times.append(r["serverTime"])
        if not r["next"]:
            break
        after = r["next"]
    assert vistas == ["PAG001", "PAG002", "PAG003", "PAG004", "PAG005"]

    sin_paginas = cliente.get("/api/plates", headers=cabeceras).json()
    assert "next" not in sin_paginas and len(sin_paginas["plates"]) == 5 and "total" not in sin_paginas


def test_api_plates_primera_pagina_trae_el_total_para_n_de_m(cliente):
    admin = _admin()
    for placa in ("TOT001", "TOT002", "TOT003", "TOT004", "TOT005"):
        db.insertar_placa(placa, "carro", admin["id"])
    _envejecer_todo()  # si no, las del mismo segundo que serverTime se repiten (>= a propósito)
    cabeceras = _sesion_app(cliente, admin)

    primera = cliente.get("/api/plates", params={"limit": 2}, headers=cabeceras).json()
    assert primera["total"] == 5
    segunda = cliente.get("/api/plates", params={"limit": 2, "after": primera["next"]}, headers=cabeceras).json()
    assert "total" not in segunda

    db.cambiar_estado_a_baja("TOT003", admin["id"])
    r = cliente.get("/api/plates", params={"limit": 2, "since": primera["serverTime"]}, headers=cabeceras).json()
    assert r["full"] is False and r["total"] == 1 and _placas(r["plates"]) == {"TOT003"}


def test_api_plates_incremental_por_http_trae_la_carga_historica(cliente):
    admin = _admin()
    cabeceras = _sesion_app(cliente, admin)
    primera = cliente.get("/api/plates", headers=cabeceras).json()
    db.aplicar_carga_masiva([{"placa": "HTP001", "fecha_ingreso_original": "2021-04-01 00:00:00"}],
                            admin["id"], registrar_auditoria_individual=False)
    r = cliente.get("/api/plates", params={"since": primera["serverTime"]}, headers=cabeceras).json()
    assert r["full"] is False
    assert "HTP001" in _placas(r["plates"])
