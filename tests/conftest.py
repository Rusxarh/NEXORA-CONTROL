"""
tests/conftest.py
Protección GLOBAL de la suite (Prompt 27 A1) + fixture `cliente`.

Para TODAS las pruebas, sin que cada archivo tenga que acordarse:
- NEXORA_PRUEBAS=1 desde antes de importar cualquier módulo de NEXORA: el bot
  de Telegram, Judicial directo, el estudio masivo y la tarea de grados no
  arrancan (cada módulo lo revisa en _pruebas_activas()).
- database.DB_PATH apunta a una base TEMPORAL nueva en cada prueba (y a una
  de la sesión mientras se importan los archivos de prueba).
- nexcam_telegram.CONFIG_PATH apunta a un archivo que nunca existe.
- Guardias que FALLAN de inmediato (ProteccionPruebas) si algo intenta:
  abrir MasterPlacas.db real (sqlite3.connect / open), leer o escribir el
  telegram.json real, conectarse al puerto 8000 (el NEXORA real) o resolver
  los servidores reales de Telegram, RGM o la Rama Judicial. Además, si
  algún código atrapa el error y sigue, la prueba igual falla al terminar.
"""

import builtins
import importlib
import io
import os
import socket
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
BASE_REAL = (RAIZ / "MasterPlacas.db").resolve()
TELEGRAM_REAL = (RAIZ / "telegram.json").resolve()
PUERTO_REAL = 8000
HOSTS_REALES = (
    "api.telegram.org",
    "garantiasmobiliarias.com.co",
    "consultaprocesos.ramajudicial.gov.co",
)


class ProteccionPruebas(RuntimeError):
    """Una prueba intentó tocar algo real (base, Telegram, puerto 8000)."""


_violaciones: list = []


def _origen() -> str:
    """Dónde (archivo:línea de NEXORA, no de pruebas ni librerías) se
    intentó la conexión: para saber qué código hay que simular."""
    import traceback

    propios = [f"{Path(m.filename).name}:{m.lineno} {m.name}" for m in traceback.extract_stack()[:-3]
               if Path(m.filename).parent == RAIZ]
    return f" (desde {' ← '.join(reversed(propios[-9:]))})" if propios else ""


def _violacion(texto: str):
    texto += _origen()
    _violaciones.append(texto)
    raise ProteccionPruebas(texto)


def _ruta_de(objetivo):
    """Ruta absoluta de lo que se quiere abrir (str, Path o URI file:...)."""
    if isinstance(objetivo, int):
        return None
    try:
        texto = os.fspath(objetivo)
    except TypeError:
        return None
    if isinstance(texto, bytes):
        texto = texto.decode(errors="ignore")
    if texto.startswith("file:"):
        texto = texto[5:].split("?", 1)[0]
    if not texto or texto == ":memory:":
        return None
    try:
        return Path(texto).resolve()
    except (OSError, ValueError):
        return None


def _es_prohibida(ruta) -> bool:
    if ruta is None:
        return False
    if ruta == TELEGRAM_REAL:
        return True
    # La base real y sus archivos -wal / -shm / -journal.
    return ruta.parent == BASE_REAL.parent and ruta.name.startswith(BASE_REAL.name)


# ---------------------------------------------------------------------------
# Guardias (se instalan una vez, al cargar este archivo)
# ---------------------------------------------------------------------------

_connect_original = sqlite3.connect
_open_original = builtins.open
_io_open_original = io.open
_sock_connect_original = socket.socket.connect
_sock_connect_ex_original = socket.socket.connect_ex
_getaddrinfo_original = socket.getaddrinfo


def _connect_protegido(database, *args, **kwargs):
    if _es_prohibida(_ruta_de(database)):
        _violacion(f"una prueba intentó abrir la base REAL: {database}")
    return _connect_original(database, *args, **kwargs)


def _open_protegido(file, *args, **kwargs):
    if _es_prohibida(_ruta_de(file)):
        _violacion(f"una prueba intentó abrir un archivo REAL: {file}")
    return _io_open_original(file, *args, **kwargs)


def _revisar_destino(direccion):
    if isinstance(direccion, tuple) and len(direccion) >= 2 and direccion[1] == PUERTO_REAL:
        _violacion(f"una prueba intentó conectarse al puerto {PUERTO_REAL} (NEXORA real): {direccion}")


