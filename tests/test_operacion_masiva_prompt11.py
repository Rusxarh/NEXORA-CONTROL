"""
tests/test_operacion_masiva_prompt11.py
Prompt 11 punto 4 (Prompt 10 punto 0): Baja masiva y Reactivación masiva.
Todo con placas ficticias en una base temporal (conftest), nunca la real.
"""

import time
from datetime import datetime, timedelta

import carga_archivos
import database as db
import gestion_masiva
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"


def _crear_admin(username):
    uid = db.crear_usuario(db.telegram_id_provisional(), f"Admin {username}", "Admin",
                            username=username, password_hash=usuarios.hash_password(CLAVE))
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


def _contar_filas():
    with db.get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM vehiculos").fetchone()[0]


# --- Extracción de placas (caja inteligente) --------------------------------

def test_extraer_placas_acepta_cualquier_formato_y_muestra_omitidos():
    texto = (
        "ABC123\n"
        "def456, GHI789; JKL012 mno345\n"
        "XYZ789WQU456\n"
        "abc-123\n"                       # repetida (con guion) cuenta una vez
        "[3/12/26, 10:15] Gabriel: borrar PQR67A\n"  # moto dentro de un chat de WhatsApp
        "HOLA 12345 AB12\n"
    )
    r = carga_archivos.extraer_placas(texto)
    assert r["placas"] == ["ABC123", "DEF456", "GHI789", "JKL012", "MNO345", "XYZ789", "WQU456", "PQR67A"]
    for omitido in ("GABRIEL", "BORRAR", "HOLA", "12345", "AB12"):
        assert omitido in r["omitidos"]
    assert "ABC123" not in r["omitidos"]


def test_extraer_placas_de_archivo_real_de_cancelaciones_formato_txt():
    # Mismo formato que BORRAR_canceladas.txt: una placa por línea, CRLF.
    contenido = b"ERL598\r\nFYW371\r\nGAV300\r\n"
    r = carga_archivos.extraer_placas_de_archivo("BORRAR_canceladas.txt", contenido)
    assert r["placas"] == ["ERL598", "FYW371", "GAV300"]
    assert r["omitidos"] == []


def test_extraer_placas_de_csv_lee_solo_la_columna_placa():
    contenido = "Placa;Banco;Documento\nAAA111;BBB222 BANCO;CCC333\n".encode("utf-8")
    r = carga_archivos.extraer_placas_de_archivo("lista.csv", contenido)
    assert r["placas"] == ["AAA111"]


def test_extraer_placas_de_csv_sin_encabezado_incluye_la_primera_fila():
    r = carga_archivos.extraer_placas_de_archivo("lista.csv", b"AAA111\nBBB222\n")
    assert r["placas"] == ["AAA111", "BBB222"]


# --- Base de datos -----------------------------------------------------------

def test_baja_masiva_no_borra_filas_y_pone_fecha_baja_y_actualizado_en(cliente):
    admin = _crear_admin("admin.bm1")
    _cargar(admin, "AAA111", "BBB222", "CCC333")
    filas_antes = _contar_filas()

    resumen = gestion_masiva.ejecutar_operacion_masiva(["AAA111", "BBB222", "ZZZ999"], "baja", admin["id"])

    assert resumen["aplicables"] == ["AAA111", "BBB222"]
    assert resumen["no_existen"] == ["ZZZ999"]
    assert _contar_filas() == filas_antes
    for placa in ("AAA111", "BBB222"):
        v = db.buscar_placa(placa)
        assert v["estado"] == "baja"
        assert v["fecha_baja"]
        assert v["actualizado_en"]
    assert db.buscar_placa("CCC333")["estado"] == "activo"


def test_baja_masiva_no_cambia_la_fecha_de_una_placa_ya_dada_de_baja(cliente):
    admin = _crear_admin("admin.bm2")
    _cargar(admin, "AAA111")
    with db.get_connection() as conn:
        conn.execute("UPDATE vehiculos SET estado='baja', fecha_baja='2025-01-01 08:00:00' WHERE placa='AAA111'")

    resumen = gestion_masiva.ejecutar_operacion_masiva(["AAA111"], "baja", admin["id"])

    assert resumen["aplicables"] == []
    assert resumen["ya_estaban"] == ["AAA111"]
    assert db.buscar_placa("AAA111")["fecha_baja"] == "2025-01-01 08:00:00"


