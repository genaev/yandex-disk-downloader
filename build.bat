@echo off
rem Build Windows distribution of YandexDownloader (requires Python 3.10+ from python.org).
rem Output:  dist\YandexDownloader\YandexDownloader.exe  (folder version)
rem          dist\YandexDownloader.exe                   (single-file version)
setlocal
cd /d "%~dp0"

where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")

if not exist .venv (
    %PY% -m venv .venv || goto :err
)
call .venv\Scripts\activate.bat || goto :err
python -m pip install --upgrade pip || goto :err
python -m pip install -r requirements.txt pyinstaller || goto :err

set ONEFILE=
pyinstaller --noconfirm YandexDownloader.spec || goto :err
set ONEFILE=1
pyinstaller --noconfirm --workpath build_onefile YandexDownloader.spec || goto :err

echo.
echo Done: dist\YandexDownloader\  and  dist\YandexDownloader.exe
pause
exit /b 0

:err
echo.
echo BUILD FAILED
pause
exit /b 1