def _sock_connect_protegido(self, direccion):
    _revisar_destino(direccion)
    return _sock_connect_original(self, direccion)


def _sock_connect_ex_protegido(self, direccion):
    _revisar_destino(direccion)
    return _sock_connect_ex_original(self, direccion)


def _getaddrinfo_protegido(host, *args, **kwargs):
    nombre = host.decode() if isinstance(host, bytes) else str(host or "")
    if any(nombre == h or nombre.endswith("." + h) for h in HOSTS_REALES):
        _violacion(f"una prueba intentó llegar a un servidor real: {nombre}")
    return _getaddrinfo_original(host, *args, **kwargs)


def _instalar_guardias():
    os.environ["NEXORA_PRUEBAS"] = "1"
    sqlite3.connect = _connect_protegido
    builtins.open = _open_protegido
    io.open = _open_protegido
    socket.socket.connect = _sock_connect_protegido
    socket.socket.connect_ex = _sock_connect_ex_protegido
    socket.getaddrinfo = _getaddrinfo_protegido


_instalar_guardias()

# Base de la SESIÓN: la usan los archivos de prueba que importan módulos de
# NEXORA al cargarse (antes de que exista el tmp_path de cada prueba).
_DIR_SESION = Path(tempfile.mkdtemp(prefix="nexora-pruebas-"))

import database as db  # noqa: E402  (después de las guardias, a propósito)
import nexcam_api  # noqa: E402
import nexcam_db  # noqa: E402
import nexcam_telegram  # noqa: E402
import seguridad  # noqa: E402

db.DB_PATH = _DIR_SESION / "sesion.db"
nexcam_telegram.CONFIG_PATH = _DIR_SESION / "telegram_nunca_existe.json"


@pytest.fixture(autouse=True)
def _aislar_de_lo_real(tmp_path, monkeypatch):
    """Cada prueba: base temporal propia (vacía), NEXORA_PRUEBAS=1 y ningún
    telegram.json real. Si una guardia saltó (aunque el código la haya
    atrapado), la prueba falla al terminar."""
    monkeypatch.setenv("NEXORA_PRUEBAS", "1")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "base_prueba.db")
    monkeypatch.setattr(nexcam_telegram, "CONFIG_PATH", tmp_path / "telegram_nunca_existe.json")
    monkeypatch.setattr(nexcam_db, "NEXCAM_FOTOS_DIR", tmp_path / "fotos")
    _violaciones.clear()

    # Temporizadores (p. ej. el refresco de mensajes del bot): si uno se
    # dispara después de la prueba, ya sin los parches, llamaría al Telegram
    # real. Se anotan todos y se cancelan al terminar cada prueba.
    temporizadores = []
    _TimerOriginal = threading.Timer

    class _TimerAnotado(_TimerOriginal):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            temporizadores.append(self)

    monkeypatch.setattr(threading, "Timer", _TimerAnotado)
    yield
    for t in temporizadores:
        t.cancel()
    for t in temporizadores:
        if t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2)
    if _violaciones:
        detalle = "; ".join(dict.fromkeys(_violaciones))
        _violaciones.clear()
        pytest.fail(f"Protección de pruebas: {detalle}", pytrace=False)


@pytest.fixture()
def cliente(tmp_path, monkeypatch):
    """Base de datos SQLite temporal ya inicializada y el `app` de FastAPI
    recargado para que su inicialización corra contra esa base."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_nexcam.db")
    monkeypatch.setattr(nexcam_db, "NEXCAM_FOTOS_DIR", tmp_path / "fotos")
    db.inicializar_db()
    nexcam_db.inicializar_nexcam_db()

    # Evita que los oyentes (bot) de reloads anteriores se acumulen entre pruebas.
    nexcam_api._oyentes.clear()
    nexcam_api._suscriptores_sse.clear()
    nexcam_api._suscriptores_app.clear()
    # Prompt 11 punto 2: el límite de intentos de login vive en memoria;
    # cada prueba empieza sin fallos acumulados de otra.
    seguridad.limite_login.reiniciar()

    import main

    importlib.reload(main)
    from fastapi.testclient import TestClient

    # Como si la petición viniera de la propia PC (127.0.0.1): Consulta y
    # /rgm/trabajador/* solo atienden peticiones locales. Las pruebas de
    # "desde internet" crean su propio cliente con otra IP.
    return TestClient(main.app, client=("127.0.0.1", 50000))
