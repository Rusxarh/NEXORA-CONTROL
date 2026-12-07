"""
tests/test_seguridad_prompt11.py
Prompt 11 punto 2: NEXORA publicada en internet (Cloudflare Tunnel).
"Desde internet" se simula como lo hace el túnel: la conexión llega de
127.0.0.1 (cloudflared) con X-Forwarded-For / X-Forwarded-Proto /
Cf-Connecting-Ip. Nunca se toca Telegram real (bot con _llamar falso).
"""

import asyncio
import importlib
import json

import pytest

import database as db
import nexcam_api
import nexcam_db
import nexcam_telegram
import seguridad
import usuarios

CLAVE = "clave-segura-123"
IP_INTERNET = "181.50.1.2"
DESDE_INTERNET = {"X-Forwarded-For": IP_INTERNET, "X-Forwarded-Proto": "https", "Cf-Connecting-Ip": IP_INTERNET}


def _admin(username="admin.seg", telegram_id=None):
    uid = db.crear_usuario(telegram_id or db.telegram_id_provisional(), "Admin Seg", "Admin",
                           username=username, password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _login(cliente, username, password, headers=None):
    return cliente.post("/login", data={"username": username, "password": password, "siguiente": "/hoy"},
                        headers=headers or {}, follow_redirects=False)


# --------------------------------------------------------------------- básicos

def test_health_es_publica(cliente):
    r = cliente.get("/api/health", headers=DESDE_INTERNET)
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_docs_apagados_por_defecto_y_encendidos_solo_en_local(cliente, monkeypatch):
    for ruta in ("/docs", "/redoc", "/openapi.json"):
        assert cliente.get(ruta).status_code == 404

    import main

    monkeypatch.setenv("NEXORA_ENTORNO", "local")
    importlib.reload(main)
    from fastapi.testclient import TestClient

    assert TestClient(main.app).get("/openapi.json").status_code == 200
    monkeypatch.delenv("NEXORA_ENTORNO")
    importlib.reload(main)


def test_entorno_por_defecto_es_publico(monkeypatch):
    monkeypatch.delenv("NEXORA_ENTORNO", raising=False)
    assert seguridad.entorno() == "publico"
    monkeypatch.setenv("NEXORA_ENTORNO", "algo-raro")
    assert seguridad.entorno() == "publico"
    monkeypatch.setenv("NEXORA_ENTORNO", "LOCAL")
    assert seguridad.entorno() == "local"


def test_cargar_env_lee_el_archivo_sin_pisar_el_sistema(tmp_path, monkeypatch):
    ruta = tmp_path / ".env"
    ruta.write_text("# comentario\nNEXORA_URL_PUBLICA=https://ejemplo.test/\nNEXORA_PRUEBA_X='uno'\n", encoding="utf-8")
    monkeypatch.delenv("NEXORA_URL_PUBLICA", raising=False)
    monkeypatch.setenv("NEXORA_PRUEBA_X", "del-sistema")
    seguridad.cargar_env(ruta)
    assert seguridad.url_publica() == "https://ejemplo.test"
    import os

    assert os.environ["NEXORA_PRUEBA_X"] == "del-sistema"


def test_cabeceras_de_seguridad_y_hsts_solo_por_https(cliente):
    local = cliente.get("/login")
    assert local.headers["x-content-type-options"] == "nosniff"
    assert local.headers["x-frame-options"] == "DENY"
    assert local.headers["referrer-policy"] == "same-origin"
    assert "strict-transport-security" not in local.headers

    remoto = cliente.get("/login", headers=DESDE_INTERNET)
    assert remoto.headers["strict-transport-security"].startswith("max-age=")


# --------------------------------------------------------------------- cookie

def test_cookie_secure_por_https_y_normal_en_la_oficina(cliente):
    _admin()
    por_https = _login(cliente, "admin.seg", CLAVE, DESDE_INTERNET)
    assert por_https.status_code == 303
    cookie = por_https.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie

    en_oficina = _login(cliente, "admin.seg", CLAVE)
    assert "secure" not in en_oficina.headers["set-cookie"].lower()


# --------------------------------------------------------------------- límite de intentos

def test_cinco_fallos_bloquean_al_usuario_aunque_luego_acierte(cliente, monkeypatch):
    _admin()
    avisos = []
    monkeypatch.setattr(seguridad.limite_login, "al_bloquear", lambda u, ip: avisos.append((u, ip)))

    for _ in range(5):
        assert _login(cliente, "admin.seg", "mala", DESDE_INTERNET).status_code == 401
    bloqueado = _login(cliente, "admin.seg", CLAVE, DESDE_INTERNET)
    assert bloqueado.status_code == 429
    assert "15 minutos" in bloqueado.text
    assert "set-cookie" not in bloqueado.headers
    assert avisos == [("admin.seg", IP_INTERNET)]  # un solo aviso por bloqueo


def test_misma_ip_con_usuarios_distintos_tambien_se_bloquea(cliente, monkeypatch):
    _admin()
    monkeypatch.setattr(seguridad.limite_login, "al_bloquear", None)
    for i in range(5):
        _login(cliente, f"usuario{i}", "mala", DESDE_INTERNET)
    assert _login(cliente, "admin.seg", CLAVE, DESDE_INTERNET).status_code == 429
    # Desde la oficina (otra IP) el Admin sí entra.
    assert _login(cliente, "admin.seg", CLAVE).status_code == 303


def test_login_de_la_app_comparte_el_limite(cliente, monkeypatch):
    admin = _admin()
    monkeypatch.setattr(seguridad.limite_login, "al_bloquear", None)
    cliente.post("/api/device/register", json={"device_uuid": "tel-seg"})
    nexcam_db.autorizar_dispositivo("tel-seg")
    cuerpo = {"username": admin["username"], "password": "mala", "device_uuid": "tel-seg"}
    for _ in range(5):
        assert cliente.post("/api/auth/login", json=cuerpo, headers=DESDE_INTERNET).status_code == 401
    r = cliente.post("/api/auth/login", json={**cuerpo, "password": CLAVE}, headers=DESDE_INTERNET)
    assert r.status_code == 429
    assert r.json()["code"] == "TOO_MANY_ATTEMPTS"


def test_ventana_y_bloqueo_vencen_a_los_15_minutos():
    reloj = [1000.0]
    limite = seguridad.LimiteIntentos(reloj=lambda: reloj[0])
    for _ in range(4):
        limite.registrar_fallo("ana", "1.1.1.1")
    reloj[0] += 15 * 60 + 1  # los 4 fallos ya salieron de la ventana
    assert limite.registrar_fallo("ana", "1.1.1.1") is False
    for _ in range(4):
        limite.registrar_fallo("ana", "1.1.1.1")
    assert limite.segundos_bloqueado("ana", "9.9.9.9") > 0
    reloj[0] += 15 * 60 + 1
    assert limite.segundos_bloqueado("ana", "9.9.9.9") == 0


def test_acertar_limpia_los_fallos_del_usuario():
    limite = seguridad.LimiteIntentos()
    for _ in range(4):
        limite.registrar_fallo("ana", "1.1.1.1")
    limite.registrar_exito("ana", "1.1.1.1")
    assert limite.registrar_fallo("ana", "1.1.1.1") is False


@pytest.fixture()
def bot(tmp_path, monkeypatch, cliente):
    ruta_cfg = tmp_path / "telegram.json"
    ruta_cfg.write_text('{"token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabc12", "chats": [], "modo": "alertas", "silencio": false, "en_vivo": true}')
    b = nexcam_telegram.BotTelegram(ruta_cfg, log=lambda *a: None)
    b.llamadas = []

    def _llamar_falso(metodo, cuerpo):
        b.llamadas.append((metodo, cuerpo))
        return {"username": "bot_prueba"} if metodo == "getMe" else {"message_id": len(b.llamadas)}

    monkeypatch.setattr(b, "_llamar", _llamar_falso)
    return b


def test_aviso_de_bloqueo_llega_solo_a_los_admin_por_telegram(bot):
    _admin(username="admin.tele", telegram_id=777001)
    uid_oper = db.crear_usuario(777002, "Oper", "Operador", username="oper.tele",
                                password_hash=usuarios.hash_password(CLAVE))
    bot._vincular(777001, [bot.codigo], "Admin")
    bot._vincular(777002, [bot.codigo], "Oper")
    assert db.obtener_usuario_por_id(uid_oper)
    bot.llamadas.clear()

    bot._on_evento("seguridad.login_bloqueado", {"usuario": "gabriel", "ip": IP_INTERNET})
    enviados = [c for m, c in bot.llamadas if m == "sendMessage"]
    assert [c["chat_id"] for c in enviados] == [777001]
    assert "🔐" in enviados[0]["text"] and "gabriel" in enviados[0]["text"] and IP_INTERNET in enviados[0]["text"]


# --------------------------------------------------------------------- Consulta solo en la PC

def test_consulta_desde_internet_muestra_el_aviso(cliente):
    r = cliente.get("/consulta", headers=DESDE_INTERNET)
    assert r.status_code == 403
    assert seguridad.MENSAJE_SOLO_PC in r.text
    assert cliente.get("/consulta/autocompletar?q=A", headers=DESDE_INTERNET).status_code == 403

    trabajador = cliente.post("/rgm/trabajador/latido", headers=DESDE_INTERNET)
    assert trabajador.status_code == 403
    assert trabajador.json()["detail"] == seguridad.MENSAJE_SOLO_PC


def test_consulta_desde_la_pc_sigue_funcionando(cliente):
    _admin()
    _login(cliente, "admin.seg", CLAVE)
    assert cliente.get("/consulta").status_code == 200


def test_cabecera_de_cloudflare_nunca_es_local_aunque_la_ip_lo_parezca(cliente):
    r = cliente.get("/consulta", headers={"Cf-Connecting-Ip": "127.0.0.1"})
    assert r.status_code == 403


def test_red_de_la_oficina_es_local():
    class Pet:
        def __init__(self, host, headers=None):
            self.client = type("C", (), {"host": host})()
            self.headers = headers or {}

    assert seguridad.es_peticion_local(Pet("192.168.1.40"))
    assert seguridad.es_peticion_local(Pet("127.0.0.1"))
    assert not seguridad.es_peticion_local(Pet("181.50.1.2"))
    assert not seguridad.es_peticion_local(Pet("testclient"))


# --------------------------------------------------------------------- tamaño de subida

def test_cuerpo_demasiado_grande_es_413(cliente):
    r = cliente.post("/login", content=b"x" * (seguridad.LIMITE_GENERAL + 10),
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    assert "demasiado grande" in r.json()["message"]


def test_limites_por_ruta():
    assert seguridad.limite_para("/vehiculos/carga-masiva/subir-archivo") == 50 * seguridad.MB
    assert seguridad.limite_para("/api/detections/upload") > 2 * seguridad.LIMITE_FOTOS
    assert seguridad.limite_para("/login") == seguridad.LIMITE_GENERAL


# --------------------------------------------------------------------- /app/stream sin datos sensibles

def test_app_stream_no_lleva_resultados_de_rgm_ni_datos_extra():
    cola = asyncio.Queue(maxsize=10)
    nexcam_api._suscriptores_app.append(cola)
    try:
        nexcam_api.broadcast("rgm.resultado", {"placa": "GCT953", "resultado": {"deudor": "JUAN PEREZ"}})
        nexcam_api.broadcast("detection.hit", {"placa": "GCT953", "lat": 4.6, "lng": -74.1})
        assert cola.empty()

        nexcam_api.broadcast("device.revoked", {"device_uuid": "tel-1", "operador": "Ana"})
        mensaje = cola.get_nowait()
        assert mensaje.startswith("event: device.revoked")
        assert json.loads(mensaje.split("data: ", 1)[1]) == {"device_uuid": "tel-1"}
    finally:
        nexcam_api._suscriptores_app.remove(cola)
