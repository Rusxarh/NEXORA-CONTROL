@echo off
REM ==========================================================================
REM  NEXORA - Etiquetar placas con Label Studio (local, sin internet despues
REM  de instalarlo, sin cuentas). Doble clic y listo.
REM
REM  - La primera vez instala Label Studio en un entorno APARTE:
REM      Documents\NEXORA\entrenamiento\.venv-labelstudio
REM    (no toca el Python de NEXORA). Tarda unos minutos.
REM  - Abre Label Studio en http://localhost:8080 (nunca el 8000 de NEXORA).
REM  - Crea el proyecto del lote mas reciente con las pre-marcas, si no existe.
REM  - Usuario y clave quedan en .labelstudio-acceso.txt (solo en este PC).
REM ==========================================================================
setlocal EnableExtensions
chcp 65001 >nul
set "RAIZ=%~dp0"
if "%RAIZ:~-1%"=="\" set "RAIZ=%RAIZ:~0,-1%"
set "VENV=%RAIZ%\.venv-labelstudio"
set "PY=%VENV%\Scripts\python.exe"
set "ACCESO=%RAIZ%\.labelstudio-acceso.txt"

if exist "%VENV%\Scripts\label-studio.exe" goto instalado
echo Instalando Label Studio por primera vez (unos minutos, baja ~400 MB)...
REM Label Studio necesita Python 3.12 (con 3.14 pide compilar). Se usa "uv"
REM para bajar un Python 3.12 propio, todo dentro de esta carpeta:
REM   .venv-uv (la herramienta), .python-uv (el Python 3.12), .cache-uv (descargas)
set "UV=%RAIZ%\.venv-uv\Scripts\uv.exe"
set "UV_PYTHON_INSTALL_DIR=%RAIZ%\.python-uv"
set "UV_CACHE_DIR=%RAIZ%\.cache-uv"
if exist "%UV%" goto hay_uv
set "BASE=python"
py -3 -c "import sys" >nul 2>&1 && set "BASE=py -3"
%BASE% -m venv "%RAIZ%\.venv-uv"
if errorlevel 1 goto sinpython
"%RAIZ%\.venv-uv\Scripts\python.exe" -m pip install uv
if errorlevel 1 goto fallo_instalar
:hay_uv
if not exist "%PY%" "%UV%" venv --python 3.12 "%VENV%"
if errorlevel 1 goto fallo_instalar
REM sentry-sdk 3 no funciona con Label Studio 1.23 (no arranca): se fija la 2.
"%UV%" pip install --python "%PY%" label-studio "sentry-sdk<3"
if errorlevel 1 goto fallo_instalar

:instalado
if not exist "%ACCESO%" (
  "%PY%" -c "import secrets;print('nexora@local.label');print(secrets.token_urlsafe(12));print(secrets.token_hex(20))" > "%ACCESO%"
)
set "USUARIO="
set "CLAVE="
set "TOKEN="
for /f "usebackq tokens=* delims=" %%L in ("%ACCESO%") do (
  if not defined USUARIO (set "USUARIO=%%L") else if not defined CLAVE (set "CLAVE=%%L") else if not defined TOKEN (set "TOKEN=%%L")
)

set "LABEL_STUDIO_LOCAL_FILES_SERVING_ENABLED=true"
set "LABEL_STUDIO_LOCAL_FILES_DOCUMENT_ROOT=%RAIZ%"
set "LABEL_STUDIO_BASE_DATA_DIR=%RAIZ%\.labelstudio-datos"

echo Abriendo Label Studio en http://localhost:8080 ...
REM iniciar_label_studio.py apaga el envio de errores y estadisticas a internet.
start "Label Studio (no cerrar mientras etiquetas)" "%PY%" "%RAIZ%\iniciar_label_studio.py" start --port 8080 --no-browser --username "%USUARIO%" --password "%CLAVE%" --user-token "%TOKEN%" --enable-legacy-api-token

"%PY%" "%RAIZ%\importar_label_studio.py" --raiz "%RAIZ%" --token "%TOKEN%" %*
start "" http://localhost:8080
echo.
echo Usuario: %USUARIO%
echo Clave:   %CLAVE%
echo (tambien quedan en %ACCESO%)
echo.
echo Para cerrar Label Studio, cierra la ventana "Label Studio (no cerrar mientras etiquetas)".
pause
exit /b 0

:sinpython
echo No se encontro Python. Instala Python 3.12 (gratis) desde https://www.python.org/downloads/
echo o con:  winget install Python.Python.3.12   y vuelve a abrir este archivo.
pause
exit /b 1

:fallo_instalar
echo No se pudo instalar Label Studio. Revisa que haya internet y vuelve a
echo abrir este archivo (sigue donde quedo). Si insiste, borra la carpeta
echo "%VENV%" y prueba otra vez.
pause
exit /b 1
