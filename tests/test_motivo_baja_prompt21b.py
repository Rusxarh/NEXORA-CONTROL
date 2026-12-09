"""
tests/test_motivo_baja_prompt21b.py
Prompt 21b: quién dio de baja una placa y por qué. Todo en la base
TEMPORAL (conftest); una prueba que no la use falla antes de escribir.
Nombres, cédulas y teléfonos del chat son ficticios.
"""

import json
import pathlib
import time

import pytest

import carga_archivos
import database as db
import gestion_masiva
import nexcam_telegram
import usuarios

CLAVE = "clave-de-prueba-123"


@pytest.fixture(autouse=True)
def _nunca_la_base_real(request):
    if "cliente" not in request.fixturenames and "bot" not in request.fixturenames:
        original = db.DB_PATH
        db.DB_PATH = pathlib.Path("Z:/prueba_sin_base/no_existe.db")
        yield
        db.DB_PATH = original
    else:
        yield


@pytest.fixture()
def bot(tmp_path, monkeypatch, cliente):
    ruta_cfg = tmp_path / "telegram.json"
    ruta_cfg.write_text('{"token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabc12", "chats": [], "modo": "alertas", "silencio": false, "en_vivo": true}')
    b = nexcam_telegram.BotTelegram(ruta_cfg, log=lambda *a: None)
    b.llamadas = []

    def _llamar_falso(metodo, cuerpo):
        b.llamadas.append((metodo, cuerpo))
        return {"message_id": len(b.llamadas)} if metodo == "sendMessage" else {}

    monkeypatch.setattr(b, "_llamar", _llamar_falso)
    return b


