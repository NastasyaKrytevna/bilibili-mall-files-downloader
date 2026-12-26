@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
where python >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  where py >nul 2>nul
  if not errorlevel 1 set "PY=py"
)
if not defined PY (
  echo 未找到 Python 3，请先安装 Python 3 后再运行。
  pause
  exit /b 1
)
%PY% -c "import qrcode, PIL" >nul 2>nul
if errorlevel 1 (
  echo 首次运行需要 qrcode 和 pillow，正在安装依赖...
  %PY% -m pip install qrcode pillow
  %PY% -c "import qrcode, PIL" >nul 2>nul
  if errorlevel 1 (
    echo 依赖安装失败，请手动执行： %PY% -m pip install qrcode pillow
    pause
    exit /b 1
  )
)
%PY% webdesk.py %*
if errorlevel 1 pause
