"""
tests/test_acreedores_prompt21c.py
Prompt 21c punto 3: placas divididas por acreedor (normalización con
tabla editable, conteos, Excel por acreedor, Vehículos, Telegram "Por
acreedor" solo Admin, nunca a Operador ni a la app). Base TEMPORAL
(conftest); una prueba que no la use falla antes de escribir. Telegram
falso: ningún mensaje real.
"""

import io
import json
import pathlib
from datetime import datetime, timedelta

import pytest

import acreedores
import database as db
import estudio_masivo as em
import nexcam_db
import nexcam_telegram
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


def _usuario(rol, username, telegram_id=None):
    uid = db.crear_usuario(telegram_id or db.telegram_id_provisional(), f"{rol} {username}", rol, username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _hace(dias):
    return (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")


def _placa_con_rgm(placa, acreedor, dias_ingreso=10, deudor="JUAN PEREZ"):
    db.aplicar_carga_masiva([{"placa": placa, "fecha_ingreso_original": _hace(dias_ingreso)}], None,
                            registrar_auditoria_individual=False)
    if acreedor is not False:
        datos = {"estado": "OK", "deudor_garante": {"nombre": deudor, "documento": "79111222"},
                 "acreedor": {"razon_social": acreedor} if acreedor else None, "vehiculo": {"marca": "MAZDA"}}
        db.crear_snapshot(placa, "RGM", json.dumps(datos))
        em.actualizar_resumen(placa)


def _base(cliente):
    _placa_con_rgm("FIN001", "BANCO FINANDINA S.A. BIC")
    _placa_con_rgm("FIN002", "FINANDINA", dias_ingreso=200)
    _placa_con_rgm("FIN003", "Banco Finandina SA BIC")
    _placa_con_rgm("RCI001", "RCI COLOMBIA S.A. COMPAÑIA DE FINANCIAMIENTO")
    _placa_con_rgm("GMF001", "GM FINANCIAL COLOMBIA S.A. COMPAÑIA DE FINANCIAMIENTO")
    _placa_con_rgm("DAV001", "BANCO DAVIVIENDA S.A.")
    _placa_con_rgm("SIN001", None)          # RGM sin acreedor
    _placa_con_rgm("NOR001", False)         # sin RGM
    _placa_con_rgm("NOR002", False)


# --------------------------------------------------------------------------- normalización

def test_normalizacion_con_las_equivalencias_y_el_original_guardado(cliente):
    _base(cliente)
    with db.get_connection() as conn:
        filas = {f["placa"]: dict(f) for f in conn.execute("SELECT placa, acreedor, acreedor_original FROM resumen_placa")}
    assert filas["FIN001"]["acreedor"] == "Finandina"
    assert filas["FIN002"]["acreedor"] == "Finandina"
    assert filas["FIN003"]["acreedor"] == "Finandina"
    assert filas["RCI001"]["acreedor"] == "RCI"
    assert filas["GMF001"]["acreedor"] == "GM Financial"
    assert filas["DAV001"]["acreedor"] == "Davivienda"
    assert filas["FIN001"]["acreedor_original"] == "BANCO FINANDINA S.A. BIC"  # el texto tal cual
    assert acreedores.normalizar("OTRO BANCO DE PRUEBA S.A.S.") == "Otro Banco de Prueba"


def test_tabla_editable_recalcula(cliente):
    admin = _usuario("Admin", "admin.ac1")
    _placa_con_rgm("COO001", "COOPERATIVA FINANCIERA COTRAFA")
    assert acreedores.acreedor_por_placa(["COO001"]) == {"COO001": "Cooperativa Financiera Cotrafa"}
    assert acreedores.guardar_equivalencia("cotrafa", "Cotrafa", admin["id"]) == 1
    assert acreedores.acreedor_por_placa(["COO001"]) == {"COO001": "Cotrafa"}
    eq = [e for e in acreedores.listar_equivalencias() if e["nombre"] == "Cotrafa"][0]
    assert eq["contiene"] == "COTRAFA" and eq["placas"] == 1
    with pytest.raises(db.ValorInvalidoError):
        acreedores.guardar_equivalencia("COTRAFA", "Otra", admin["id"])
    acreedores.borrar_equivalencia(eq["id"], admin["id"])
    assert acreedores.acreedor_por_placa(["COO001"]) == {"COO001": "Cooperativa Financiera Cotrafa"}
    assert len([l for l in db.listar_logs() if l["accion"] == "ACREEDOR_EQUIVALENCIA"]) == 2


def test_se_actualiza_con_cada_rgm_que_llega(cliente):
    import rgm_cola

    admin = _usuario("Admin", "admin.ac2")
    _placa_con_rgm("LLE001", False)
    item = db.crear_item_rgm_cola("LLE001", "RGM", "panel", admin["id"])
    rgm_cola.completar_item(item, {"rgm": {"estado": "OK", "acreedor": {"razon_social": "BANCO DAVIVIENDA S.A."},
                                           "deudor_garante": {"nombre": "X"}}, "judicial": None})
    assert acreedores.acreedor_por_placa(["LLE001"]) == {"LLE001": "Davivienda"}


def test_migracion_sobre_base_del_punto_2(cliente):
    """Una base que ya tenía resumen_placa SIN la columna acreedor (y sin
    la tabla de equivalencias) se completa sola, sin perder nada."""
    _placa_con_rgm("MIG001", "BANCO FINANDINA S.A. BIC")
    with db.get_connection() as conn:
        conn.execute("DROP TABLE acreedores_equivalencias")
        conn.execute("DROP INDEX idx_resumen_placa_acreedor")
        conn.execute("ALTER TABLE resumen_placa DROP COLUMN acreedor")
    db._migrar_acreedores_prompt21c()
    assert acreedores.acreedor_por_placa(["MIG001"]) == {"MIG001": "Finandina"}
    assert len(acreedores.listar_equivalencias()) == len(acreedores.EQUIVALENCIAS_INICIALES)


# --------------------------------------------------------------------------- conteos

def test_conteos_por_acreedor_y_combinados(cliente):
    _base(cliente)
    conteo = acreedores.contar()
    assert [(a["nombre"], a["n"]) for a in conteo] == [
        ("Finandina", 3), ("Davivienda", 1), ("GM Financial", 1), ("RCI", 1), ("RGM sin acreedor", 1), ("Sin acreedor", 2)]
    filas, total = em.listar(em.filtros_desde(acreedor="Finandina"))
    assert total == 3 and {f["placa"] for f in filas} == {"FIN001", "FIN002", "FIN003"}
    # combinable con grado (FIN002 tiene 200 días -> grado 3)
    filas, total = em.listar(em.filtros_desde(acreedor="Finandina", grado="3"))
    assert [f["placa"] for f in filas] == ["FIN002"]
    por_grado = {a["nombre"]: a["n"] for a in em.contar_acreedores(em.filtros_desde(grado="1"))}
    assert por_grado["Finandina"] == 2
    filas, total = em.listar(em.filtros_desde(acreedor=acreedores.SIN_RGM))
    assert {f["placa"] for f in filas} == {"NOR001", "NOR002"}
    # sin revisar: las de RGM ya cuentan como revisadas
    filas, total = em.listar(em.filtros_desde(acreedor="Finandina", sin_revisar="1"))
    assert total == 0


# --------------------------------------------------------------------------- Excel

def test_excel_por_acreedor(cliente):
    import openpyxl

    _base(cliente)
    libro = openpyxl.load_workbook(io.BytesIO(acreedores.excel_de("Finandina")))
    filas = list(libro.active.values)
    assert list(filas[0]) == acreedores.COLUMNAS_EXCEL
    assert {f[0] for f in filas[1:]} == {"FIN001", "FIN002", "FIN003"}
    fila = dict(zip(filas[0], [f for f in filas[1:] if f[0] == "FIN002"][0]))
    assert fila["Grado"] == 3 and fila["Deudor"] == "JUAN PEREZ" and fila["Documento"] == "79111222"
    assert fila["Fecha RGM"]


def _login(cliente, username):
    assert cliente.post("/login", data={"username": username, "password": CLAVE},
                        follow_redirects=False).status_code == 303


def test_web_tarjetas_excel_vehiculos_y_equivalencias(cliente):
    _usuario("Admin", "admin.acw")
    _base(cliente)
    _login(cliente, "admin.acw")
    html = cliente.get("/gestion-masiva").text
    assert "🏦 Por acreedor" in html and "Finandina <b>3</b>" in html and "Sin acreedor <b>2</b>" in html
    assert "3 por RGM" in html
    html = cliente.get("/gestion-masiva", params={"acreedor": "Finandina"}).text
    assert "Descargar Excel de Finandina" in html and "FIN001" in html and "RCI001" not in html
    r = cliente.get("/gestion-masiva/acreedor/excel", params={"acreedor": "Finandina"})
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "placas-finandina" in r.headers["content-disposition"]

    html = cliente.get("/").text
    assert ">Acreedor</th>" in html and "Todos los acreedores" in html
    html = cliente.get("/", params={"acreedor": "RCI"}).text
    assert "RCI 001" in html
    assert "FIN 001" not in html
    vivo = cliente.get("/vehiculos/buscar-vivo", params={"q": "FIN"}).json()["coincidencias"]
    assert {v["acreedor"] for v in vivo} == {"Finandina"}

    assert "Cómo vienen en el RGM" in cliente.get("/gestion-masiva/acreedores").text
    r = cliente.post("/gestion-masiva/acreedores/guardar", data={"contiene": "DAVIVIENDA", "nombre": "Banco Davivienda"},
                     follow_redirects=False)
    assert "Ya+hay" in r.headers["location"] or "Ya%20hay" in r.headers["location"]


def test_operador_no_ve_acreedor_ni_en_la_web_ni_en_la_app(cliente):
    _base(cliente)
    _usuario("Operador", "oper.ac")
    cliente.post("/login", data={"username": "oper.ac", "password": CLAVE}, follow_redirects=False)
    for ruta in ("/gestion-masiva", "/gestion-masiva/acreedor/excel?acreedor=Finandina", "/gestion-masiva/acreedores"):
        r = cliente.get(ruta, follow_redirects=False)
        assert r.status_code in (302, 303, 401, 403)
        assert "Finandina" not in r.text
    # App NEXCAM: la lista blanca no lleva acreedor/deudor/documento.
    vehiculo = nexcam_db._vehiculo_para_app({**db.buscar_placa("FIN001"), "updated_ms": 0})
    texto = json.dumps(vehiculo, ensure_ascii=False).upper()
    assert "FINANDINA" not in texto and "JUAN PEREZ" not in texto and "79111222" not in texto


# --------------------------------------------------------------------------- Telegram

@pytest.fixture
def bot(tmp_path, monkeypatch, cliente):
    ruta_cfg = tmp_path / "telegram.json"
    ruta_cfg.write_text('{"token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabc12", "chats": [], "modo": "alertas", '
                        '"silencio": false, "en_vivo": true}')
    b = nexcam_telegram.BotTelegram(ruta_cfg, log=lambda *a: None)
    b.llamadas = []

    def _llamar_falso(metodo, cuerpo):
        b.llamadas.append((metodo, cuerpo))
        if metodo == "getMe":
            return {"username": "nexcam_prueba_bot"}
        return {"message_id": len(b.llamadas)}

    monkeypatch.setattr(b, "_llamar", _llamar_falso)
    monkeypatch.setattr(b, "_enviar_documento",
                        lambda chat_id, ruta, caption, nombre, *a, **k: b.llamadas.append(("sendDocument", {
                            "chat_id": chat_id, "nombre": nombre, "bytes": ruta.read_bytes()})) or {"message_id": 1})
    return b


def _pulsar(bot, chat_id, data, message_id=50):
    bot._boton_pulsado({"id": "cb1", "data": data, "message": {"chat": {"id": chat_id}, "message_id": message_id}})


def _mensaje(bot, chat_id, texto):
    bot._mensaje(chat_id, texto, "Prueba")


def test_telegram_por_acreedor_admin(bot):
    import openpyxl

    _usuario("Admin", "admin.tga", telegram_id=771001)
    bot._vincular(771001, [bot.codigo], "Admin tga")
    for i in range(12):
        _placa_con_rgm(f"TGF{i:03d}", "BANCO FINANDINA S.A. BIC", dias_ingreso=i)
    _placa_con_rgm("TGR001", "RCI COLOMBIA")
    bot.llamadas.clear()

    _mensaje(bot, 771001, nexcam_telegram.B["estado"])
    cuerpo = [c for m, c in bot.llamadas if m == "sendMessage"][-1]
    assert cuerpo["reply_markup"]["inline_keyboard"][0][0] == {"text": "🏦 Por acreedor", "callback_data": "acre:lista"}

    bot.llamadas.clear()
    _pulsar(bot, 771001, "acre:lista")
    cuerpo = [c for m, c in bot.llamadas if m == "editMessageText"][-1]
    botones = [b for fila in cuerpo["reply_markup"]["inline_keyboard"] for b in fila]
    assert botones[0] == {"text": "Finandina (12)", "callback_data": "acre:v:1:Finandina"}
    assert {"text": "RCI (1)", "callback_data": "acre:v:1:RCI"} in botones

    bot.llamadas.clear()
    _pulsar(bot, 771001, "acre:v:1:Finandina")
    cuerpo = [c for m, c in bot.llamadas if m == "editMessageText"][-1]
    assert "Finandina</b> · 12 placa(s)" in cuerpo["text"] and "Página 1 de 2" in cuerpo["text"]
    assert cuerpo["text"].count("Grado") == 10
    teclado = cuerpo["reply_markup"]["inline_keyboard"]
    assert {"text": "▶", "callback_data": "acre:v:2:Finandina"} in teclado[0]
    assert {"text": "⬅️ Volver", "callback_data": "acre:lista"} in teclado[1]

    _pulsar(bot, 771001, "acre:v:2:Finandina")
    cuerpo = [c for m, c in bot.llamadas if m == "editMessageText"][-1]
    assert cuerpo["text"].count("Grado") == 2

    bot.llamadas.clear()
    _pulsar(bot, 771001, "acre:x:Finandina")
    doc = [c for m, c in bot.llamadas if m == "sendDocument"][-1]
    assert doc["nombre"] == "placas-finandina.xlsx"
    filas = list(openpyxl.load_workbook(io.BytesIO(doc["bytes"])).active.values)
    assert len(filas) == 13


def test_telegram_por_acreedor_operador_no(bot):
    _usuario("Operador", "oper.tgo", telegram_id=771002)
    bot._vincular(771002, [bot.codigo], "Oper tgo")
    _placa_con_rgm("TGO001", "BANCO FINANDINA S.A. BIC")
    bot.llamadas.clear()
    _mensaje(bot, 771002, nexcam_telegram.B["estado"])
    cuerpo = [c for m, c in bot.llamadas if m == "sendMessage"][-1]
    assert "Por acreedor" not in json.dumps(cuerpo, ensure_ascii=False)
    bot.llamadas.clear()
    for data in ("acre:lista", "acre:v:1:Finandina", "acre:x:Finandina"):
        _pulsar(bot, 771002, data)
    assert [m for m, _ in bot.llamadas if m != "answerCallbackQuery"] == []
