"""
tests/test_nexcam_0631.py
App NEXCAM 0.6.3.1:
- La app dice si una lectura fue ALARMA (placa exacta y confianza ≥ 95 %) o
  POSIBLE COINCIDENCIA (letra confundida o menos de 95 %, sin sonido).
- La posible va al bot de Telegram como mensaje SILENCIOSO (disable_notification)
  y solo a Admin, con las dos placas ("Leí TPO 782 · ¿TPQ 782?"); una vez por
  placa por sesión. La alarma sigue como siempre.
- El latido trae los reinicios del análisis (vigilante) y la temperatura del
  teléfono; migración aditiva con copia; se muestran en NEXCAM → Teléfonos.
Bot SIMULADO (fixture `bot`): nunca se manda nada real a Telegram.
"""

import sqlite3
import time
from datetime import datetime

import database as db
import nexcam_api
import nexcam_db
from tests.test_camara_telefonos_062 import CAMARA, _admin, _sesion_app
from tests.test_nexcam_telegram import _crear_usuario, _deteccion, bot  # noqa: F401  (fixture)


def _mensajes(bot, chat_id=None):
    return [c for m, c in bot.llamadas if m == "sendMessage" and (chat_id is None or c["chat_id"] == chat_id)]


def _admin_y_operador(bot, sufijo):
    _crear_usuario(f"Admin {sufijo}", "Admin", f"admin.{sufijo}", telegram_id=int(f"7{sufijo}1"))
    _crear_usuario(f"Oper {sufijo}", "Operador", f"oper.{sufijo}", telegram_id=int(f"7{sufijo}2"))
    bot._vincular(int(f"7{sufijo}1"), [bot.codigo], f"Admin {sufijo}")
    bot._vincular(int(f"7{sufijo}2"), [bot.codigo], f"Oper {sufijo}")
    bot.llamadas.clear()
    return int(f"7{sufijo}1"), int(f"7{sufijo}2")


# --------------------------------------------------------------------- Telegram

def test_posible_por_letra_va_silenciosa_y_solo_a_admin(bot):
    admin, oper = _admin_y_operador(bot, "101")
    bot._alerta_placa(_deteccion("TPQ782", leida="TPO782", match_type="probable", alerta="posible", porque="letra"))
    a_admin = _mensajes(bot, admin)
    assert len(a_admin) == 1
    assert a_admin[0]["disable_notification"] is True
    assert "Posible coincidencia" in a_admin[0]["text"]
    assert "Leí <b>TPO 782</b> · ¿<b>TPQ 782</b>?" in a_admin[0]["text"]
    assert _mensajes(bot, oper) == []  # el Operador no recibe nada
    assert not any(m == "sendPhoto" for m, _ in bot.llamadas)  # no es la ficha de alerta


def test_posible_por_confianza_muestra_el_porcentaje(bot):
    admin, _ = _admin_y_operador(bot, "102")
    bot._alerta_placa(_deteccion("EFA517", match_type="exacta", alerta="posible", porque="confianza", confidence=0.82))
    texto = _mensajes(bot, admin)[0]["text"]
    assert "<b>EFA 517</b> · confianza 82 %" in texto


def test_posible_no_se_repite_sin_sesion_dentro_de_la_ventana(bot):
    admin, _ = _admin_y_operador(bot, "103")
    p = _deteccion("GSQ944", leida="GSO944", match_type="probable", alerta="posible", porque="letra")
    bot._alerta_placa(p)
    bot._alerta_placa({**p, "ts": p["ts"] + 5000})
    assert len(_mensajes(bot, admin)) == 1
    # otro teléfono sí avisa
    bot._alerta_placa({**p, "device_uuid": "tel-2"})
    assert len(_mensajes(bot, admin)) == 2


def test_posible_una_vez_por_sesion_y_despues_la_alarma_suena_igual(bot):
    admin, oper = _admin_y_operador(bot, "104")
    ahora = int(time.time() * 1000)
    bot._abrir_sesion("tel-1", "HONOR", "Eduardo", ahora - 1000)
    bot.llamadas.clear()
    posible = _deteccion("TPQ782", leida="TPO782", match_type="probable", alerta="posible", porque="letra", ts=ahora)
    bot._alerta_placa(posible)
    bot._alerta_placa({**posible, "ts": ahora + 1000})
    silenciosos = [c for c in _mensajes(bot) if c.get("disable_notification")]
    assert len(silenciosos) == 1
    bot.llamadas.clear()
    # la cámara la siguió viendo y llegó a 95 %: alarma normal, a todos
    bot._alerta_placa(_deteccion("TPQ782", match_type="exacta", alerta="alarma", confidence=0.97, ts=ahora + 2000, id=2))
    destinatarios = {c["chat_id"] for c in _mensajes(bot)}
    assert {admin, oper} <= destinatarios
    assert not any(c.get("disable_notification") for c in _mensajes(bot))
    # y una posible tardía de la misma placa ya no manda nada
    bot.llamadas.clear()
    bot._alerta_placa({**posible, "ts": ahora + 3000})
    assert not any(c.get("disable_notification") for c in _mensajes(bot))


def test_app_vieja_sin_alerta_sigue_como_antes(bot):
    admin, oper = _admin_y_operador(bot, "105")
    bot._alerta_placa(_deteccion("PQR111", match_type="exacta"))
    destinatarios = {c["chat_id"] for c in _mensajes(bot)}
    assert {admin, oper} <= destinatarios
    assert not any(c.get("disable_notification") for c in _mensajes(bot))


# --------------------------------------------------------------------- subida

