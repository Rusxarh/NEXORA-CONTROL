"""
tests/test_camara_telefonos_063.py
App NEXCAM 0.6.3: el latido trae además el desglose de ms por cuadro
(conversión, giro/recorte, detector, ML Kit), las lecturas/s medidas y pedidas
en la calibración y la escala de la franja. NEXCAM → Teléfonos los muestra para
comparar teléfonos. Migración aditiva con copia. Datos ficticios, base temporal.
"""

import sqlite3

import database as db
import nexcam_db
from tests.test_camara_telefonos_062 import CAMARA, _admin, _sesion_app

CAMARA_063 = {**CAMARA, "ms_cuadro": 238.6, "ms_conversion": 12.34, "ms_giro": 3.21, "ms_detector": 0,
              "ms_ocr": 180.55, "lecturas_medidas": 4.19, "lecturas_pedidas": 3.6, "escala": 0.75}


def test_latido_063_guarda_desglose_y_medido_pedido(cliente):
    cab = _sesion_app(cliente, _admin("admin.cam063"), uuid="tel-cam-063")
    r = cliente.post("/api/operator/status", json={"pending": 0, "camara": CAMARA_063}, headers=cab)
    assert r.status_code == 200
    d = nexcam_db.obtener_dispositivo("tel-cam-063")
    assert (d["cam_ms_conversion"], d["cam_ms_giro"], d["cam_ms_detector"], d["cam_ms_ocr"]) == (12.3, 3.2, 0.0, 180.6)
    assert (d["cam_lecturas_medidas"], d["cam_lecturas_pedidas"], d["cam_escala"]) == (4.2, 3.6, 0.75)


def test_app_062_sin_desglose_deja_vacias_las_columnas_nuevas(cliente):
    cab = _sesion_app(cliente, _admin("admin.cam063b"), uuid="tel-cam-063")
    cliente.post("/api/operator/status", json={"pending": 0, "camara": CAMARA}, headers=cab)
    d = nexcam_db.obtener_dispositivo("tel-cam-063")
    assert d["cam_perfil"] == "normal" and d["cam_lecturas_s"] == 4.5
    assert d["cam_ms_ocr"] is None and d["cam_lecturas_medidas"] is None and d["cam_escala"] is None


def test_lista_blanca_063_descarta_valores_raros(cliente):
    cab = _sesion_app(cliente, _admin("admin.cam063c"), uuid="tel-cam-063")
    raro = {**CAMARA, "ms_conversion": -5, "ms_giro": "rápido", "ms_ocr": 1e9,
            "lecturas_medidas": 500, "lecturas_pedidas": None, "escala": 3}
    cliente.post("/api/operator/status", json={"pending": 0, "camara": raro}, headers=cab)
    d = nexcam_db.obtener_dispositivo("tel-cam-063")
    assert d["cam_ms_conversion"] is None and d["cam_ms_giro"] is None and d["cam_ms_ocr"] is None
    assert d["cam_lecturas_medidas"] is None and d["cam_lecturas_pedidas"] is None and d["cam_escala"] is None
    # Solo el desglose (sin lo de la 0.6.2) también cuenta como dato válido.
    assert nexcam_db.guardar_datos_camara("tel-cam-063", {"ms_ocr": 90}) is True


def test_panel_telefonos_muestra_desglose_y_medido_pedido(cliente):
    admin = _admin("admin.cam063d")
    cab = _sesion_app(cliente, admin, uuid="tel-cam-063")
    cliente.post("/api/operator/status", json={"pending": 0, "camara": CAMARA_063}, headers=cab)

    r = cliente.post("/login", data={"username": admin["username"], "password": "clave-de-prueba-123"},
                     follow_redirects=False)
    assert r.status_code == 303
    html = cliente.get("/nexcam?tab=telefonos").text
    assert "⭐ Normal · 1280x720 · franja al 75 %" in html
    assert "Calibración: medido 4,2 · pedido 3,6 lecturas/s" in html
    assert "ms: conversión 12,3 · giro 3,2 · detector 0,0 · ML Kit 180,6" in html


def test_migracion_desde_base_062_agrega_solo_lo_nuevo_con_copia(tmp_path, monkeypatch):
    ruta = tmp_path / "base062.db"
    monkeypatch.setattr(db, "DB_PATH", ruta)
    columnas_062 = ", ".join(f"{c} {t}" for c, t in nexcam_db.COLUMNAS_CAMARA.items())
    con = sqlite3.connect(ruta)
    con.execute(f"""CREATE TABLE nexcam_dispositivos (device_uuid TEXT PRIMARY KEY, brand TEXT,
                    authorized INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT, pending INTEGER NOT NULL DEFAULT 0, {columnas_062})""")
    con.execute("INSERT INTO nexcam_dispositivos (device_uuid, brand, cam_perfil) VALUES ('tel-1', 'HONOR', 'detalle')")
    con.commit()
    con.close()

    nexcam_db._migrar_columnas_camara()
    nexcam_db._migrar_columnas_camara()  # idempotente

    con = sqlite3.connect(ruta)
    columnas = {f[1] for f in con.execute("PRAGMA table_info(nexcam_dispositivos)")}
    assert set(nexcam_db.COLUMNAS_CAMARA_063) <= columnas
    assert con.execute("SELECT brand, cam_perfil FROM nexcam_dispositivos").fetchone() == ("HONOR", "detalle")
    con.close()
    assert len(list((tmp_path / "respaldos").glob("base062.antes-camara-telefonos-0.6.3.bak"))) == 1
    assert not list(tmp_path.rglob("*0.6.2.bak"))