def _admin(username, telegram_id=None):
    uid = db.crear_usuario(telegram_id or db.telegram_id_provisional(), f"Admin {username}", "Admin",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _login(cliente, username):
    assert cliente.post("/login", data={"username": username, "password": CLAVE},
                        follow_redirects=False).status_code == 303


def _cargar(admin, *placas, fecha=None):
    db.aplicar_carga_masiva([{"placa": p, "tipo_vehiculo": "carro", **({"fecha_ingreso_original": fecha} if fecha else {})}
                             for p in placas], admin["id"], registrar_auditoria_individual=False)


def _esperar(cliente, operacion, job_id):
    limite = time.monotonic() + 5
    while time.monotonic() < limite:
        d = cliente.get(f"/gestion-masiva/{operacion}/progreso/{job_id}").json()
        if d["estado"] in ("listo", "error"):
            return d
        time.sleep(0.05)
    raise AssertionError("no terminó")


def _historial(placa):
    return db.listar_historial_estado(placa)


# --- J1: ficha -----------------------------------------------------------------

def test_ficha_pide_motivo_y_muestra_quien_y_por_que(cliente):
    admin = _admin("admin.j1")
    _cargar(admin, "AAA111")
    _login(cliente, "admin.j1")

    html = cliente.get("/vehiculos/AAA111").text
    assert "Motivo de la baja (obligatorio)" in html and "Capturado / Recuperado" in html

    sin_motivo = cliente.post("/vehiculos/baja", data={"placa": "AAA111", "confirmar": "SI"}, follow_redirects=False)
    assert sin_motivo.status_code == 303 and db.buscar_placa("AAA111")["estado"] == "activo"

    cliente.post("/vehiculos/baja", data={"placa": "AAA111", "confirmar": "SI", "motivo": "Capturado / Recuperado",
                                          "detalle": "Patios de Bello"}, follow_redirects=False)
    v = db.buscar_placa("AAA111")
    assert v["estado"] == "baja" and v["baja_motivo"] == "Capturado / Recuperado"
    assert v["baja_detalle"] == "Patios de Bello" and v["baja_usuario_id"] == admin["id"] and v["baja_origen"] == "Ficha"
    assert v["observaciones"] is None  # el detalle de la baja no pisa por qué está en la lista

    ficha = cliente.get("/vehiculos/AAA111").text
    assert "por Admin admin.j1" in ficha and "Motivo: Capturado / Recuperado" in ficha
    assert "Detalle: Patios de Bello" in ficha and "Bajas y reactivaciones" in ficha
    log = db.listar_logs(placa="AAA111")[0]
    assert log["accion"] == "BAJA_PLACA" and log["motivo"] == "Capturado / Recuperado"


# --- J2: lote (BORRAR) + motivo deducido del chat ---------------------------------

CHAT = """[22/10/26, 7:46 a. m.] Coordinadora Sur: JSR411 - capturado
[23/10/26, 9:01 a. m.] Pedro Pérez: CANCELAR TUV234 CC 1020304050 cel 300 123 4567
BBB222"""


def test_deducir_motivo_de_la_palabra_y_limpiar_datos_personales():
    r = carga_archivos.extraer_bajas_de_texto(CHAT + "\nABC123 ya pagó, está al día\nDEF456 insolvencia")
    assert r["JSR411"] == {"motivo": "Capturado / Recuperado", "detalle": '"JSR411 - capturado" (chat del 22/10/2026)'}
    assert r["TUV234"]["motivo"] == "Cancelada por el banco"
    assert "1020304050" not in r["TUV234"]["detalle"] and "300" not in r["TUV234"]["detalle"]
    assert "Pedro" not in r["TUV234"]["detalle"] and "(chat del 23/10/2026)" in r["TUV234"]["detalle"]
    assert r["ABC123"]["motivo"] == "Pagó / Al día"
    assert r["DEF456"]["motivo"] == "Insolvencia"
    assert "BBB222" not in r


def test_borrar_lote_exige_motivo_y_usa_el_del_mensaje(cliente):
    admin = _admin("admin.j2")
    _cargar(admin, "JSR411", "TUV234", "BBB222")
    _login(cliente, "admin.j2")

    r = cliente.post("/gestion-masiva/baja/aplicar", data={"texto": "JSR411 TUV234 BBB222", "confirmar": "SI"})
    assert r.status_code == 400 and db.buscar_placa("BBB222")["estado"] == "activo"

    revisado = cliente.post("/gestion-masiva/baja/revisar",
                            data={"texto": "JSR411\nTUV234\nBBB222", "texto_original": CHAT}).json()
    assert revisado["total_con_motivo_del_mensaje"] == 2

    r = cliente.post("/gestion-masiva/baja/aplicar", data={
        "texto": "JSR411\nTUV234\nBBB222", "texto_original": CHAT, "confirmar": "SI",
        "motivo": "Error de carga / placa mal escrita", "detalle": "limpieza de diciembre"}).json()
    assert _esperar(cliente, "baja", r["job_id"])["estado"] == "listo"

    jsr, tuv, bbb = (db.buscar_placa(p) for p in ("JSR411", "TUV234", "BBB222"))
    assert jsr["baja_motivo"] == "Capturado / Recuperado" and jsr["baja_origen"] == "Importación WhatsApp"
    assert jsr["baja_detalle"] == '"JSR411 - capturado" (chat del 22/10/2026)'
    assert tuv["baja_motivo"] == "Cancelada por el banco"
    assert bbb["baja_motivo"] == "Error de carga / placa mal escrita" and bbb["baja_origen"] == "Baja masiva"
    assert bbb["baja_detalle"] == "limpieza de diciembre" and bbb["baja_usuario_id"] == admin["id"]

    logs = db.listar_logs(motivo="Error de carga / placa mal escrita")
    assert len(logs) == 1 and logs[0]["accion"] == "BAJA_MASIVA"
    assert "2 con el motivo tomado del mensaje" in logs[0]["observaciones"]
    assert [h["accion"] for h in _historial("BBB222")] == ["BAJA"]


# --- Telegram -----------------------------------------------------------------

def test_telegram_pide_motivo_con_botones_antes_de_quitar(bot):
    admin = _admin("admin.tg21b", telegram_id=777001)
    bot._vincular(777001, [bot.codigo], "Admin")
    _cargar(admin, "GHI789")

    bot._quitar(777001, admin["id"], "GHI789")
    assert db.buscar_placa("GHI789")["estado"] == "activo"
    botones = bot.llamadas[-1][1]["reply_markup"]["inline_keyboard"]
    indice = [b[0]["text"] for b in botones].index("Pagó / Al día")

    bot._boton_pulsado({"id": "q", "message": {"chat": {"id": 777001}, "message_id": 9},
                        "data": botones[indice][0]["callback_data"]})
    v = db.buscar_placa("GHI789")
    assert v["estado"] == "baja" and v["baja_motivo"] == "Pagó / Al día" and v["baja_origen"] == "Telegram"
    assert v["baja_usuario_id"] == admin["id"]
    assert "Motivo: Pagó / Al día" in bot.llamadas[-1][1]["text"]


def test_telegram_cancelar_no_quita(bot):
    admin = _admin("admin.tg21c", telegram_id=777002)
    bot._vincular(777002, [bot.codigo], "Admin")
    _cargar(admin, "JKL012")
    bot._quitar(777002, admin["id"], "JKL012")
    bot._boton_pulsado({"id": "q", "message": {"chat": {"id": 777002}, "message_id": 9}, "data": "bajamot:JKL012:x"})
    assert db.buscar_placa("JKL012")["estado"] == "activo"


# --- J3/J4: diálogo y reactivación -------------------------------------------------

def test_dialogo_muestra_quien_motivo_origen_y_fechas_colombianas(cliente):
    admin = _admin("admin.j3")
    _cargar(admin, "JSR411", fecha="2025-05-02 00:00:00")
    db.cambiar_estado_a_baja("JSR411", admin["id"], motivo="Capturado / Recuperado", detalle="Patios", origen="Ficha")
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET fecha_baja = '2026-12-09 04:22:00' WHERE placa = 'JSR411'")
        conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) VALUES ('JSR411', 'RGM', '{}', '2026-12-01 10:00:00')")
    _login(cliente, "admin.j3")

    d = cliente.post("/gestion-masiva/carga/revisar", data={"texto": "JSR411", "detalle": "1"}).json()["de_baja"][0]
    assert d["dada_de_baja"] == "09/12/2026, 4:22 a. m."
    assert d["por"] == "Admin admin.j3"
    assert d["motivo"] == "Capturado / Recuperado" and d["detalle"] == "Patios" and d["origen"] == "Ficha"
    assert d["en_lista_desde"] == "02/05/2025"
    assert d["ultima_vista"] == "RGM del 01/12/2026"
    assert d["aviso"].startswith("Ojo: se dio de baja porque ya fue capturada")
    for valor in d.values():
        assert "2026-12" not in str(valor)  # nunca ISO

    html = cliente.get("/vehiculos/carga-masiva").text
    assert "Motivo de reactivación (opcional)" in html and "Aplicar a todas las restantes" in html


