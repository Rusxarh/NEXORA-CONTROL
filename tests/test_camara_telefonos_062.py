"""
tests/test_camara_telefonos_062.py
App NEXCAM 0.6.2: el latido (/api/operator/status) trae datos TÉCNICOS de la
cámara (modelo, perfil, resolución, lecturas/s, ms por cuadro) y NEXCAM →
Teléfonos los muestra. Lista blanca: nada más se guarda. Migración aditiva
con copia de la base. Todo con datos ficticios en una base temporal.
"""

import sqlite3

import database as db
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"
CAMARA = {"modelo": "Xiaomi Redmi Note 12", "perfil": "normal", "resolucion": "1280x720",
          "lecturas_s": 4.53, "ms_cuadro": 182.4}


def _admin(username="admin.cam062"):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin Cámara", "Admin",
                            username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _sesion_app(cliente, usuario, uuid="tel-cam-062"):
    cliente.post("/api/device/register", json={"device_uuid": uuid, "brand": "Xiaomi", "model": "Redmi"})
    nexcam_db.autorizar_dispositivo(uuid)
    r = cliente.post("/api/auth/login", json={"username": usuario["username"], "password": CLAVE, "device_uuid": uuid})
    return {"Authorization": f"Bearer {r.json()['token']}", "X-Device-UUID": uuid}


def test_latido_guarda_los_datos_tecnicos_de_la_camara(cliente):
    cab = _sesion_app(cliente, _admin())
    r = cliente.post("/api/operator/status", json={"pending": 2, "camara": CAMARA}, headers=cab)
    assert r.status_code == 200

    d = nexcam_db.obtener_dispositivo("tel-cam-062")
    assert d["pending"] == 2
    assert (d["cam_modelo"], d["cam_perfil"], d["cam_resolucion"]) == ("Xiaomi Redmi Note 12", "normal", "1280x720")
    assert d["cam_lecturas_s"] == 4.5 and d["cam_ms_cuadro"] == 182.4
    assert d["cam_actualizado"]


def test_latido_sin_camara_app_vieja_no_toca_nada(cliente):
    cab = _sesion_app(cliente, _admin())
    cliente.post("/api/operator/status", json={"pending": 0, "camara": CAMARA}, headers=cab)
    # La 0.6.1 manda solo {pending}: lo de la cámara se conserva.
    r = cliente.post("/api/operator/status", json={"pending": 1}, headers=cab)
    assert r.status_code == 200
    d = nexcam_db.obtener_dispositivo("tel-cam-062")
    assert d["pending"] == 1 and d["cam_perfil"] == "normal"


def test_lista_blanca_descarta_valores_raros_y_campos_extra(cliente):
    cab = _sesion_app(cliente, _admin())
    raro = {"modelo": "X" * 500, "perfil": "DROP TABLE", "resolucion": "1280x720; borrar",
            "lecturas_s": 99999, "ms_cuadro": "lento", "ubicacion": "4.6,-74.1", "usuario": "Gabriel"}
    cliente.post("/api/operator/status", json={"pending": 0, "camara": raro}, headers=cab)
    d = nexcam_db.obtener_dispositivo("tel-cam-062")
    assert len(d["cam_modelo"]) == 80
    assert d["cam_perfil"] is None and d["cam_resolucion"] is None
    assert d["cam_lecturas_s"] is None and d["cam_ms_cuadro"] is None
    assert "ubicacion" not in d and "usuario" not in d  # nada personal, ni siquiera una columna

    # Nada válido y no es un dict: no se guarda nada ni revienta.
    assert nexcam_db.guardar_datos_camara("tel-cam-062", "texto") is False
    assert nexcam_db.guardar_datos_camara("tel-cam-062", {"perfil": "otro"}) is False


def test_panel_telefonos_muestra_las_columnas_de_camara(cliente):
    admin = _admin()
    cab = _sesion_app(cliente, admin)
    cliente.post("/api/device/register", json={"device_uuid": "tel-viejo", "brand": "Motorola"})
    cliente.post("/api/operator/status", json={"pending": 0, "camara": {**CAMARA, "perfil": "detalle", "resolucion": "1920x1080"}}, headers=cab)

    r = cliente.post("/login", data={"username": admin["username"], "password": CLAVE}, follow_redirects=False)
    assert r.status_code == 303
    html = cliente.get("/nexcam?tab=telefonos").text
    assert "Cámara" in html
    assert "Xiaomi Redmi Note 12" in html
    assert "🔍 Más detalle · 1920x1080" in html
    assert "4,5 lecturas/s" in html and "182 ms por cuadro" in html
    assert "Sin datos (app anterior a 0.6.2)" in html  # el teléfono que no manda datos


def test_migracion_agrega_columnas_a_una_base_vieja_con_copia(tmp_path, monkeypatch):
    ruta = tmp_path / "vieja.db"
    monkeypatch.setattr(db, "DB_PATH", ruta)
    con = sqlite3.connect(ruta)
    con.execute("""CREATE TABLE nexcam_dispositivos (device_uuid TEXT PRIMARY KEY, android_id TEXT, brand TEXT,
                   model TEXT, os_version TEXT, app_version TEXT, authorized INTEGER NOT NULL DEFAULT 0,
                   revoked INTEGER NOT NULL DEFAULT 0, last_seen TEXT, pending INTEGER NOT NULL DEFAULT 0,
                   user_name TEXT, created_at TEXT)""")
    con.execute("INSERT INTO nexcam_dispositivos (device_uuid, brand) VALUES ('tel-viejo', 'Motorola')")
    con.commit()
    con.close()

    nexcam_db._migrar_columnas_camara()
    nexcam_db._migrar_columnas_camara()  # idempotente

    con = sqlite3.connect(ruta)
    columnas = {f[1] for f in con.execute("PRAGMA table_info(nexcam_dispositivos)")}
    assert set(nexcam_db.COLUMNAS_CAMARA) <= columnas
    assert con.execute("SELECT brand FROM nexcam_dispositivos WHERE device_uuid='tel-viejo'").fetchone()[0] == "Motorola"
    con.close()
    copias = list((tmp_path / "respaldos").glob("vieja.antes-camara-telefonos-0.6.2.bak"))
    assert len(copias) == 1