def test_reactivacion_masiva_solo_toca_las_dadas_de_baja(cliente):
    admin = _crear_admin("admin.rm1")
    _cargar(admin, "AAA111", "BBB222")
    db.cambiar_estado_a_baja("AAA111", admin["id"])
    fecha_ingreso = db.buscar_placa("AAA111")["fecha_ingreso"]
    actualizado_activa = db.buscar_placa("BBB222")["actualizado_en"]

    resumen = gestion_masiva.ejecutar_operacion_masiva(["AAA111", "BBB222"], "reactivacion", admin["id"])

    assert resumen["aplicables"] == ["AAA111"]
    assert resumen["ya_estaban"] == ["BBB222"]
    v = db.buscar_placa("AAA111")
    assert v["estado"] == "activo"
    assert v["fecha_baja"] is None
    assert v["fecha_ingreso"] == fecha_ingreso
    assert db.buscar_placa("BBB222")["actualizado_en"] == actualizado_activa


def test_operacion_masiva_deja_un_solo_registro_de_auditoria_y_copia_de_la_base(cliente):
    admin = _crear_admin("admin.bm3")
    placas = [f"AAA{i:03d}" for i in range(1200)]  # más de un lote
    _cargar(admin, *placas)
    logs_antes = len(db.listar_logs(usuario_id=admin["id"], limite=10000))

    resumen = gestion_masiva.ejecutar_operacion_masiva(placas, "baja", admin["id"])

    assert len(resumen["aplicables"]) == 1200
    logs = db.listar_logs(usuario_id=admin["id"], limite=10000)
    assert len(logs) == logs_antes + 1
    assert logs[0]["accion"] == "BAJA_MASIVA"
    assert "1200 dadas de baja" in logs[0]["observaciones"]
    copias = list(db.carpeta_respaldos().glob(f"{db.DB_PATH.stem}.antes-baja-masiva-*.bak"))
    assert len(copias) == 1


def test_placas_dadas_de_baja_y_reactivadas_entran_a_la_sincronizacion_de_la_app(cliente):
    admin = _crear_admin("admin.bm4")
    _cargar(admin, "AAA111", "BBB222")
    since_ms = int((datetime.now() - timedelta(seconds=1)).timestamp() * 1000)

    gestion_masiva.ejecutar_operacion_masiva(["AAA111"], "baja", admin["id"])
    cambiadas = {p["placa"]: p for p in nexcam_db.placas_cambiadas_desde(since_ms, admin)}
    assert "AAA111" in cambiadas
    assert cambiadas["AAA111"]["activo"] is False

    gestion_masiva.ejecutar_operacion_masiva(["AAA111"], "reactivacion", admin["id"])
    cambiadas = {p["placa"]: p for p in nexcam_db.placas_cambiadas_desde(since_ms, admin)}
    assert cambiadas["AAA111"]["activo"] is True


# --- Rutas web ---------------------------------------------------------------

def test_paginas_de_baja_y_reactivacion_abren_con_pestanas_activas(cliente):
    _crear_admin("admin.web1")
    _login_web(cliente, "admin.web1")
    # Prompt 21: la Baja masiva es el modo BORRAR de la pantalla única de
    # carga (la pestaña "Cargar / borrar placas" apunta a /vehiculos/carga-masiva).
    for ruta, texto in (("/gestion-masiva/baja", 'data-modo="borrar"'), ("/gestion-masiva/reactivacion", "Reactivación masiva")):
        r = cliente.get(ruta)
        assert r.status_code == 200
        assert texto in r.text
        assert 'href="/vehiculos/carga-masiva"' in r.text
        assert 'href="/gestion-masiva/reactivacion"' in r.text
        assert "Próximamente" not in r.text