def test_subida_pasa_alerta_al_evento_y_valida_el_valor(cliente):
    admin = _admin("admin.cam0631")
    cab = _sesion_app(cliente, admin, uuid="tel-0631")
    db.insertar_placa("TPQ782", "carro", admin["id"], None)
    recibidos = []

    def oyente(evento, payload):
        if evento == "detection.hit":
            recibidos.append(payload)

    nexcam_api.suscribir(oyente)
    try:
        base = int(datetime.now().timestamp() * 1000)
        for i, alerta in enumerate(("posible", "alarma", "cualquiera")):
            r = cliente.post("/api/detections/upload", headers=cab, json={
                "placa": "TPQ782", "leida": "TPO782", "matchType": "probable", "alerta": alerta,
                "porque": "letra", "confidence": 0.8, "ts": base + i,
            })
            assert r.status_code == 200
        limite = time.monotonic() + 5
        while len(recibidos) < 3 and time.monotonic() < limite:
            time.sleep(0.05)
    finally:
        nexcam_api._oyentes.remove(oyente)
    assert [p["alerta"] for p in recibidos] == ["posible", "alarma", None]
    assert recibidos[0]["porque"] == "letra" and recibidos[1]["porque"] is None


def test_subida_repetida_no_duplica_ni_vuelve_a_avisar(cliente):
    admin = _admin("admin.cam0631b")
    cab = _sesion_app(cliente, admin, uuid="tel-0631b")
    recibidos = []
    nexcam_api.suscribir(lambda e, p: recibidos.append(p) if e == "detection.hit" else None)
    cuerpo = {"placa": "ABC123", "alerta": None, "ts": int(datetime.now().timestamp() * 1000)}
    r1 = cliente.post("/api/detections/upload", headers=cab, json=cuerpo)
    r2 = cliente.post("/api/detections/upload", headers=cab, json=cuerpo)  # la respuesta se perdió y reenvió
    assert r1.json()["id"] == r2.json()["id"]
    time.sleep(0.5)
    assert len([p for p in recibidos if p["placa"] == "ABC123"]) == 1
    nexcam_api._oyentes.pop()


# --------------------------------------------------------------------- latido

def test_latido_0631_guarda_reinicios_y_temperatura(cliente):
    cab = _sesion_app(cliente, _admin("admin.cam0631c"), uuid="tel-0631c")
    r = cliente.post("/api/operator/status", headers=cab,
                     json={"pending": 0, "camara": {**CAMARA, "reinicios_analisis": 3, "termico": 2}})
    assert r.status_code == 200
    d = nexcam_db.obtener_dispositivo("tel-0631c")
    assert (d["cam_reinicios_analisis"], d["cam_termico"]) == (3, 2)


def test_latido_0631_lista_blanca(cliente):
    cab = _sesion_app(cliente, _admin("admin.cam0631d"), uuid="tel-0631d")
    for raro in ({"reinicios_analisis": -1, "termico": 9}, {"reinicios_analisis": "3", "termico": 1.5},
                 {"reinicios_analisis": True, "termico": None}):
        cliente.post("/api/operator/status", headers=cab, json={"pending": 0, "camara": {**CAMARA, **raro}})
        d = nexcam_db.obtener_dispositivo("tel-0631d")
        assert d["cam_reinicios_analisis"] is None and d["cam_termico"] is None
    # −1 = el teléfono no informa la temperatura (Android < 10): es válido
    cliente.post("/api/operator/status", headers=cab, json={"pending": 0, "camara": {**CAMARA, "termico": -1, "reinicios_analisis": 0}})
    d = nexcam_db.obtener_dispositivo("tel-0631d")
    assert (d["cam_reinicios_analisis"], d["cam_termico"]) == (0, -1)


def test_panel_telefonos_muestra_temperatura_y_reinicios(cliente):
    admin = _admin("admin.cam0631e")
    cab = _sesion_app(cliente, admin, uuid="tel-0631e")
    cliente.post("/api/operator/status", headers=cab,
                 json={"pending": 0, "camara": {**CAMARA, "reinicios_analisis": 2, "termico": 3}})
    r = cliente.post("/login", data={"username": admin["username"], "password": "clave-de-prueba-123"},
                     follow_redirects=False)
    assert r.status_code == 303
    html = cliente.get("/nexcam?tab=telefonos").text
    assert "Temperatura: muy caliente · reinicios del análisis: 2" in html


def test_migracion_0631_aditiva_con_copia(tmp_path, monkeypatch):
    ruta = tmp_path / "base063.db"
    monkeypatch.setattr(db, "DB_PATH", ruta)
    columnas = {**nexcam_db.COLUMNAS_CAMARA, **nexcam_db.COLUMNAS_CAMARA_063}
    con = sqlite3.connect(ruta)
    con.execute(f"""CREATE TABLE nexcam_dispositivos (device_uuid TEXT PRIMARY KEY, brand TEXT,
                    authorized INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT, pending INTEGER NOT NULL DEFAULT 0,
                    {", ".join(f"{c} {t}" for c, t in columnas.items())})""")
    con.execute("INSERT INTO nexcam_dispositivos (device_uuid, brand, cam_escala) VALUES ('tel-1', 'HONOR', 0.75)")
    con.commit()
    con.close()

    nexcam_db._migrar_columnas_camara()
    nexcam_db._migrar_columnas_camara()  # idempotente

    con = sqlite3.connect(ruta)
    existentes = {f[1] for f in con.execute("PRAGMA table_info(nexcam_dispositivos)")}
    assert set(nexcam_db.COLUMNAS_CAMARA_0631) <= existentes
    assert con.execute("SELECT brand, cam_escala FROM nexcam_dispositivos").fetchone() == ("HONOR", 0.75)
    con.close()
    assert len(list((tmp_path / "respaldos").glob("base063.antes-camara-telefonos-0.6.3.1.bak"))) == 1
