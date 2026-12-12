"""
Prompt 27 A1: la protección global de tests/conftest.py. Ninguna prueba
puede abrir la base real, el telegram.json real, el puerto 8000 ni los
servidores reales; y todas corren con NEXORA_PRUEBAS=1 y base temporal.
"""

import os
import socket
import sqlite3

import pytest

import conftest
import database as db
import nexcam_telegram


def test_cada_prueba_corre_en_modo_pruebas_y_con_base_temporal(tmp_path):
    assert os.environ.get("NEXORA_PRUEBAS") == "1"
    assert db.DB_PATH.resolve() != conftest.BASE_REAL
    assert db.DB_PATH.parent == tmp_path
    assert nexcam_telegram.CONFIG_PATH.resolve() != conftest.TELEGRAM_REAL
    assert not nexcam_telegram.CONFIG_PATH.exists()


def test_abrir_la_base_real_falla_de_inmediato():
    for forma in (str(conftest.BASE_REAL), conftest.BASE_REAL,
                  f"file:{conftest.BASE_REAL.as_posix()}?mode=ro"):
        with pytest.raises(conftest.ProteccionPruebas):
            sqlite3.connect(forma, uri=str(forma).startswith("file:"))
    with pytest.raises(conftest.ProteccionPruebas):
        open(conftest.BASE_REAL, "rb")
    with pytest.raises(conftest.ProteccionPruebas):
        sqlite3.connect(str(conftest.BASE_REAL) + "-wal")
    conftest._violaciones.clear()  # esta prueba las provoca a propósito


def test_el_telegram_json_real_no_se_puede_leer():
    with pytest.raises(conftest.ProteccionPruebas):
        conftest.TELEGRAM_REAL.read_text()
    conftest._violaciones.clear()


def test_conectarse_al_puerto_8000_falla_de_inmediato():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(conftest.ProteccionPruebas):
            s.connect(("127.0.0.1", 8000))
        with pytest.raises(conftest.ProteccionPruebas):
            s.connect_ex(("127.0.0.1", 8000))
    finally:
        s.close()
    with pytest.raises(conftest.ProteccionPruebas):
        socket.create_connection(("127.0.0.1", 8000), timeout=1)
    conftest._violaciones.clear()


def test_los_servidores_reales_no_se_resuelven():
    for host in conftest.HOSTS_REALES:
        with pytest.raises(conftest.ProteccionPruebas):
            socket.getaddrinfo(host, 443)
    conftest._violaciones.clear()


def test_una_base_temporal_y_otros_puertos_siguen_funcionando(tmp_path):
    with sqlite3.connect(tmp_path / "x.db") as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    servidor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    servidor.bind(("127.0.0.1", 0))
    servidor.listen(1)
    try:
        c = socket.create_connection(servidor.getsockname(), timeout=2)
        c.close()
    finally:
        servidor.close()


def test_si_el_codigo_atrapa_el_error_la_prueba_igual_queda_marcada():
    try:
        sqlite3.connect(str(conftest.BASE_REAL))
    except Exception:  # noqa: BLE001 -- como haría un try/except del código
        pass
    assert conftest._violaciones, "la violación debe quedar registrada para fallar al final"
    conftest._violaciones.clear()
