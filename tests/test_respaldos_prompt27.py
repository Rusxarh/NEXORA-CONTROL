"""
Prompt 27 A3: las copias .bak van a respaldos/, se conservan las 10 más
recientes, las de más de 30 días pasan a respaldos/viejas/ con aviso, y
NUNCA se borra ninguna. Todo en la carpeta temporal de la prueba.
"""

import os
import shutil
import time

import database as db

DIA = 86400


def _copia(carpeta, nombre, dias_atras, ahora):
    carpeta.mkdir(parents=True, exist_ok=True)
    archivo = carpeta / nombre
    archivo.write_bytes(b"copia inventada")
    os.utime(archivo, (ahora - dias_atras * DIA, ahora - dias_atras * DIA))
    return archivo


def test_respaldar_base_escribe_en_respaldos(cliente, tmp_path):
    destino = db.respaldar_base("prueba-a3")
    assert destino.parent == tmp_path / "respaldos"
    assert destino.exists()
    assert not list(tmp_path.glob("*.bak")), "nada suelto junto a la base"


def _sin_copias_del_arranque(tmp_path):
    # Las que dejó el fixture `cliente` al inicializar la base temporal.
    shutil.rmtree(tmp_path / "respaldos", ignore_errors=True)


def test_las_sueltas_se_mueven_sin_borrar_nada(cliente, tmp_path):
    _sin_copias_del_arranque(tmp_path)
    ahora = time.time()
    stem = db.DB_PATH.stem
    _copia(tmp_path, f"{stem}.antes-algo.bak", 2, ahora)
    (tmp_path / f"{stem}.antes-algo.bak-wal").write_bytes(b"")
    # Una con el mismo nombre ya en respaldos/: no se pisa.
    _copia(tmp_path / "respaldos", f"{stem}.antes-algo.bak", 5, ahora)
    assert db.mover_respaldos_sueltos() == 1
    en_respaldos = sorted(p.name for p in (tmp_path / "respaldos").iterdir())
    assert en_respaldos == [f"{stem}.antes-algo.2.bak", f"{stem}.antes-algo.2.bak-wal", f"{stem}.antes-algo.bak"]
    assert not list(tmp_path.glob("*.bak*"))


def test_rotacion_conserva_10_y_pasa_las_viejas(cliente, tmp_path):
    _sin_copias_del_arranque(tmp_path)
    ahora = time.time()
    carpeta = tmp_path / "respaldos"
    for i in range(8):
        _copia(carpeta, f"reciente-{i}.bak", i, ahora)          # 8 de esta semana
    for i in range(6):
        _copia(carpeta, f"vieja-{i}.bak", 40 + i, ahora)        # 6 de hace más de 30 días
    _copia(carpeta, "mes-pasado.bak", 20, ahora)                # 20 días: se queda aunque sobre
    movidas = db.rotar_respaldos(ahora)
    quedan = {p.name for p in carpeta.glob("*.bak")}
    viejas = {p.name for p in (carpeta / "viejas").glob("*.bak")}
    # Las 10 más recientes = 8 de la semana + la de 20 días + vieja-0.
    assert {"vieja-0.bak", "mes-pasado.bak"} <= quedan and len(quedan) == 10
    assert viejas == {f"vieja-{i}.bak" for i in range(1, 6)} and movidas == 5
    assert db.respaldos_viejos()["n"] == 5
    # Volver a rotar no mueve ni borra nada más.
    assert db.rotar_respaldos(ahora) == 0
    assert len(list(carpeta.rglob("*.bak"))) == 15


def test_diagnostico_muestra_el_aviso(cliente, tmp_path, monkeypatch):
    import usuarios

    monkeypatch.setattr(db, "respaldos_viejos", lambda: {"n": 3, "mb": 75, "carpeta": "x"})
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin A3", "Admin", username="admin.a3",
                           password_hash=usuarios.hash_password("clave-prueba-a3"))
    assert uid
    r = cliente.post("/login", data={"username": "admin.a3", "password": "clave-prueba-a3"}, follow_redirects=False)
    assert r.status_code in (302, 303)
    html = cliente.get("/consulta/diagnostico").text
    assert "3 copias viejas: puedes borrarlas" in html
    monkeypatch.setattr(db, "respaldos_viejos", lambda: {"n": 0, "mb": 0, "carpeta": "x"})
    assert "copias viejas" not in cliente.get("/consulta/diagnostico").text
