"""
tests/test_correccion_prompt30.py
Prompt 30 (NEXCAM 0.6.5): la votación del teléfono puede CORREGIR una placa que ya
avisó. La app manda la lectura nueva con `reemplaza` (placa vieja) y `reemplazaTs`
(su ts): NEXORA cambia esa fila en vez de sumar otra.

Base temporal (fixture `cliente`), nunca MasterPlacas.db. Ningún aviso real: el
"broadcast" (Telegram/SSE) y la cola RGM se reemplazan por listas.
"""

import sqlite3
from datetime import datetime

import database as db
import nexcam_api
import nexcam_db
import rgm_cola
import usuarios

CLAVE = "clave-de-prueba-123"


def _preparar(cliente, monkeypatch):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin Treinta", "Admin", username="admin.p30",
                           password_hash=usuarios.hash_password(CLAVE))
    cliente.post("/api/device/register", json={"device_uuid": "dev-p30", "brand": "Prueba"})
    nexcam_db.autorizar_dispositivo("dev-p30")
    token = cliente.post("/api/auth/login", json={"username": "admin.p30", "password": CLAVE,
                                                  "device_uuid": "dev-p30"}).json()["token"]
    avisos, rgm = [], []
    monkeypatch.setattr(nexcam_api, "broadcast", lambda ev, p: avisos.append((ev, p["placa"])))
    monkeypatch.setattr(rgm_cola, "solicitar_consulta", lambda placa, *a, **k: rgm.append(placa))
    cab = {"Authorization": f"Bearer {token}", "X-Device-UUID": "dev-p30"}
    return uid, cab, avisos, rgm


def _subir(cliente, cab, placa, ts, **extra):
    r = cliente.post("/api/detections/upload", headers=cab,
                     json={"placa": placa, "leida": placa, "confidence": 0.9, "source": "roi", "ts": ts, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _filas():
    with db.get_connection() as conn:
        return [dict(f) for f in conn.execute(
            "SELECT id, placa, ts, en_lista, corregida_de FROM nexcam_avistamientos ORDER BY id")]


def test_correccion_cambia_la_fila_no_suma_otra(cliente, monkeypatch):
    _, cab, avisos, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    primera = _subir(cliente, cab, "JVY815", ts)
    r = _subir(cliente, cab, "JVV815", ts + 800, reemplaza="JVY815", reemplazaTs=ts)
    assert r["corregida"] is True and r["id"] == primera["id"]
    filas = _filas()
    assert len(filas) == 1
    assert filas[0]["placa"] == "JVV815" and filas[0]["ts"] == ts + 800 and filas[0]["corregida_de"] == "JVY815"
    # Ninguna de las dos estaba en la lista: solo el aviso de la primera (como siempre).
    assert [a[1] for a in avisos] == ["JVY815"]


def test_reenvio_de_la_correccion_no_duplica(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    _subir(cliente, cab, "GCV471", ts)
    _subir(cliente, cab, "GCV474", ts + 500, reemplaza="GCV471", reemplazaTs=ts)
    _subir(cliente, cab, "GCV474", ts + 500, reemplaza="GCV471", reemplazaTs=ts)  # la respuesta se perdió
    assert len(_filas()) == 1
    # Segunda corrección de la misma pista: guarda la PRIMERA lectura en corregida_de.
    _subir(cliente, cab, "GCV477", ts + 900, reemplaza="GCV474", reemplazaTs=ts + 500)
    filas = _filas()
    assert len(filas) == 1 and filas[0]["placa"] == "GCV477" and filas[0]["corregida_de"] == "GCV471"


def test_correccion_que_entra_a_la_lista_avisa_y_pide_rgm(cliente, monkeypatch):
    uid, cab, avisos, rgm = _preparar(cliente, monkeypatch)
    db.insertar_placa("JVV815", "carro", uid, None)
    ts = int(datetime.now().timestamp() * 1000)
    _subir(cliente, cab, "JVY815", ts)
    r = _subir(cliente, cab, "JVV815", ts + 800, reemplaza="JVY815", reemplazaTs=ts, matchType="exacta")
    assert r["enLista"] is True and r["corregida"] is True
    assert [a[1] for a in avisos] == ["JVY815", "JVV815"]
    assert rgm == ["JVV815"]


def test_sin_la_fila_vieja_entra_como_nueva(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    r = _subir(cliente, cab, "KLM123", ts, reemplaza="KLN123", reemplazaTs=ts - 1000)
    assert r["corregida"] is False
    assert [f["placa"] for f in _filas()] == ["KLM123"]


def test_otro_telefono_no_puede_corregir_lo_ajeno(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    _subir(cliente, cab, "ABC123", ts)
    with db.get_connection() as conn:
        conn.execute("UPDATE nexcam_avistamientos SET device_uuid = 'otro-telefono'")
    r = _subir(cliente, cab, "ABC128", ts + 300, reemplaza="ABC123", reemplazaTs=ts)
    assert r["corregida"] is False
    assert sorted(f["placa"] for f in _filas()) == ["ABC123", "ABC128"]


def test_datos_de_correccion_valida():
    assert nexcam_db.datos_de_correccion({"reemplaza": "jvy-815", "reemplazaTs": 1765000000000}) == {
        "placa": "JVY815", "ts": 1765000000000}
    assert nexcam_db.datos_de_correccion({"reemplaza": "JVY815"}) is None           # sin ts
    assert nexcam_db.datos_de_correccion({"reemplaza": "X", "reemplazaTs": 5}) is None  # placa inválida
    assert nexcam_db.datos_de_correccion({"reemplaza": "JVY815", "reemplazaTs": "5"}) is None
    assert nexcam_db.datos_de_correccion({}) is None


def test_migracion_aditiva_con_copia(tmp_path, monkeypatch):
    ruta = tmp_path / "vieja.db"
    monkeypatch.setattr(db, "DB_PATH", ruta)
    db.inicializar_db()
    nexcam_db.inicializar_nexcam_db()
    with db.get_connection() as conn:
        conn.execute("ALTER TABLE nexcam_avistamientos DROP COLUMN corregida_de")
        conn.execute("PRAGMA foreign_keys = OFF")  # fila ficticia sin usuario ni teléfono
        conn.execute("INSERT INTO nexcam_avistamientos (placa, leida, en_lista, ts, device_uuid, usuario_id, operador)"
                     " VALUES ('ABC123', 'ABC123', 0, 1, 'd', 1, 'x')")
    copias = []
    monkeypatch.setattr(db, "respaldar_base", lambda motivo: copias.append(motivo))
    nexcam_db.inicializar_nexcam_db()
    nexcam_db.inicializar_nexcam_db()  # idempotente
    assert copias == ["antes-correccion-placa-prompt30"]
    con = sqlite3.connect(ruta)
    cols = [f[1] for f in con.execute("PRAGMA table_info(nexcam_avistamientos)")]
    assert "corregida_de" in cols
    assert con.execute("SELECT placa FROM nexcam_avistamientos").fetchall() == [("ABC123",)]
    con.close()
