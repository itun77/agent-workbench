@echo off
setlocal
where.exe py.exe >nul 2>nul
if not errorlevel 1 goto launcher
where.exe uv.exe >nul 2>nul
if not errorlevel 1 goto managed
python -B "%~dp0wb.py" %*
exit /b %errorlevel%
:launcher
py -3 -B "%~dp0wb.py" %*
exit /b %errorlevel%
:managed
set "WB_PYTHON="
for /f "delims=" %%I in ('uv --no-cache --offline python find --system --no-python-downloads ">=3.11"') do set "WB_PYTHON=%%I"
if not defined WB_PYTHON exit /b 1
"%WB_PYTHON%" -B "%~dp0wb.py" %*
exit /b %errorlevel%