def test_reactivar_desde_carga_guarda_motivo_y_usuario(cliente):
    admin = _admin("admin.j4")
    _cargar(admin, "AAA111", "BBB222", fecha="2025-01-15 00:00:00")
    for p in ("AAA111", "BBB222"):
        db.cambiar_estado_a_baja(p, admin["id"], motivo="Pagó / Al día")
    _login(cliente, "admin.j4")

    r = cliente.post("/gestion-masiva/carga/aplicar", data={
        "texto": "AAA111 BBB222", "confirmar": "SI",
        "reactivar": json.dumps({"AAA111": "El banco la volvió a pedir"})}).json()
    fin = _esperar(cliente, "carga", r["job_id"])
    assert fin["resumen"]["reactivadas"] == 1 and fin["resumen"]["omitidas"] == 1

    a = db.buscar_placa("AAA111")
    assert a["estado"] == "activo" and a["fecha_ingreso"].startswith("2025-01-15") and a["baja_motivo"] is None
    ultimo = _historial("AAA111")[0]
    assert ultimo["accion"] == "REACTIVACION" and ultimo["motivo"] == "El banco la volvió a pedir"
    assert ultimo["usuario_id"] == admin["id"] and ultimo["origen"] == "Carga masiva"
    log = db.listar_logs()[0]
    assert log["accion"] == "CARGA_MASIVA" and "El banco la volvió a pedir" in log["observaciones"]
    assert db.buscar_placa("BBB222")["estado"] == "baja"


