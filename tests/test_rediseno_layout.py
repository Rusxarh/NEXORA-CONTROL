"""
tests/test_rediseno_layout.py
Rediseño del layout (management dashboard "Asfalto y placa"): menú lateral
con grupos, píldora animada, topbar con buscador de placa, campana y
cuenta, estado de NEXCAM e Inicio. Base de prueba (nunca MasterPlacas.db).
"""

from datetime import datetime

import database as db
import nexcam_db
import templates as plantillas
import usuarios

CLAVE = "clave-de-prueba-123"


def _crear(nombre, username, rol="Admin"):
    uid = db.crear_usuario(db.telegram_id_provisional(), nombre, rol,
                            username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _login(cliente, username):
    r = cliente.post("/login", data={"username": username, "password": CLAVE}, follow_redirects=False)
    assert r.status_code == 303


def test_admin_ve_menu_completo_topbar_y_estado_nexcam(cliente):
    _crear("Admin Layout", "admin.layout")
    _login(cliente, "admin.layout")
    r = cliente.get("/hoy")
    assert r.status_code == 200
    html = r.text
    # Grupos y rutas existentes; nada inventado.
    for texto in ("Operación", "Sistema", 'href="/hoy"', 'href="/consulta"', 'href="/gestion-masiva"',
                  'href="/nexcam"', 'href="/usuarios"', 'href="/auditoria"'):
        assert texto in html
    assert "Oficios" not in html and "Configuración" not in html
    # Píldora animada y el ítem activo marcado.
    assert "data-slide-pill" in html and 'class="nx-pill"' in html
    assert 'data-nav="hoy"' in html and 'aria-current="page"' in html
    assert "/static/js/motion.js" in html and "/static/css/nexora-ui.css" in html
    # Topbar: buscador que lleva a Consulta, Ctrl+K, subir placas, campana, cuenta.
    assert 'action="/consulta"' in html and 'name="q"' in html and "Ctrl K" in html
    assert 'href="/vehiculos/carga-masiva"' in html and "Subir placas" in html
    assert 'data-pop="pop-avisos"' in html and "Admin Layout" in html
    assert "NEXCAM fuera de línea" in html  # sin teléfonos en línea
    assert "Cerrar sesión" in html


def test_operador_no_ve_secciones_de_admin(cliente):
    # La web no deja entrar a un Operador (403 en /login), pero el layout no
    # debe mostrarle nada de Admin si algún día entra: se pinta la plantilla directa.
    oper = _crear("Oper Layout", "oper.layout", rol="Operador")
    html = plantillas.templates.env.from_string('{% extends "base.html" %}').render(
        usuario_actual=oper, ruta_activa="consulta"
    )
    assert 'href="/consulta"' in html
    for oculto in ('href="/nexcam"', 'href="/usuarios"', 'href="/auditoria"', "Subir placas", "NEXCAM fuera de línea"):
        assert oculto not in html
    assert "Oper Layout" in html and "Operador" in html


def test_contadores_y_campana_con_coincidencia_de_hoy(cliente):
    admin = _crear("Admin Contador", "admin.contador")
    db.insertar_placa("JKL321", "carro", admin["id"], "Motivo campana")
    sesion = {"usuario_id": admin["id"], "nombre": "Admin Contador", "device_uuid": "tel-campana"}
    nexcam_db.registrar_avistamiento(
        sesion, "JKL321", "JKL321", "exact", 0.97, None, None, "prueba",
        None, None, int(datetime.now().timestamp() * 1000), None, None,
    )
    datos = plantillas.nx_lateral()
    assert datos["ok"] and datos["coincidencias_hoy"] == 1
    assert datos["ultima_lectura"] and datos["avisos"][0]["placa"] == "JKL321"

    _login(cliente, "admin.contador")
    html = cliente.get("/consulta").text
    assert 'class="nx-contador es-alerta"' in html  # contador junto a Inicio
    assert "Motivo campana" in html                 # aviso en la campana
    assert 'data-nav="consulta"' in html


def test_nx_lateral_nunca_tumba_la_pagina(monkeypatch):
    def falla():
        raise RuntimeError("base no disponible")
    monkeypatch.setattr(nexcam_db, "resumen_avistamientos_hoy", falla)
    datos = plantillas.nx_lateral()
    assert datos["ok"] is False and datos["coincidencias_hoy"] == 0 and datos["avisos"] == []


def test_nx_hoy_en_espanol():
    texto = plantillas.nx_hoy()
    assert any(d in texto for d in ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"))
    assert " de " in texto


def test_archivos_nuevos_se_sirven(cliente):
    css = cliente.get("/static/css/nexora-ui.css")
    js = cliente.get("/static/js/motion.js")
    assert css.status_code == 200 and "#0f0f10" in css.text and "#f5c518" in css.text
    assert js.status_code == 200 and "slidePill" in js.text


def test_todas_las_paginas_del_menu_responden(cliente):
    _crear("Admin Paginas", "admin.paginas")
    _login(cliente, "admin.paginas")
    for ruta in ("/hoy", "/", "/consulta", "/gestion-masiva", "/nexcam", "/usuarios", "/auditoria", "/vehiculos/carga-masiva"):
        r = cliente.get(ruta)
        assert r.status_code == 200, ruta
        assert "nx-sidebar" in r.text, ruta
