"""
tests/test_rediseno_inicio.py
Rediseño, parte 2: datos de las tarjetas del Inicio (inicio_datos.py), el
GET /inicio/actividad, el Inicio completo y el selector segmentado de
Consulta. Base de prueba temporal (nunca MasterPlacas.db).
"""

import json
from datetime import datetime, timedelta

import database as db
import inicio_datos
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"


def _admin(nombre="Admin Inicio", username="admin.inicio"):
    uid = db.crear_usuario(db.telegram_id_provisional(), nombre, "Admin",
                            username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _login(cliente, username="admin.inicio"):
    r = cliente.post("/login", data={"username": username, "password": CLAVE}, follow_redirects=False)
    assert r.status_code == 303


def _avistamiento(admin, placa, cuando: datetime):
    sesion = {"usuario_id": admin["id"], "nombre": admin["nombre"], "device_uuid": "tel-inicio"}
    nexcam_db.registrar_avistamiento(sesion, placa, placa, "exact", 0.97, None, None, "prueba",
                                     None, None, int(cuando.timestamp() * 1000), None, None)
    with db.get_connection() as conn:
        conn.execute("UPDATE nexcam_avistamientos SET recibido_en = ? WHERE id = (SELECT MAX(id) FROM nexcam_avistamientos)",
                     (cuando.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.commit()


def test_estado_base_y_coincidencias(cliente):
    admin = _admin()
    for p in ("AAA111", "BBB222", "CCC333", "DDD444"):
        db.insertar_placa(p, "carro", admin["id"], None)
    ahora = datetime.now()
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET rgm_actualizado_en = ? WHERE placa = 'AAA111'", (ahora.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute("UPDATE vehiculos SET fecha_ingreso = ? WHERE placa = 'DDD444'",
                     ((ahora - timedelta(days=120)).strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute("INSERT INTO rgm_cola (placa, alcance, origen, solicitado_por, estado, creado) VALUES ('BBB222', 'RGM', 'panel', ?, 'PENDIENTE', ?)",
                     (admin["id"], ahora.strftime("%Y-%m-%d %H:%M:%S")))
        conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) VALUES ('AAA111', 'JUDICIAL', ?, ?)",
                     (json.dumps({"procesos": [{"radicado": "1"}]}), ahora.strftime("%Y-%m-%d %H:%M:%S")))
        conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) VALUES ('CCC333', 'JUDICIAL', ?, ?)",
                     (json.dumps({"procesos": []}), ahora.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    _avistamiento(admin, "AAA111", ahora)                       # coincidencia hoy
    _avistamiento(admin, "ZZZ999", ahora)                       # leída hoy, no está en la lista
    _avistamiento(admin, "BBB222", ahora - timedelta(days=40))  # coincidencia vieja

    filas = {f["nombre"]: {s["etiqueta"]: s["n"] for s in f["segmentos"]} for f in inicio_datos.estado_base()}
    assert filas["Placas"] == {"Con estudio": 1, "En estudio": 1, "Sin estudio": 2}
    assert filas["Estudio RGM-Judicial"] == {"Con proceso": 1, "En cola": 1, "Sin proceso": 1}
    assert filas["Avistamientos NEXCAM"] == {"Con coincidencia": 2, "Hoy": 1, "Resto": 0}

    co = inicio_datos.coincidencias()
    assert co["total"] == 2 and co["hoy"] == 1 and co["viejas"] == 1
    assert co["semana"] >= 1


def test_base_vacia_todo_en_cero(cliente):
    filas = inicio_datos.estado_base()
    assert all(f["total"] == 0 for f in filas)
    assert inicio_datos.coincidencias() == {"total": 0, "hoy": 0, "semana": 0, "viejas": 0}
    es = inicio_datos.estudio_masivo()
    assert es["existe"] is False and es["pct"] == 0
    assert inicio_datos.ultimos_avistamientos() == []


def test_estudio_masivo_ultimo(cliente):
    admin = _admin()
    with db.get_connection() as conn:
        conn.execute("""INSERT INTO estudios_masivos (admin_id, periodo, total_placas, procesadas, con_error, estado, creado_en, actualizado_en)
                        VALUES (?, 'ultimos_15_dias', 200, 150, 10, 'EN_CURSO', '2026-12-01 10:00:00', '2026-12-01 10:00:00')""", (admin["id"],))
        conn.commit()
    es = inicio_datos.estudio_masivo()
    assert es == {"existe": True, "total": 200, "correctas": 140, "con_error": 10, "pendientes": 50, "pct": 75,
                  "estado": "EN_CURSO", "creado_en": "2026-12-01 10:00:00"}


def test_actividad_por_hora_y_por_dia(cliente):
    admin = _admin()
    db.insertar_placa("EEE555", "carro", admin["id"], None)
    ahora = datetime.now().replace(hour=15, minute=10)
    _avistamiento(admin, "EEE555", ahora)
    _avistamiento(admin, "FFF666", ahora.replace(hour=9))
    _avistamiento(admin, "GGG777", ahora - timedelta(days=3))

    hoy = inicio_datos.actividad("hoy", ahora=ahora)
    assert len(hoy["etiquetas"]) == 24 and hoy["lecturas"][15] == 1 and hoy["lecturas"][9] == 1
    assert hoy["coincidencias"][15] == 1 and hoy["total"] == 2

    siete = inicio_datos.actividad("7d", ahora=ahora)
    assert len(siete["lecturas"]) == 7 and siete["lecturas"][-1] == 2 and siete["lecturas"][-4] == 1
    assert siete["total"] == 3 and siete["maximo"] == 2

    treinta = inicio_datos.actividad("30d", ahora=ahora)
    assert len(treinta["lecturas"]) == 30 and treinta["total"] == 3
    assert inicio_datos.actividad("cualquier-cosa", ahora=ahora)["rango"] == "7d"


def test_get_actividad_requiere_sesion_y_responde_json(cliente):
    r = cliente.get("/inicio/actividad?rango=hoy", follow_redirects=False)
    assert r.status_code in (303, 401)
    _admin()
    _login(cliente)
    for rango, largo in (("hoy", 24), ("7d", 7), ("30d", 30)):
        d = cliente.get(f"/inicio/actividad?rango={rango}").json()
        assert d["rango"] == rango and len(d["lecturas"]) == largo


def test_inicio_muestra_las_tarjetas_nuevas(cliente):
    admin = _admin()
    db.insertar_placa("HHH888", "carro", admin["id"], "Motivo")
    _avistamiento(admin, "HHH888", datetime.now())
    _login(cliente)
    html = cliente.get("/hoy").text
    for texto in ("Estado de la base", "Coincidencias NEXCAM", "Esta semana", "revisar vigencia",
                  "Estudio masivo", "Actividad", 'data-rango="30d"', "Últimos avistamientos",
                  'class="nx-placa-co"', "HHH 888", "nx-segbar", "data-entrada", "data-cuenta",
                  "/static/js/vendor/gsap.min.js"):
        assert texto in html, texto


def test_consulta_selector_segmentado(cliente):
    _admin()
    _login(cliente)
    html = cliente.get("/consulta").text
    assert 'id="nexoraSelectorAlcance"' in html and "data-segmented" in html and 'class="nx-seg-pill"' in html
    for alcance in ("RGM", "JUDICIAL", "COMPLETO"):
        assert f'data-alcance="{alcance}"' in html
    assert 'id="nexoraAlcanceElegido" value="RGM"' in html


def test_gsap_y_motion_se_sirven(cliente):
    g = cliente.get("/static/js/vendor/gsap.min.js")
    m = cliente.get("/static/js/motion.js")
    assert g.status_code == 200 and "GSAP 3.13.0" in g.text
    assert m.status_code == 200 and "power3.inOut" in m.text and "round 14px" in m.text
