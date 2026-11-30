@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_EXE="

where py >nul 2>&1
if %errorlevel%==0 (
  py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
  if %errorlevel%==0 set "PY_EXE=py -3"
)

if not defined PY_EXE (
  where python >nul 2>&1
  if %errorlevel%==0 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
    if %errorlevel%==0 set "PY_EXE=python"
  )
)

if not defined PY_EXE (
  if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY_EXE=""%LOCALAPPDATA%\Programs\Python\Python312\python.exe"""
)
if not defined PY_EXE (
  if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY_EXE=""%LOCALAPPDATA%\Programs\Python\Python311\python.exe"""
)

if not defined PY_EXE (
  echo ================================================================
  echo [TraceTogether] 未检测到 Python 3.9+ 环境。
  echo 正在尝试通过系统自带 winget 自动为您安装 Python 3.12...
  echo ================================================================
  where winget >nul 2>&1
  if %errorlevel%==0 (
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
      set "PY_EXE=""%LOCALAPPDATA%\Programs\Python\Python312\python.exe"""
    )
  )
)

if not defined PY_EXE (
  echo.
  echo [提示] 自动安装未完成，请前往 https://www.python.org/downloads/ 下载安装 Python 3.12
  echo        （安装时请勾选 "Add python.exe to PATH"），安装后重新双击本脚本即可。
  pause
  exit /b 1
)

echo [TraceTogether] 正在打开本地初始配置页面，请在自动弹出的浏览器窗口中填写昵称与家庭组邮箱...
%PY_EXE% setup_gui.py
if %errorlevel% neq 0 (
  echo.
  echo [错误] 启动配置向导异常，请截图上方报错信息反馈。
  pause
)