def test_revisar_cuenta_lo_que_cambiaria_sin_tocar_nada(cliente):
    admin = _crear_admin("admin.web2")
    _login_web(cliente, "admin.web2")
    _cargar(admin, "AAA111", "BBB222")
    db.cambiar_estado_a_baja("BBB222", admin["id"])

    r = cliente.post("/gestion-masiva/baja/revisar", data={"texto": "AAA111 BBB222 ZZZ999 hola"}).json()

    assert r["placas"] == ["AAA111", "BBB222", "ZZZ999"]
    assert r["total_aplicables"] == 1 and r["aplicables"] == ["AAA111"]
    assert r["total_ya_estaban"] == 1
    assert r["total_no_existen"] == 1
    assert r["omitidos"] == ["HOLA"]
    assert db.buscar_placa("AAA111")["estado"] == "activo"


def test_aplicar_sin_confirmacion_no_hace_nada(cliente):
    admin = _crear_admin("admin.web3")
    _login_web(cliente, "admin.web3")
    _cargar(admin, "AAA111")

    r = cliente.post("/gestion-masiva/baja/aplicar", data={"texto": "AAA111"})

    assert r.status_code == 400
    assert db.buscar_placa("AAA111")["estado"] == "activo"


def test_aplicar_con_confirmacion_y_barra_de_avance(cliente):
    admin = _crear_admin("admin.web4")
    _login_web(cliente, "admin.web4")
    _cargar(admin, "AAA111", "BBB222")

    r = cliente.post("/gestion-masiva/baja/aplicar", data={"texto": "AAA111\nBBB222", "confirmar": "SI",
                                                             "motivo": "Pagó / Al día"})
    trabajo = _esperar(cliente, "baja", r.json()["job_id"])

    assert trabajo["estado"] == "listo"
    assert trabajo["total"] == 2 and trabajo["procesadas"] == 2
    assert trabajo["resumen"] == {"aplicadas": 2, "ya_estaban": 0, "no_existen": 0}
    assert db.buscar_placa("BBB222")["estado"] == "baja"


def test_subir_archivo_devuelve_las_placas_para_la_caja(cliente):
    admin = _crear_admin("admin.web5")
    _login_web(cliente, "admin.web5")
    _cargar(admin, "ERL598")

    r = cliente.post("/gestion-masiva/baja/archivo",
                     files={"archivo": ("BORRAR_canceladas.txt", b"ERL598\r\nFYW371\r\n", "text/plain")}).json()

    assert r["placas"] == ["ERL598", "FYW371"]
    assert r["total_aplicables"] == 1
    assert db.buscar_placa("ERL598")["estado"] == "activo"  # subir no aplica nada


def test_subir_archivo_con_formato_no_reconocido(cliente):
    _crear_admin("admin.web6")
    _login_web(cliente, "admin.web6")
    r = cliente.post("/gestion-masiva/baja/archivo", files={"archivo": ("lista.pdf", b"%PDF", "application/pdf")})
    assert r.status_code == 400


def test_operador_no_puede_dar_de_baja(cliente):
    admin = _crear_admin("admin.web7")
    _cargar(admin, "AAA111")
    db.crear_usuario(db.telegram_id_provisional(), "Operador Prueba", "Operador",
                     username="operador.bm", password_hash=usuarios.hash_password(CLAVE))
    cliente.post("/login", data={"username": "operador.bm", "password": CLAVE}, follow_redirects=False)

    r = cliente.post("/gestion-masiva/baja/aplicar", data={"texto": "AAA111", "confirmar": "SI", "motivo": "Duplicada"},
                     follow_redirects=False)

    assert r.status_code in (302, 303, 401, 403)
    assert db.buscar_placa("AAA111")["estado"] == "activo"


def test_operacion_desconocida_responde_404(cliente):
    _crear_admin("admin.web8")
    _login_web(cliente, "admin.web8")
    assert cliente.post("/gestion-masiva/borrar/revisar", data={"texto": "AAA111"}).status_code == 404
