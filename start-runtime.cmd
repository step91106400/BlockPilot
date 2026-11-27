@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "venv_python=%~dp0.venv\Scripts\python.exe"
if not exist "%venv_python%" (
    call :create_env || exit /b 1
)
"%venv_python%" -c "import sys; sys.exit(sys.version_info < (3, 12))" || goto :need_python
"%venv_python%" -m pip install --disable-pip-version-check --quiet -r "runtime\requirements.txt" || exit /b 1
cd runtime || exit /b 1
"%venv_python%" -m blockpilot serve %*
exit /b %errorlevel%

:create_env
set "launcher=py -3"
where py >nul 2>&1 || set "launcher=python"
%launcher% -c "import sys; sys.exit(sys.version_info < (3, 12))" || goto :need_python
%launcher% -m venv ".venv"
exit /b %errorlevel%

:need_python
echo BlockPilot requires Python 3.12 or newer. Install 64-bit Python and create .venv with that interpreter. 1>&2
exit /b 1
