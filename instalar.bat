@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 1/2 Instalando lo que necesita el bot (Python) ===
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
echo.
echo === 2/2 Descargando la IA local (Ollama) ===
for /f "tokens=2 delims==" %%M in ('findstr /b "OLLAMA_MODELO=" config.env') do set MODELO=%%M
if "%MODELO%"=="" set MODELO=gemma4:e4b
where ollama >nul 2>nul
if errorlevel 1 (
  echo No encontre Ollama. Instalalo desde https://ollama.com/download y volve a ejecutar este archivo.
) else (
  echo Bajando %MODELO% ... ^(una sola vez, varios GB^)
  ollama pull %MODELO%
)
echo.
echo Listo. Ahora completa config.env (mira LEEME.txt) y despues ejecuta iniciar.bat
pause
