# Acceso a NEXORA desde internet

NEXORA corre en la PC de la oficina. Desde cualquier red se entra por
**https://panel.nexoracontroll.com**, que llega a la PC por un túnel de Cloudflare.

## Cómo está armado

- En la PC hay un servicio de Windows llamado **"Cloudflared agent"**. Arranca solo
  cuando se prende la PC y manda `panel.nexoracontroll.com` a `http://localhost:8000`,
  que es NEXORA.
- El túnel se maneja en el panel de Cloudflare (Zero Trust → Networks → Tunnels).
  Su llave está en `C:\ProgramData\cloudflared\token`. Nunca la copies a git ni a un chat.
- La configuración de NEXORA está en `NEXORA-CONTROL\.env` (no va a git):
  - `NEXORA_ENTORNO=publico`: así debe quedar siempre que el túnel esté prendido.
  - `NEXORA_URL_PUBLICA=https://panel.nexoracontroll.com`

## Entrar desde el teléfono

1. Abre **https://panel.nexoracontroll.com** en el navegador del teléfono.
2. Entra con tu usuario de Admin. Los Operadores no entran a la web; usan Telegram y la app.
3. La app NEXCAM ya usa esa misma dirección (`EXPO_PUBLIC_API_URL` en `app/.env`).

**Consulta** (la página que atiende el RGM con el Connector de Brave) solo funciona
en la PC o en el Wi-Fi de la oficina. Desde fuera aparece el aviso
"Consulta solo se atiende en la PC de la oficina".

## Si la PC se apaga

No funciona nada por fuera: ni la web, ni la sincronización de la app, ni el bot
de Telegram. La app sigue alertando con las placas que ya tiene guardadas. Al prender
la PC, el túnel arranca solo; NEXORA hay que encenderla con `iniciar-nexora.bat`.

## Protecciones activas (modo "publico")

- La cookie de sesión solo viaja por HTTPS cuando entras por el túnel.
- 5 contraseñas malas en 15 minutos (por usuario o por conexión) bloquean 15
  minutos, y llega un aviso 🔐 por Telegram a los Admin. Cuenta la web y la app.
- `/docs`, `/redoc` y `/openapi.json` están apagados.
- Cabeceras de seguridad (HSTS por HTTPS, sin incrustar la página en otras webs).
- Tamaño máximo de subida: fotos 5 MB, PDF 20 MB, archivos de carga 50 MB, el resto 2 MB.
- `/app/stream` solo lleva los avisos mínimos de la app (autorizado/revocado/lista
  actualizada); los resultados de RGM y Judicial solo van por `/rgm/stream`, con sesión de Admin.

## Rutas que se pueden abrir sin sesión

| Ruta | Por qué |
|---|---|
| `/login` (GET y POST), `/logout` | Entrar y salir |
| `/api/health` | Comprobar que el túnel llega (no devuelve datos) |
| `/api/device/register`, `/api/device/status` | La app registra el teléfono y pregunta si ya lo autorizaron |
| `/api/auth/login` | Login de la app (con el mismo límite de intentos) |
| `/api/*` restantes | Piden el token de la app + teléfono autorizado (Bearer + X-Device-UUID) |
| `/app/nexcam.apk` | Descarga de la app, solo con el enlace temporal `?k=` |
| `/app/stream` | Avisos mínimos de la app, sin datos de placas ni personas |
| `/static/*` | Estilos y scripts de la página |
| `/dashboard` | Solo redirige a `/hoy`, que pide sesión |

Todo lo demás pide sesión de Admin.

## Cortar el acceso desde internet

- **Rápido:** en la PC, abre "Servicios" de Windows, busca "Cloudflared agent" y dale
  **Detener**. Para que no vuelva a arrancar con la PC, ponlo en inicio **Manual**.
- **Definitivo:** en el panel de Cloudflare (Zero Trust → Networks → Tunnels), borra
  el túnel o el nombre `panel.nexoracontroll.com`.
- En la oficina NEXORA sigue funcionando igual por `http://localhost:8000`.
