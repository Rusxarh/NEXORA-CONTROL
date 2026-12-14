"""
Prompt 31 (NEXCAM 0.6.6): subida por partes de las grabaciones de la sesión ("caja negra").
Todo contra una carpeta temporal; no hay red real.
"""

import os
from datetime import date

import pytest

import nexcam_grabaciones as ng
from tests.test_nexcam_api import CLAVE, _crear_usuario, _login, _registrar_y_autorizar

NOMBRE = "S_2026-12-14_15-30-05_p01.mp4"


@pytest.fixture
def carpeta(tmp_path, monkeypatch):
    destino = tmp_path / "grabaciones"
    monkeypatch.setattr(ng, "CARPETA_GRABACIONES", destino)
    # Para que la limpieza de 15 días no borre la fecha fija de las pruebas.
    monkeypatch.setattr(ng, "DIAS_CONSERVAR", 100000)
    return destino


def _cabeceras(cliente, usuario="admin.grab", device="device-grab-01"):
    _crear_usuario("Admin Grab", "Admin", usuario)
    _registrar_y_autorizar(cliente, device)
    token = _login(cliente, usuario, device).json()["token"]
    return {"Authorization": f"Bearer {token}", "X-Device-UUID": device}


def _put(cliente, h, datos, desde, total, nombre=NOMBRE):
    return cliente.put(f"/api/nexcam/grabaciones/{nombre}", params={"desde": desde, "total": total},
                       content=datos, headers=h)


def test_subida_por_partes_y_reanudable(cliente, carpeta):
    h = _cabeceras(cliente)
    datos = os.urandom(3000)
    r = cliente.get(f"/api/nexcam/grabaciones/{NOMBRE}", headers=h)
    assert r.status_code == 200 and r.json() == {"recibidos": 0, "completo": False}

    r = _put(cliente, h, datos[:1000], 0, 3000)
    assert r.json() == {"recibidos": 1000, "completo": False}
    # Se corta la conexión: el teléfono pregunta y sigue desde ahí.
    assert cliente.get(f"/api/nexcam/grabaciones/{NOMBRE}", headers=h).json()["recibidos"] == 1000
    # Si manda desde un punto equivocado: 409 con lo recibido.
    r = _put(cliente, h, datos[500:1500], 500, 3000)
    assert r.status_code == 409
    assert "1000" in r.text
    assert _put(cliente, h, datos[1000:2000], 1000, 3000).json()["completo"] is False
    r = _put(cliente, h, datos[2000:], 2000, 3000)
    assert r.json() == {"recibidos": 3000, "completo": True}

    guardado = carpeta / "2026-12-14" / f"devicegr_{NOMBRE}"
    assert guardado.read_bytes() == datos
    assert not list(carpeta.rglob("*.parte"))
    # Repetir la última parte no duplica nada.
    assert _put(cliente, h, datos[2000:], 2000, 3000).json()["completo"] is True
    assert guardado.stat().st_size == 3000


def test_nombres_y_tamanos_no_validos(cliente, carpeta):
    h = _cabeceras(cliente)
    for malo in ("..%2F..%2Fmain.py", "S_2026-12-14_15-30-05_p01.exe", "S_2026-13-40_15-30-05_p01.mp4", "foto.jpg"):
        r = _put(cliente, h, b"x", 0, 1, nombre=malo)
        assert r.status_code in (400, 404), malo
    assert _put(cliente, h, b"x", 0, 0).status_code == 400
    assert _put(cliente, h, b"xx", 0, 1).status_code == 400  # se pasa del total
    assert not carpeta.exists() or not any(carpeta.rglob("*.mp4"))


def test_sin_sesion_no_sube(cliente, carpeta):
    r = cliente.put(f"/api/nexcam/grabaciones/{NOMBRE}", params={"desde": 0, "total": 1}, content=b"x")
    assert r.status_code == 401
    assert cliente.get(f"/api/nexcam/grabaciones/{NOMBRE}").status_code == 401
    assert not carpeta.exists()


def test_registro_jsonl_y_descarga_solo_admin(cliente, carpeta):
    h = _cabeceras(cliente)
    nombre = NOMBRE.replace(".mp4", ".jsonl")
    contenido = b'{"tipo":"inicio"}\n{"tipo":"cuadro","frameId":1}\n'
    assert _put(cliente, h, contenido, 0, len(contenido), nombre=nombre).json()["completo"] is True

    lista = ng.listar()
    assert lista[0]["fecha"] == "2026-12-14"
    archivo = lista[0]["archivos"][0]
    assert archivo["tipo"].startswith("Registro") and archivo["telefono"] == "devicegr"

    url = f"/nexcam/grabaciones/2026-12-14/{archivo['archivo']}"
    # Sin entrar a la web: no se descarga.
    assert cliente.get(url, follow_redirects=False).status_code in (302, 303, 401, 403)

    _crear_usuario("Oper Grab", "Operador", "oper.grab")
    cliente.post("/login", data={"username": "oper.grab", "password": CLAVE}, follow_redirects=False)
    assert cliente.get(url, follow_redirects=False).status_code in (302, 303, 401, 403)
    cliente.cookies.clear()

    assert cliente.post("/login", data={"username": "admin.grab", "password": CLAVE},
                        follow_redirects=False).status_code == 303
    r = cliente.get(url)
    assert r.status_code == 200 and r.content == contenido
    assert cliente.get("/nexcam/grabaciones/2026-12-14/..%2Fx.mp4").status_code == 404
    pagina = cliente.get("/nexcam", params={"tab": "grabaciones"})
    assert pagina.status_code == 200 and archivo["archivo"] in pagina.text


def test_se_borran_a_los_15_dias(carpeta, monkeypatch):
    monkeypatch.setattr(ng, "DIAS_CONSERVAR", 15)
    for fecha in ("2026-11-20", "2026-11-29", "2026-12-14"):
        d = carpeta / fecha
        d.mkdir(parents=True)
        (d / f"abc_S_{fecha}_10-00-00_p01.mp4").write_bytes(b"v")
    (carpeta / "otra-cosa").mkdir()
    assert ng.limpiar(hoy=date(2026, 12, 14)) == 1
    quedan = sorted(p.name for p in carpeta.iterdir())
    assert quedan == ["2026-11-29", "2026-12-14", "otra-cosa"]
