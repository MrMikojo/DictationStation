@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\installed" goto run
echo Setting up DictationStation. This happens once and takes a minute or two...
where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
if not exist ".venv\Scripts\python.exe" goto nopython
".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" || goto nopython
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || goto failed
echo ok> ".venv\installed"
:run
start "" ".venv\Scripts\pythonw.exe" dictationstation.py
exit /b 0
:nopython
echo.
echo DictationStation needs Python 3.10 or newer. Get it from https://www.python.org/downloads/
echo Then delete the .venv folder here, if there is one, and run this again.
pause
exit /b 1
:failed
echo.
echo The install didn't finish. Check your internet and run this again.
pause
exit /b 1
