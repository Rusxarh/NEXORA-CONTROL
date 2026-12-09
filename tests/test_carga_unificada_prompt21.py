"""
tests/test_carga_unificada_prompt21.py
Prompt 21: carga masiva "limpieza de placas" como Orion (CARGAR / BORRAR).
Todo con placas y nombres ficticios en la base temporal (conftest), nunca
la real. Ninguna prueba manda mensajes ni consulta portales externos.
"""

import pathlib
import time

import pytest

import camara
import carga_archivos
import database as db
import gestion_masiva
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"


@pytest.fixture(autouse=True)
def _nunca_la_base_real(request):
    """Toda prueba de este archivo que toque la base usa `cliente` (base
    temporal). Si alguna no lo hace, falla antes de escribir nada en
    MasterPlacas.db."""
    if "cliente" not in request.fixturenames:
        original = db.DB_PATH
        db.DB_PATH = pathlib.Path("Z:/prueba_sin_base/no_existe.db")
        yield
        db.DB_PATH = original
    else:
        yield

# Chat de WhatsApp real ANONIMIZADO (nombres, números y placas cambiados):
# horas, nombres, cédulas, "CANCELAR", guiones, placas pegadas, una moto y
# repetidas.
CHAT_WHATSAPP = """[2/12/26, 7:41 a. m.] Coordinador Norte: Buenos días, placas para hoy
[2/12/26, 7:42 a. m.] Coordinador Norte: ABC123 - CC 1020304050 - Pedro Pérez
DEF456, GHI789; JKL012
[2/12/26, 7:45 a. m.] Coordinadora Sur: KLM-345 y NOP678QRS901
[2/12/26, 7:46 a. m.] Coordinadora Sur: CANCELAR TUV234 cel 3001234567
[2/12/26, 7:50 a. m.] Coordinador Norte: moto WXY12Z
abc123 otra vez ABC-123
‎<Multimedia omitido>
"""


