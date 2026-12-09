"""
tests/test_grados_prompt21c.py
Prompt 21c punto 1: grados 1-2-3 por tiempo (0-90 / 91-180 / +180 días),
grado manual fijo, quién ve qué y el trabajo de medianoche. Base TEMPORAL
(conftest); una prueba que no la use falla antes de escribir.
"""

import pathlib
from datetime import date, datetime, timedelta

import pytest

import camara
import database as db
import gestion_masiva
import grados
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"
HOY = datetime(2026, 12, 9, 10, 0, 0)


@pytest.fixture(autouse=True)
def _nunca_la_base_real(request):
    if "cliente" not in request.fixturenames:
        original = db.DB_PATH
        db.DB_PATH = pathlib.Path("Z:/prueba_sin_base/no_existe.db")
        yield
        db.DB_PATH = original
    else:
        yield


def _hace(dias: int) -> str:
    return (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")


def _admin(username="admin.g"):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin G", "Admin", username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _operador(grado, username):
    uid = db.crear_usuario(db.telegram_id_provisional(), f"Oper {grado}", "Operador", username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    db.establecer_grado_operativo(uid, grado)
    return db.obtener_usuario_por_id(uid)


def _placa(admin, placa, dias, grado_asignado=None):
    db.aplicar_carga_masiva([{"placa": placa, "tipo_vehiculo": "carro", "fecha_ingreso_original": _hace(dias)}],
                            admin["id"], registrar_auditoria_individual=False)
    if grado_asignado:
        db.asignar_grado([placa], grado_asignado)


@pytest.mark.parametrize("dias,grado", [(0, 1), (90, 1), (91, 2), (180, 2), (181, 3), (900, 3)])
def test_grado_por_tiempo_en_los_limites(dias, grado):
    fecha = (HOY - timedelta(days=dias)).strftime("%Y-%m-%d 23:59:00")
    assert camara.calcular_grado_placa(fecha, HOY) == grado
    assert camara.grado_efectivo(fecha, None, HOY) == grado
    assert camara.origen_grado(None) == "por tiempo"


def test_grado_manual_queda_fijo_aunque_pasen_los_dias():
    nueva = HOY.strftime("%Y-%m-%d %H:%M:%S")
    vieja = (HOY - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    assert camara.grado_efectivo(nueva, 2, HOY) == 2
    assert camara.grado_efectivo(vieja, 2, HOY) == 2       # no sube a 3 con los días
    assert camara.grado_efectivo(vieja, 1, HOY) == 1       # ni se queda en el de tiempo
    assert camara.origen_grado(2) == "asignado a mano"
    assert camara.grado_efectivo(nueva, 7, HOY) == 1       # un valor raro se ignora


def test_sql_del_grado_coincide_con_python(cliente):
    admin = _admin()
    casos = {"GAA090": (90, None), "GAA091": (91, None), "GAA180": (180, None), "GAA181": (181, None),
             "GMA002": (0, 2), "GMV001": (400, 1)}
    for placa, (dias, manual) in casos.items():
        _placa(admin, placa, dias, manual)
    expresion, params = camara.sql_grado_placa()
    with db.get_connection() as conn:
        en_sql = dict(conn.execute(f"SELECT placa, {expresion} FROM vehiculos", params).fetchall())
    for placa, (dias, manual) in casos.items():
        v = db.buscar_placa(placa)
        assert en_sql[placa] == camara.grado_efectivo(v["fecha_ingreso"], v["grado_asignado"]), placa
    assert en_sql == {"GAA090": 1, "GAA091": 2, "GAA180": 2, "GAA181": 3, "GMA002": 2, "GMV001": 1}


def test_visibilidad_por_grado_de_operador(cliente):
    admin = _admin()
    _placa(admin, "UNO111", 10)        # grado 1 por tiempo
    _placa(admin, "DOS222", 120)       # grado 2 por tiempo
    _placa(admin, "TRE333", 200)       # grado 3 por tiempo
    _placa(admin, "MAN222", 0, 2)      # nueva, grado 2 a mano (K2)
    _placa(admin, "MAN111", 300, 1)    # vieja, grado 1 a mano: queda fija en 1

    def ve(usuario):
        return {p["placa"] for p in nexcam_db.placas_activas_para_app(usuario)}

    todas = {"UNO111", "DOS222", "TRE333", "MAN222", "MAN111"}
    assert ve(db.obtener_usuario_por_id(admin["id"])) == todas
    assert ve(_operador("Grado 1", "o.g1")) == todas
    g2 = _operador("Grado 2", "o.g2")
    g3 = _operador("Grado 3", "o.g3")
    assert ve(g2) == {"DOS222", "TRE333", "MAN222"}
    assert ve(g3) == {"TRE333"}
    assert nexcam_db.contar_placas_para_app(0, g2) == 3  # K3: el total baja
    for usuario in (g2, g3):
        for p in nexcam_db.placas_activas_para_app(usuario):
            v = db.buscar_placa(p["placa"])
            assert nexcam_db._visible_para(usuario, v["fecha_ingreso"], v["grado_asignado"])


def test_placa_que_pasa_de_grado_1_a_2_llega_al_operador_de_grado_2(cliente):
    admin = _admin()
    g2 = _operador("Grado 2", "o.cruce")
    _placa(admin, "CRU090", 90)
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET actualizado_en = '2026-01-01 00:00:00'")
    desde = int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000)
    assert "CRU090" not in {p["placa"] for p in nexcam_db.placas_cambiadas_desde(desde, g2)}

    # Pasa un día: ahora tiene 91 días. La tarea de medianoche la marca.
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET fecha_ingreso = ? WHERE placa = 'CRU090'", (_hace(91),))
        conn.execute("UPDATE vehiculos SET actualizado_en = '2026-01-01 00:00:00'")
    hoy = date.today()
    assert grados.marcar_cambios_de_grado(hoy - timedelta(days=1), hoy) == 1
    assert "CRU090" in {p["placa"] for p in nexcam_db.placas_cambiadas_desde(desde, g2)}


def test_tarea_de_medianoche_no_marca_manuales_y_se_pone_al_dia(cliente):
    admin = _admin()
    _placa(admin, "AUT091", 91)
    _placa(admin, "AUT181", 181)
    _placa(admin, "MAN091", 91, 1)
    _placa(admin, "AUT050", 50)
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET actualizado_en = '2026-01-01 00:00:00'")
    hoy = date.today()
    assert grados.ejecutar_tarea_diaria(hoy) == 2
    with db.get_connection() as conn:
        marcadas = {f["placa"] for f in conn.execute(
            "SELECT placa FROM vehiculos WHERE actualizado_en > '2026-01-01 00:00:00'")}
    assert marcadas == {"AUT091", "AUT181"}
    # Ya corrió hoy: no repite.
    assert grados.ejecutar_tarea_diaria(hoy) == 0
    # Tres días apagado: pone al día los tres días.
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET fecha_ingreso = ? WHERE placa = 'AUT050'", (_hace(89),))  # cumple 91 en dos días
    assert grados.ejecutar_tarea_diaria(hoy + timedelta(days=3)) == 1


def test_segundos_hasta_medianoche_de_bogota():
    ahora = datetime(2026, 12, 9, 23, 59, 0, tzinfo=grados.ZONA_BOGOTA)
    assert 60 <= grados.segundos_hasta_medianoche(ahora) <= 70


def test_cargar_con_grado_2_queda_en_grado_2_aunque_sea_nueva(cliente):
    admin = _admin()
    gestion_masiva.ejecutar_carga_masiva(["NUE222"], 2, admin["id"])
    gestion_masiva.ejecutar_carga_masiva(["NUE111"], 1, admin["id"])
    v2, v1 = db.buscar_placa("NUE222"), db.buscar_placa("NUE111")
    assert v2["grado_asignado"] == 2 and camara.grado_efectivo(v2["fecha_ingreso"], 2) == 2
    assert v1["grado_asignado"] == 1  # el selector por defecto también queda fijo


def test_vehiculos_y_ficha_muestran_grado_y_filtran(cliente):
    admin = _admin("admin.vg")
    _placa(admin, "VGA111", 5)
    _placa(admin, "VGB222", 120)
    _placa(admin, "VGC222", 0, 2)
    cliente.post("/login", data={"username": "admin.vg", "password": CLAVE})
    html = cliente.get("/", params={"grado": "2"}).text
    assert "VGB222" in html.replace(" ", "") or "VGB" in html
    assert 'nx-grado-2' in html and "Grado 2" in html
    assert db.contar_vehiculos(grado=2) == 2 and db.contar_vehiculos(grado=1) == 1
    ficha = cliente.get("/vehiculos/VGC222").text
    assert "Grado 2 · asignado a mano" in ficha
    assert "Grado 2 · por tiempo" in cliente.get("/vehiculos/VGB222").text


def test_usuarios_explica_los_grados(cliente):
    admin = _admin("admin.ug")
    oper = _operador("Grado 1", "o.ug")
    cliente.post("/login", data={"username": "admin.ug", "password": CLAVE})
    html = cliente.get(f"/usuarios/{oper['id']}").text
    assert "Grado 1 ve todas · Grado 2 ve las de más de 90 días · Grado 3 ve las de más de 180 días" in html
    assert db.GRADOS_OPERATIVOS == ("Grado 1", "Grado 2", "Grado 3")
