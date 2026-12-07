"""
tiempos.py
Prompt 11 punto 3: log TIEMPO_PAGINA (ruta y milisegundos) en la consola
de NEXORA, igual estilo que TIEMPO_BOTON/TIEMPO_TG del bot, para medir en
la PC real que ninguna página pase de 500 ms y /api/plates incremental de
200 ms. Solo GET de páginas HTML y /api/plates: no registra SSE (duran
horas), archivos estáticos ni los latidos de los teléfonos (ruido).
"""

import time

RUTAS_API_MEDIDAS = ("/api/plates",)


def _debe_medirse(metodo: str, ruta: str) -> bool:
    if metodo != "GET" or ruta.startswith("/static/") or ruta.startswith("/fotos/"):
        return False
    return True


class MiddlewareTiempos:
    def __init__(self, app, log=print):
        self.app = app
        self.log = log

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _debe_medirse(scope.get("method", ""), scope.get("path", "")):
            return await self.app(scope, receive, send)

        inicio = time.perf_counter()
        ruta = scope.get("path", "")
        estado = {"codigo": None, "medir": False}

        async def send_midiendo(mensaje):
            if mensaje["type"] == "http.response.start":
                estado["codigo"] = mensaje.get("status")
                tipo = dict(mensaje.get("headers", [])).get(b"content-type", b"")
                estado["medir"] = tipo.startswith(b"text/html") or ruta in RUTAS_API_MEDIDAS
            await send(mensaje)
            if mensaje["type"] == "http.response.body" and not mensaje.get("more_body") and estado["medir"]:
                ms = (time.perf_counter() - inicio) * 1000
                try:
                    detalle = " since" if ruta in RUTAS_API_MEDIDAS and b"since=" in scope.get("query_string", b"") else ""
                    self.log(f"TIEMPO_PAGINA ruta={ruta}{detalle} ms={ms:.0f} estado={estado['codigo']}")
                except Exception:
                    pass

        await self.app(scope, receive, send_midiendo)
