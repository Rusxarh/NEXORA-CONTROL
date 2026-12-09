"""
tests/test_ajustes_prompt21d.py
Prompt 21d: grado "Automático (por tiempo)" por defecto al cargar (no fija
grado_asignado; solo Grado 1/2/3 elegido a mano queda fijo) y acreedor
"(según carga)" cuando no hay RGM (el RGM siempre manda). Base TEMPORAL
(conftest); una prueba que no la use falla antes de escribir.
"""

import io
import json
import pathlib
from datetime import date, datetime, timedelta

import pytest

import acreedores
import camara
import database as db
import gestion_masiva
import rgm_cola
import usuarios

CLAVE = "clave-de-prueba-123"


@pytest.fixture(autouse=True)
def _nunca_la_base_real(request):
    if "cliente" not in request.fixturenames:
        original = db.DB_PATH
        db.DB_PATH = pathlib.Path("Z:/prueba_sin_base/no_existe.db")
        yield
        db.DB_PATH = original
    else:
        yield


def _admin(username):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin 21d", "Admin", username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _envejecer(placa, dias):
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET fecha_ingreso = ? WHERE placa = ?",
                     ((datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S"), placa))


def _grado(placa):
    v = db.buscar_placa(placa)
    return v["grado_asignado"], camara.grado_efectivo(v["fecha_ingreso"], v["grado_asignado"])


# --------------------------------------------------------------------------- 1) grado automático

def test_el_formulario_entiende_automatico():
    assert gestion_masiva._grado_desde_form("auto") is None
    assert gestion_masiva._grado_desde_form("") is None
    assert gestion_masiva._grado_desde_form("2") == 2
    assert gestion_masiva._grado_desde_form("Grado 3") == 3
    assert gestion_masiva.texto_grado(None) == "Automático (por tiempo)"


def test_automatico_no_fija_grado_y_baja_con_los_dias(cliente):
    admin = _admin("admin.d1")
    gestion_masiva.ejecutar_carga_masiva(["AUT001"], None, admin["id"])
    assert _grado("AUT001") == (None, 1)
    _envejecer("AUT001", 100)
    assert _grado("AUT001") == (None, 2)
    _envejecer("AUT001", 200)
    assert _grado("AUT001") == (None, 3)
    log = [l for l in db.listar_logs() if l["accion"] == "CARGA_MASIVA"][0]
    assert "Automático (por tiempo)" in log["observaciones"]


def test_elegir_grado_2_lo_fija(cliente):
    admin = _admin("admin.d2")
    gestion_masiva.ejecutar_carga_masiva(["FIJ002"], 2, admin["id"])
    assert _grado("FIJ002") == (2, 2)
    _envejecer("FIJ002", 300)
    assert _grado("FIJ002") == (2, 2)  # no cambia con los días


def test_automatico_sobre_activas_con_grado_a_mano(cliente):
    admin = _admin("admin.d3")
    gestion_masiva.ejecutar_carga_masiva(["MAN003", "TIE003"], 3, admin["id"])
    db.asignar_grado(["TIE003"], None)
    clasificadas = db.clasificar_placas_para_carga(["MAN003", "TIE003"], None)
    assert [c["placa"] for c in clasificadas["con_otro_grado"]] == ["MAN003"]
    resumen = gestion_masiva.ejecutar_carga_masiva(["MAN003", "TIE003"], None, admin["id"], actualizar_grado=True)
    assert resumen["grado_actualizado"] == 1 and _grado("MAN003")[0] is None


def test_pantalla_de_carga_automatico_por_defecto(cliente):
    _admin("admin.d4")
    assert cliente.post("/login", data={"username": "admin.d4", "password": CLAVE}, follow_redirects=False).status_code == 303
    html = cliente.get("/vehiculos/carga-masiva").text
    assert '<option value="auto" selected>Automático (por tiempo)</option>' in html
    assert "Grado 2 (fijo)" in html
    r = cliente.post("/gestion-masiva/carga/revisar", data={"texto": "ABC123"}).json()
    assert r["grado"] is None and r["grado_texto"] == "Automático (por tiempo)"


# --------------------------------------------------------------------------- 2) acreedor según carga

def _cargar_con_banco(placa, banco, usuario_id):
    db.aplicar_carga_masiva([{"placa": placa, "banco": banco}], usuario_id, registrar_auditoria_individual=False)


def test_acreedor_de_la_carga_sin_rgm_y_el_rgm_lo_reemplaza(cliente):
    admin = _admin("admin.d5")
    _cargar_con_banco("CAR001", "BANCO FINANDINA S.A.", admin["id"])
    _cargar_con_banco("CAR002", "FINANDINA", admin["id"])
    db.aplicar_carga_masiva([{"placa": "NAD001"}], admin["id"], registrar_auditoria_individual=False)
    # Una con RGM de Finandina (sin banco en la carga).
    db.aplicar_carga_masiva([{"placa": "RGM001"}], admin["id"], registrar_auditoria_individual=False)
    item = db.crear_item_rgm_cola("RGM001", "RGM", "panel", admin["id"])
    rgm_cola.completar_item(item, {"rgm": {"estado": "OK", "acreedor": {"razon_social": "BANCO FINANDINA S.A. BIC"}},
                                   "judicial": None})

    assert acreedores.acreedor_por_placa(["CAR001", "CAR002", "RGM001", "NAD001"]) == {
        "CAR001": "Finandina (según carga)", "CAR002": "Finandina (según carga)", "RGM001": "Finandina"}
    tarjetas = {a["nombre"]: a for a in acreedores.contar()}
    assert tarjetas["Finandina"]["n"] == 3
    assert acreedores.detalle_fuentes(tarjetas["Finandina"]) == "1 por RGM · 2 según carga"
    assert tarjetas["Sin acreedor"]["n"] == 1  # NAD001: ni RGM ni banco

    # Llega el RGM de CAR001 con OTRO acreedor: el RGM manda.
    item = db.crear_item_rgm_cola("CAR001", "RGM", "panel", admin["id"])
    rgm_cola.completar_item(item, {"rgm": {"estado": "OK", "acreedor": {"razon_social": "RCI COLOMBIA S.A."}},
                                   "judicial": None})
    assert acreedores.acreedor_por_placa(["CAR001"]) == {"CAR001": "RCI"}
    tarjetas = {a["nombre"]: a for a in acreedores.contar()}
    assert tarjetas["Finandina"]["n"] == 2 and tarjetas["RCI"]["n"] == 1
    assert acreedores.detalle_fuentes(tarjetas["Finandina"]) == "1 por RGM · 1 según carga"

    # Una carga nueva con banco no pisa al RGM.
    _cargar_con_banco("CAR001", "BANCO DAVIVIENDA", admin["id"])
    assert acreedores.acreedor_por_placa(["CAR001"]) == {"CAR001": "RCI"}


def test_carga_en_vehiculos_excel_y_equivalencias(cliente):
    import openpyxl

    admin = _admin("admin.d6")
    _cargar_con_banco("CAR010", "COOPERATIVA COTRAFA", admin["id"])
    # Equivalencia nueva: también normaliza el de la carga.
    acreedores.guardar_equivalencia("COTRAFA", "Cotrafa", admin["id"])
    assert acreedores.acreedor_por_placa(["CAR010"]) == {"CAR010": "Cotrafa (según carga)"}

    filas, total = acreedores.placas_de("Cotrafa")
    assert total == 1 and filas[0]["acreedor_texto"] == "Cotrafa (según carga)"
    libro = openpyxl.load_workbook(io.BytesIO(acreedores.excel_de("Cotrafa")))
    datos = dict(zip(*list(libro.active.values)[:2]))
    assert datos["Acreedor"] == "Cotrafa (según carga)"

    assert cliente.post("/login", data={"username": "admin.d6", "password": CLAVE}, follow_redirects=False).status_code == 303
    html = cliente.get("/", params={"acreedor": "Cotrafa"}).text
    assert "CAR 010" in html and "Cotrafa (según carga)" in html
    html = cliente.get("/gestion-masiva", params={"acreedor": "Cotrafa"}).text
    assert "1 según carga" in html and "(según carga)" in html


def test_migracion_llena_el_acreedor_de_la_carga(cliente):
    admin = _admin("admin.d7")
    _cargar_con_banco("MIG010", "GM FINANCIAL COLOMBIA", admin["id"])
    with db.get_connection() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_resumen_placa_acreedor_carga")
        conn.execute("ALTER TABLE resumen_placa DROP COLUMN acreedor_carga")
        conn.execute("ALTER TABLE resumen_placa DROP COLUMN banco_original")
    db._migrar_acreedor_carga_prompt21d()
    assert acreedores.acreedor_por_placa(["MIG010"]) == {"MIG010": "GM Financial (según carga)"}


def test_telegram_marca_las_de_la_carga(cliente, tmp_path, monkeypatch):
    import nexcam_telegram

    ruta_cfg = tmp_path / "telegram.json"
    ruta_cfg.write_text('{"token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabc12", "chats": [], "modo": "alertas", '
                        '"silencio": false, "en_vivo": true}')
    bot = nexcam_telegram.BotTelegram(ruta_cfg, log=lambda *a: None)
    llamadas = []
    monkeypatch.setattr(bot, "_llamar", lambda metodo, cuerpo: llamadas.append((metodo, cuerpo)) or {"message_id": 1})
    uid = db.crear_usuario(771021, "Admin Tg", "Admin", username="admin.d8", password_hash=usuarios.hash_password(CLAVE))
    bot._vincular(771021, [bot.codigo], "Admin Tg")
    _cargar_con_banco("TGC001", "BANCO FINANDINA S.A.", uid)
    llamadas.clear()
    bot._boton_pulsado({"id": "cb", "data": "acre:v:1:Finandina", "message": {"chat": {"id": 771021}, "message_id": 9}})
    texto = [c for m, c in llamadas if m == "editMessageText"][-1]["text"]
    assert "1 según carga" in texto and "TGC 001" in texto and "(según carga)" in texto
