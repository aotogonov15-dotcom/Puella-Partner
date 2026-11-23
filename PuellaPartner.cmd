@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Puella Partner: .venv\Scripts\python.exe was not found.
    echo See docs\text-first-guide.md for the Windows setup and launch guide.
    pause
    popd
    exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 -m app.normal %*
set "result=%errorlevel%"
if not "%result%"=="0" (
    echo Puella Partner stopped with exit code %result%.
    pause
)
popd
exit /b %result%
