"""
tests/test_reparar_prompt32.py
Prompt 32 (NEXCAM 0.6.7): arreglos según la primera caja negra.
- Al corregir una placa NO se guarda otra copia de la foto con el nombre nuevo.
- La misma corrección de OCR que llega repetida cuenta una sola vez.
- nexcam_reparar devuelve a la original las correcciones sin lecturas propias (solo actualiza).
Base temporal (fixture `cliente`), nunca MasterPlacas.db; sin Telegram ni RGM reales.
"""

import base64
from datetime import datetime

import database as db
import nexcam_api
import nexcam_db
import nexcam_reparar
from tests.test_correccion_prompt30 import _preparar, _subir

FOTO = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 200).decode()


def test_correccion_no_duplica_la_foto(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    primera = _subir(cliente, cab, "MYL071", ts, snapshot_b64=FOTO, vehicle_b64=FOTO)
    _subir(cliente, cab, "WYL071", ts + 800, reemplaza="MYL071", reemplazaTs=ts, snapshot_b64=FOTO, vehicle_b64=FOTO)
    archivos = sorted(p.name for p in nexcam_db.NEXCAM_FOTOS_DIR.rglob("*.jpg"))
    assert archivos == [f"{primera['id']}_MYL071_placa.jpg", f"{primera['id']}_MYL071_vehiculo.jpg"]
    fila = nexcam_db.obtener_avistamiento(primera["id"])
    assert fila["placa"] == "WYL071" and fila["foto_placa"].endswith("_MYL071_placa.jpg")


def test_correccion_sin_foto_previa_si_guarda_la_nueva(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    ts = int(datetime.now().timestamp() * 1000)
    primera = _subir(cliente, cab, "INP955", ts)
    _subir(cliente, cab, "INP958", ts + 800, reemplaza="INP955", reemplazaTs=ts, snapshot_b64=FOTO)
    fila = nexcam_db.obtener_avistamiento(primera["id"])
    assert fila["foto_placa"].endswith(f"{primera['id']}_INP958_placa.jpg")


def test_feedback_repetido_cuenta_una_vez(cliente, monkeypatch):
    _, cab, _, _ = _preparar(cliente, monkeypatch)
    monkeypatch.setattr(nexcam_api, "broadcast", lambda ev, p: None)
    items = [{"leida": "WFZ944", "real": "MFZ944", "signo": 1, "ts": 1797286752029}]
    for _ in range(3):  # la app 0.6.6 mandaba la misma cola varias veces
        r = cliente.post("/api/ocr/feedback", headers=cab, json={"items": items})
        assert r.status_code == 200
    conf = {(c["leido"], c["real"]): c["n"] for c in nexcam_db.listar_confusiones()}
    assert conf[("W", "M")] == 1
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM nexcam_feedback").fetchone()[0] == 1
    # Otra corrección igual pero de OTRO momento sí suma.
    cliente.post("/api/ocr/feedback", headers=cab, json={"items": [{**items[0], "ts": 1797286752999}]})
    conf = {(c["leido"], c["real"]): c["n"] for c in nexcam_db.listar_confusiones()}
    assert conf[("W", "M")] == 2


def _fila(placa, corregida_de, frames, ts, foto=None):
    with db.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO nexcam_avistamientos (placa, leida, confidence, frames, source, ts, device_uuid,
                                                 corregida_de, foto_placa)
               VALUES (?, ?, 0, ?, 'roi', ?, 'dev', ?, ?)""",
            (placa, placa, frames, ts, corregida_de, foto),
        )
        return cur.lastrowid


def test_reparar_revierte_solo_las_correcciones_sin_lecturas_propias(cliente, monkeypatch):
    monkeypatch.setattr(db, "respaldar_base", lambda sufijo: None)
    uid, _, _, _ = _preparar(cliente, monkeypatch)
    base = int(datetime(2026, 12, 14, 16, 0).timestamp() * 1000)
    a = _fila("WYL071", "MYL071", 0, base, foto="2026-12-14/1_WYL071_placa.jpg")
    b = _fila("JEN729", "UEN729", 1, base + 60_000)
    c = _fila("INP958", "INP955", 3, base + 120_000)  # 958 con lecturas propias: queda
    d = _fila("KOL357", "KOL357", 5, base + 180_000)  # volvió sola: queda
    e = _fila("TWI375", "THI375", 1, base + 240_000)  # con grabación: la votación nueva da TMI375
    # La foto de la placa original de la fila `a` existe: la fila vuelve a apuntarla.
    carpeta = nexcam_db.NEXCAM_FOTOS_DIR / "2026-12-14"
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / f"{a}_MYL071_placa.jpg").write_bytes(b"x")
    db.insertar_placa("UEN729", "carro", uid, None)

    repeticion = [
        {"t": base + 239_000, "placa": "THI375", "reemplaza": None},
        {"t": base + 239_500, "placa": "TMI375", "reemplaza": "THI375"},
    ]
    cambios = nexcam_reparar.plan(nexcam_reparar.filas_corregidas("2026-12-14", "2026-12-15"), repeticion)
    por_id = {x["id"]: x for x in cambios}
    assert por_id[a]["accion"] == "revertir" and por_id[a]["a"] == "MYL071"
    assert por_id[b]["accion"] == "revertir" and por_id[b]["a"] == "UEN729"
    assert por_id[c]["accion"] == "queda" and por_id[d]["accion"] == "queda"
    assert por_id[e]["a"] == "TMI375"

    with db.get_connection() as conn:
        antes = conn.execute("SELECT COUNT(*) FROM nexcam_avistamientos").fetchone()[0]
    assert nexcam_reparar.aplicar(cambios) == 3
    with db.get_connection() as conn:
        filas = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM nexcam_avistamientos")}
        assert conn.execute("SELECT COUNT(*) FROM nexcam_avistamientos").fetchone()[0] == antes  # nada se borra
    assert filas[a]["placa"] == "MYL071" and filas[a]["foto_placa"] == f"2026-12-14/{a}_MYL071_placa.jpg"
    assert filas[a]["corregida_de"] == "MYL071"
    assert filas[b]["placa"] == "UEN729" and filas[b]["en_lista"] == 1 and filas[b]["match_type"] == "exacta"
    assert filas[c]["placa"] == "INP958"
    assert filas[e]["placa"] == "TMI375"
    # Repetir no cambia nada más.
    assert nexcam_reparar.aplicar(nexcam_reparar.plan(nexcam_reparar.filas_corregidas("2026-12-14", "2026-12-15"),
                                                      repeticion)) == 0


def test_recontar_confusiones_sin_repetidas(cliente, monkeypatch):
    monkeypatch.setattr(db, "respaldar_base", lambda sufijo: None)
    with db.get_connection() as conn:
        for _ in range(3):  # la misma corrección llegó tres veces (app 0.6.6)
            conn.execute("INSERT INTO nexcam_feedback (leida, real, signo, ts, operador, device_uuid) "
                         "VALUES ('NTS452', 'WTS452', 1, 111, 'x', 'dev')")
            nexcam_db.aprender_confusion(conn, "NTS452", "WTS452", 1)
        conn.execute("INSERT INTO nexcam_feedback (leida, real, signo, ts, operador, device_uuid) "
                     "VALUES ('ABO123', 'ABQ123', 1, 222, 'x', 'dev')")
        nexcam_db.aprender_confusion(conn, "ABO123", "ABQ123", 1)
    tabla = nexcam_reparar.recontar_confusiones()
    assert tabla[("N", "W")] == (3, 1)
    assert tabla[("O", "Q")] == (1, 1)
    assert nexcam_reparar.aplicar_confusiones(tabla) == 1
    conf = {(c["leido"], c["real"]): c["n"] for c in nexcam_db.listar_confusiones()}
    assert conf[("N", "W")] == 1 and conf[("O", "Q")] == 1
