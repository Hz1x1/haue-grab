@echo off
setlocal
chcp 65001 >nul
set "PY="
python -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY if exist "%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PY=%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PY (
  echo 未找到 Python 3，请先安装 Python 并勾选 Add to PATH，或手动运行：python haue_grab.py --web
  pause
  exit /b 1
)
"%PY%" "%~dp0haue_grab.py" --web
if errorlevel 1 pause