def test_reactivacion_masiva_con_dialogo_y_motivos(cliente):
    admin = _admin("admin.j4b")
    _cargar(admin, "CCC333", "DDD444")
    for p in ("CCC333", "DDD444"):
        db.cambiar_estado_a_baja(p, admin["id"], motivo="Duplicada")
    _login(cliente, "admin.j4b")

    revisado = cliente.post("/gestion-masiva/reactivacion/revisar", data={"texto": "CCC333 DDD444", "detalle": "1"}).json()
    assert [d["placa"] for d in revisado["de_baja"]] == ["CCC333", "DDD444"]
    assert revisado["de_baja"][0]["motivo"] == "Duplicada"

    r = cliente.post("/gestion-masiva/reactivacion/aplicar", data={
        "texto": "CCC333\nDDD444", "confirmar": "SI",
        "motivos_json": json.dumps({"CCC333": "Se dio de baja por error", "DDD444": "Se dio de baja por error"})}).json()
    assert _esperar(cliente, "reactivacion", r["job_id"])["resumen"]["aplicadas"] == 2
    assert _historial("DDD444")[0]["motivo"] == "Se dio de baja por error"
    assert "Se dio de baja por error" in db.listar_logs()[0]["observaciones"]


# --- J5: bajas viejas -------------------------------------------------------------

def test_bajas_viejas_se_completan_desde_auditoria(cliente):
    admin = _admin("admin.j5")
    _cargar(admin, "OLD111", "OLD222", "OLD333")
    with db.get_connection() as conn:
        # Como estaban antes del 21b: baja sin columnas nuevas.
        conn.execute("UPDATE vehiculos SET estado='baja', fecha_baja='2026-11-01 10:00:00', baja_motivo=NULL, "
                     "baja_usuario_id=NULL, baja_origen=NULL WHERE placa LIKE 'OLD%'")
        conn.execute("INSERT INTO logs_auditoria (usuario_id, accion, placa_afectada, observaciones, fecha_hora) "
                     "VALUES (?, 'BAJA_PLACA', 'OLD111', 'Dada de baja por Telegram', '2026-11-01 10:00:00')", (admin["id"],))
        conn.execute("INSERT INTO logs_auditoria (usuario_id, accion, observaciones, fecha_hora) "
                     "VALUES (?, 'BAJA_MASIVA', 'Baja masiva (web): 1', '2026-11-01 10:02:00')", (admin["id"],))
        conn.execute("UPDATE vehiculos SET fecha_baja='2025-01-01 10:00:00' WHERE placa='OLD333'")
        antes = {f["placa"]: f["actualizado_en"] for f in conn.execute("SELECT placa, actualizado_en FROM vehiculos")}

    db._completar_bajas_viejas()

    o1, o2, o3 = (db.buscar_placa(p) for p in ("OLD111", "OLD222", "OLD333"))
    assert o1["baja_motivo"] == db.SIN_MOTIVO_BAJA and o1["baja_usuario_id"] == admin["id"] and o1["baja_origen"] == "Telegram"
    assert o2["baja_usuario_id"] == admin["id"] and o2["baja_origen"] == "Baja masiva"
    assert o3["baja_motivo"] == db.SIN_MOTIVO_BAJA and o3["baja_usuario_id"] is None
    with db.get_connection() as conn:
        despues = {f["placa"]: f["actualizado_en"] for f in conn.execute("SELECT placa, actualizado_en FROM vehiculos")}
    assert antes == despues  # no se manda nada nuevo a los teléfonos

    _login(cliente, "admin.j5")
    d = cliente.post("/gestion-masiva/carga/revisar", data={"texto": "OLD111", "detalle": "1"}).json()["de_baja"][0]
    assert d["por"] == "Admin admin.j5" and d["motivo"] == "Sin motivo registrado"


def test_auditoria_muestra_y_filtra_por_motivo(cliente):
    admin = _admin("admin.aud")
    _cargar(admin, "EEE555", "FFF666")
    db.cambiar_estado_a_baja("EEE555", admin["id"], motivo="Insolvencia", detalle="Ley 1116")
    db.cambiar_estado_a_baja("FFF666", admin["id"], motivo="Duplicada")
    _login(cliente, "admin.aud")
    html = cliente.get("/auditoria", params={"motivo": "Insolvencia"}).text
    assert "EEE555" in html and "Ley 1116" in html and "FFF666" not in html


def test_migracion_motivo_baja_es_aditiva(cliente):
    db.inicializar_db()
    with db.get_connection() as conn:
        columnas = {f["name"] for f in conn.execute("PRAGMA table_info(vehiculos)")}
        tablas = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"baja_motivo", "baja_detalle", "baja_usuario_id", "baja_origen"} <= columnas
    assert "historial_estado_placa" in tablas