def _crear_admin(username):
    uid = db.crear_usuario(db.telegram_id_provisional(), f"Admin {username}", "Admin",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _operador(grado, username):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Oper Prueba", "Operador",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    db.establecer_grado_operativo(uid, grado)
    return db.obtener_usuario_por_id(uid)


def _login_web(cliente, username):
    r = cliente.post("/login", data={"username": username, "password": CLAVE}, follow_redirects=False)
    assert r.status_code == 303


def _cargar(admin, *placas):
    db.aplicar_carga_masiva([{"placa": p, "tipo_vehiculo": "carro"} for p in placas], admin["id"],
                            registrar_auditoria_individual=False)


def _esperar(cliente, operacion, job_id, timeout=5):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        datos = cliente.get(f"/gestion-masiva/{operacion}/progreso/{job_id}").json()
        if datos["estado"] in ("listo", "error"):
            return datos
        time.sleep(0.05)
    raise AssertionError("El trabajo no terminó a tiempo")


def _vehiculo(placa):
    return db.buscar_placa(placa)


def _logs(accion):
    with db.get_connection() as conn:
        return [dict(f) for f in conn.execute("SELECT * FROM logs_auditoria WHERE accion = ?", (accion,))]


# --- H1: lector con un chat de WhatsApp ------------------------------------

def test_lector_con_chat_de_whatsapp_cuenta_placas_motos_repetidas_y_omitidos():
    r = carga_archivos.extraer_placas(CHAT_WHATSAPP)
    carros, motos = carga_archivos.separar_motos(r["placas"])

    assert carros == ["ABC123", "DEF456", "GHI789", "JKL012", "KLM345", "NOP678", "QRS901", "TUV234"]
    assert motos == ["WXY12Z"]
    assert r["repetidas"] == 2  # "abc123" y "ABC-123": ABC123 cuenta una vez
    for omitido in ("CANCELAR", "COORDINADOR", "PEDRO", "1020304050", "3001234567", "CC", "MOTO"):
        assert omitido in r["omitidos"]
    for placa in carros + motos:
        assert placa not in r["omitidos"]


def test_lector_pegadas_y_guiones():
    r = carga_archivos.extraer_placas("XYZ789WQU456 ABC-123 aaa-111bbb222")
    assert r["placas"] == ["XYZ789", "WQU456", "ABC123", "AAA111", "BBB222"]
    assert r["repetidas"] == 0


def test_revisar_carga_por_web_separa_motos_y_solo_las_incluye_si_se_pide(cliente):
    admin = _crear_admin("admin.p21a")
    _login_web(cliente, "admin.p21a")

    r = cliente.post("/gestion-masiva/carga/revisar", data={"texto": CHAT_WHATSAPP}).json()
    assert r["ok"] and len(r["placas"]) == 8 and r["motos"] == ["WXY12Z"]
    assert r["total_a_cargar"] == 8 and "WXY12Z" not in r["a_cargar"]
    assert r["repetidas"] == 2 and r["total_omitidos"] > 0

    r = cliente.post("/gestion-masiva/carga/revisar", data={"texto": CHAT_WHATSAPP, "incluir_motos": "1"}).json()
    assert r["total_a_cargar"] == 9 and r["a_cargar"][-1] == "WXY12Z"


def test_carga_masiva_es_solo_para_admin(cliente):
    # Sin sesión de Admin no se puede ni revisar ni abrir la página.
    r = cliente.post("/gestion-masiva/carga/revisar", data={"texto": "ABC123"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    r = cliente.post("/gestion-masiva/carga/aplicar", data={"texto": "ABC123", "confirmar": "SI"},
                     follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    r = cliente.get("/vehiculos/carga-masiva", follow_redirects=False)
    assert r.status_code in (303, 401, 403)


# --- H3: conteos de la confirmación, grado y resultado ----------------------

def test_conteos_de_confirmacion(cliente):
    admin = _crear_admin("admin.p21b")
    _login_web(cliente, "admin.p21b")
    _cargar(admin, "AAA111", "BBB222", "CCC333")
    db.cambiar_estado_a_baja("CCC333", admin["id"])

    r = cliente.post("/gestion-masiva/carga/revisar",
                     data={"texto": "AAA111 BBB222 CCC333 DDD444 EEE555", "grado": "2", "detalle": "1"}).json()

    assert r["total_a_cargar"] == 5
    assert r["total_nuevas"] == 2
    assert r["total_ya_activas"] == 2
    assert r["total_de_baja"] == 1 and r["de_baja"][0]["placa"] == "CCC333"
    assert r["de_baja"][0]["dada_de_baja"] != "—"
    assert r["grado"] == 2
    # Las dos activas son nuevas (grado 1 por antigüedad): con Grado 2 cambiarían.
    assert r["total_con_otro_grado"] == 2


def test_cargar_con_grado_resultado_y_un_solo_log(cliente):
    admin = _crear_admin("admin.p21c")
    _login_web(cliente, "admin.p21c")
    _cargar(admin, "AAA111")

    r = cliente.post("/gestion-masiva/carga/aplicar",
                     data={"texto": CHAT_WHATSAPP + "\nAAA111", "grado": "3", "confirmar": "SI"}).json()
    assert r["ok"]
    fin = _esperar(cliente, "carga", r["job_id"])
    assert fin["estado"] == "listo", fin
    assert fin["resumen"] == {"nuevas": 8, "ya_existian": 1, "reactivadas": 0, "omitidas": 0,
                              "grado_actualizado": 0, "grado": 3, "grado_texto": "Grado 3"}

    nueva = _vehiculo("ABC123")
    assert nueva["estado"] == "activo" and nueva["grado_asignado"] == 3
    assert camara.grado_efectivo(nueva["fecha_ingreso"], nueva["grado_asignado"]) == 3
    assert _vehiculo("WXY12Z") is None  # moto sin "Incluir motos"
    assert _vehiculo("AAA111")["grado_asignado"] is None  # ya activa: no se toca sin el check

    logs = _logs("CARGA_MASIVA")
    assert len(logs) == 1
    assert "8 nuevas" in logs[0]["observaciones"] and "Grado 3" in logs[0]["observaciones"]
    assert not _logs("ALTA_PLACA")


def test_cargar_sin_confirmar_no_hace_nada(cliente):
    _crear_admin("admin.p21d")
    _login_web(cliente, "admin.p21d")
    r = cliente.post("/gestion-masiva/carga/aplicar", data={"texto": "ABC123"})
    assert r.status_code == 400
    assert _vehiculo("ABC123") is None


def test_actualizar_grado_de_activas_solo_con_el_check(cliente):
    admin = _crear_admin("admin.p21e")
    _cargar(admin, "AAA111", "BBB222")

    resumen = gestion_masiva.ejecutar_carga_masiva(["AAA111"], 2, admin["id"], actualizar_grado=False)
    assert resumen["grado_actualizado"] == 0 and _vehiculo("AAA111")["grado_asignado"] is None

    resumen = gestion_masiva.ejecutar_carga_masiva(["AAA111", "BBB222"], 2, admin["id"], actualizar_grado=True)
    assert resumen["grado_actualizado"] == 2
    assert _vehiculo("AAA111")["grado_asignado"] == 2
    assert len(_logs("CARGA_MASIVA")) == 2  # uno por carga, nunca uno por placa


def test_motos_se_cargan_como_moto_si_se_incluyen(cliente):
    admin = _crear_admin("admin.p21f")
    resumen = gestion_masiva.ejecutar_carga_masiva(["ABC123", "WXY12Z"], 1, admin["id"])
    assert resumen["nuevas"] == ["ABC123", "WXY12Z"]
    assert _vehiculo("WXY12Z")["tipo_vehiculo"] == "moto"
    assert _vehiculo("ABC123")["tipo_vehiculo"] == "carro"


# --- Grado asignado y NEXCAM -------------------------------------------------

def test_grado_asignado_llega_al_operador_de_ese_grado(cliente):
    admin = _crear_admin("admin.p21g")
    gestion_masiva.ejecutar_carga_masiva(["GGG333"], 3, admin["id"])
    gestion_masiva.ejecutar_carga_masiva(["UUU111"], 1, admin["id"])

    grado3 = _operador("Grado 3", "oper.g3")
    grado2 = _operador("Grado 2", "oper.g2")
    placas_g3 = {p["placa"] for p in nexcam_db.placas_activas_para_app(grado3)}
    placas_g2 = {p["placa"] for p in nexcam_db.placas_activas_para_app(grado2)}
    assert "GGG333" in placas_g3 and "UUU111" not in placas_g3
    assert "GGG333" in placas_g2 and "UUU111" not in placas_g2
    # Y en la sincronización incremental (actualizado_en = ahora).
    cambiadas = {p["placa"] for p in nexcam_db.placas_cambiadas_desde(1000, grado3)}
    assert "GGG333" in cambiadas and "UUU111" not in cambiadas
    assert nexcam_db.contar_placas_para_app(0, grado3) == len(placas_g3)


def test_grado_manual_manda_sobre_el_tiempo():
    # Prompt 21c reemplaza "el mayor entre asignado y antigüedad".
    viejo = "2020-01-01 00:00:00"
    assert camara.grado_efectivo(viejo, None) == 3
    assert camara.grado_efectivo(viejo, 1) == 1
    hoy = time.strftime("%Y-%m-%d %H:%M:%S")
    assert camara.grado_efectivo(hoy, None) == 1
    assert camara.grado_efectivo(hoy, 2) == 2
    assert camara.operador_puede_trabajar_placa("Grado 3", hoy, grado_asignado=3)
    assert not camara.operador_puede_trabajar_placa("Grado 3", hoy)


def test_migracion_grado_asignado_es_aditiva_e_idempotente(cliente):
    db.inicializar_db()
    db.inicializar_db()
    with db.get_connection() as conn:
        columnas = {f["name"] for f in conn.execute("PRAGMA table_info(vehiculos)")}
    assert "grado_asignado" in columnas


# --- H4: dadas de baja -------------------------------------------------------

def test_reactivar_conserva_fecha_original_y_omitir_las_deja_de_baja(cliente):
    admin = _crear_admin("admin.p21h")
    db.aplicar_carga_masiva([
        {"placa": "JSV131", "tipo_vehiculo": "carro", "fecha_ingreso_original": "2025-03-15 00:00:00"},
        {"placa": "KTW242", "tipo_vehiculo": "carro", "fecha_ingreso_original": "2025-04-20 00:00:00"},
    ], admin["id"], registrar_auditoria_individual=False)
    db.cambiar_estado_a_baja("JSV131", admin["id"])
    db.cambiar_estado_a_baja("KTW242", admin["id"])
    with db.get_connection() as conn:
        conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) "
                     "VALUES ('JSV131', 'RGM', '{}', '2026-11-20 10:00:00')")

    _login_web(cliente, "admin.p21h")
    detalle = cliente.post("/gestion-masiva/carga/revisar",
                           data={"texto": "JSV131 KTW242", "detalle": "1"}).json()
    assert [d["placa"] for d in detalle["de_baja"]] == ["JSV131", "KTW242"]
    assert all(d["dada_de_baja"] != "—" for d in detalle["de_baja"])
    # La baja misma no cuenta como fuente; el RGM sí, con fecha colombiana.
    assert detalle["de_baja"][0]["ultima_vista"] == "RGM del 20/11/2026"
    assert detalle["de_baja"][1]["ultima_vista"] == "Sin datos"

    # Confirmar JSV131, Omitir KTW242.
    r = cliente.post("/gestion-masiva/carga/aplicar",
                     data={"texto": "JSV131 KTW242", "confirmar": "SI", "reactivar": "JSV131"}).json()
    fin = _esperar(cliente, "carga", r["job_id"])
    assert fin["resumen"]["reactivadas"] == 1 and fin["resumen"]["omitidas"] == 1
    assert fin["resumen"]["nuevas"] == 0 and fin["resumen"]["ya_existian"] == 0

    jsv = _vehiculo("JSV131")
    assert jsv["estado"] == "activo" and jsv["fecha_baja"] is None
    assert jsv["fecha_ingreso"].startswith("2025-03-15")
    assert _vehiculo("KTW242")["estado"] == "baja"
    assert len(_logs("CARGA_MASIVA")) == 1


def test_aplicar_a_todas_reactiva_todas_las_restantes(cliente):
    """"Aplicar a todas las restantes" en la página manda la lista completa
    en `reactivar`: aquí se prueba que el servidor las reactiva todas."""
    admin = _crear_admin("admin.p21i")
    _cargar(admin, "AAA111", "BBB222", "CCC333")
    for p in ("AAA111", "BBB222", "CCC333"):
        db.cambiar_estado_a_baja(p, admin["id"])
    _login_web(cliente, "admin.p21i")
    r = cliente.post("/gestion-masiva/carga/aplicar",
                     data={"texto": "AAA111 BBB222 CCC333", "confirmar": "SI",
                           "reactivar": "AAA111\nBBB222\nCCC333"}).json()
    fin = _esperar(cliente, "carga", r["job_id"])
    assert fin["resumen"]["reactivadas"] == 3
    assert all(_vehiculo(p)["estado"] == "activo" for p in ("AAA111", "BBB222", "CCC333"))


def test_pagina_tiene_dialogo_de_baja_y_aplicar_a_todas(cliente):
    _crear_admin("admin.p21j")
    _login_web(cliente, "admin.p21j")
    html = cliente.get("/vehiculos/carga-masiva").text
    for texto in ("⬆ CARGAR", "🗑 BORRAR", "Grado de las placas", "Pegar texto de WhatsApp / Telegram / correo",
                  "Incluir motos", "ALISTAR", "CARGAR PLACAS", "¿Confirmar operación?", "SÍ, PROCEDER",
                  "Placa previamente dada de baja", "¿Volver a activarla?", "Aplicar a todas las restantes",
                  "Subir archivo", 'data-modo="cargar"'):
        assert texto in html, texto


# --- H5: BORRAR = baja ------------------------------------------------------

def test_modo_borrar_da_de_baja_sin_borrar_filas(cliente):
    admin = _crear_admin("admin.p21k")
    _cargar(admin, "AAA111", "BBB222")
    _login_web(cliente, "admin.p21k")
    assert 'data-modo="borrar"' in cliente.get("/gestion-masiva/baja").text

    r = cliente.post("/gestion-masiva/baja/aplicar", data={"texto": "AAA111\nZZZ999", "confirmar": "SI",
                                                             "motivo": "Cancelada por el banco"}).json()
    fin = _esperar(cliente, "baja", r["job_id"])
    assert fin["resumen"]["aplicadas"] == 1 and fin["resumen"]["no_existen"] == 1
    assert _vehiculo("AAA111")["estado"] == "baja"
    assert _vehiculo("BBB222")["estado"] == "activo"


# --- H6: archivo consolidado respeta la fecha de ingreso -----------------------

def test_archivo_consolidado_respeta_fecha_de_ingreso(cliente):
    _crear_admin("admin.p21l")
    _login_web(cliente, "admin.p21l")
    contenido = (
        "﻿Placa;Fecha ingreso;Banco;Deudor;Marca\n"
        "HHH111;01/06/2022;Banco Ficticio;Persona Ficticia;MAZDA\n"
        "III222;;;;\n"
    ).encode("utf-8")
    r = cliente.post("/gestion-masiva/carga/archivo",
                     files={"archivo": ("CARGAR_nuevas.csv", contenido, "text/csv")}).json()
    assert r["ok"] and r["placas"] == ["HHH111", "III222"]
    assert r["extras_token"] and r["total_con_fecha"] == 1

    a = cliente.post("/gestion-masiva/carga/aplicar",
                     data={"texto": "\n".join(r["placas"]), "confirmar": "SI",
                           "extras_token": r["extras_token"]}).json()
    fin = _esperar(cliente, "carga", a["job_id"])
    assert fin["resumen"]["nuevas"] == 2
    hhh = _vehiculo("HHH111")
    assert hhh["fecha_ingreso"].startswith("2022-06-01")
    assert hhh["banco"] == "Banco Ficticio" and hhh["marca"] == "MAZDA"
    assert _vehiculo("III222")["fecha_ingreso"][:4] != "2022"


def test_ruta_vieja_de_subir_archivo_sigue_funcionando(cliente):
    _crear_admin("admin.p21m")
    _login_web(cliente, "admin.p21m")
    contenido = "﻿Placa;Fecha ingreso\nJJJ111;15/03/2024\n".encode("utf-8")
    r = cliente.post("/vehiculos/carga-masiva/subir-archivo",
                     files={"archivo": ("CARGAR_nuevas.csv", contenido, "text/csv")}).json()
    job = r["job_id"]
    limite = time.monotonic() + 5
    while time.monotonic() < limite:
        d = cliente.get(f"/vehiculos/carga-masiva/progreso/{job}").json()
        if d["estado"] in ("listo", "error"):
            break
        time.sleep(0.05)
    assert _vehiculo("JJJ111")["fecha_ingreso"].startswith("2024-03-15")
