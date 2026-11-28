@echo off
rem ===================================================================
rem  Arma 3 Mod 汉化工具 启动器
rem  解释器优先级：A3CN_PYTHON > 项目内 .venv > 注册表/常见目录 > PATH
rem  用法：
rem    run.bat                 正常启动（无控制台）
rem    run.bat --debug         带控制台启动，看得到报错
rem    run.bat <模组目录>      启动并直接扫描该目录
rem ===================================================================
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
title Arma 3 Mod 汉化工具

set "CONSOLE=0"
if /i "%~1"=="--debug" (
    set "CONSOLE=1"
    shift
)
set "HASARGS=0"
if not "%~1"=="" set "HASARGS=1"

rem ---------- 1) 环境变量强制指定 ----------
set "PY="
if defined A3CN_PYTHON (
    if exist "%A3CN_PYTHON%" (
        call :try_py "%A3CN_PYTHON%"
        if not defined PY echo [提示] A3CN_PYTHON 指向的 Python 不可用（需 3.9+ 且带 tkinter），继续自动查找…
    ) else (
        echo [提示] A3CN_PYTHON 路径不存在：%A3CN_PYTHON%
    )
)

rem ---------- 2) 项目内虚拟环境 .venv（默认走这里） ----------
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%VENV_PY%" (
    call :try_py "%VENV_PY%"
    if not defined PY echo [提示] .venv 里的解释器不可用（可能被移动过或系统 Python 已卸载），
    if not defined PY echo        建议双击 setup_env.bat 重建虚拟环境。
)

rem ---------- 3) 注册表里的官方安装 ----------
if not defined PY call :from_registry HKCU
if not defined PY call :from_registry HKLM

rem ---------- 4) 常见安装目录 ----------
if not defined PY (
    for %%D in (
        "%LOCALAPPDATA%\Programs\Python\Python314"
        "%LOCALAPPDATA%\Programs\Python\Python313"
        "%LOCALAPPDATA%\Programs\Python\Python312"
        "%LOCALAPPDATA%\Programs\Python\Python311"
        "%LOCALAPPDATA%\Programs\Python\Python310"
        "%LOCALAPPDATA%\Programs\Python\Python39"
        "%ProgramFiles%\Python314"
        "%ProgramFiles%\Python313"
        "%ProgramFiles%\Python312"
        "%ProgramFiles%\Python311"
        "%ProgramFiles%\Python310"
        "C:\Python313"
        "C:\Python312"
        "C:\Python311"
    ) do (
        if not defined PY if exist "%%~D\python.exe" call :try_py "%%~D\python.exe"
    )
)

rem ---------- 5) PATH 里的 python ----------
if not defined PY (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY call :try_py "%%P"
    )
)
if not defined PY (
    for /f "delims=" %%P in ('where python3 2^>nul') do (
        if not defined PY call :try_py "%%P"
    )
)

if not defined PY goto :no_python

rem ---------- 选择带不带控制台 ----------
set "RUN=!PY!"
if "%CONSOLE%"=="0" if "%HASARGS%"=="0" (
    set "PYW=!PY:python.exe=pythonw.exe!"
    if exist "!PYW!" set "RUN=!PYW!"
)

if "%CONSOLE%"=="1" goto :run_console
if "%HASARGS%"=="1" goto :run_console

rem 无控制台启动：立刻返回，桌面只留程序窗口
start "" "!RUN!" app.py
exit /b 0

:run_console
"!RUN!" app.py %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [错误] 程序异常退出，代码 %RC%
    echo 日志：%APPDATA%\A3ModLocalizer\logs\app.log
    echo.
    pause
)
exit /b %RC%

rem ===================================================================
:try_py
rem 跳过 Microsoft Store 的 python 别名（会静默打开应用商店）
echo %~1 | findstr /i "\\WindowsApps\\" >nul && exit /b 0
rem 校验候选解释器：3.9+ 且带 tkinter
"%~1" -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0

:from_registry
for /f "tokens=2,*" %%A in ('reg query "%~1\Software\Python\PythonCore" /s /v InstallPath 2^>nul ^| findstr /i "InstallPath"') do (
    if not defined PY (
        set "CAND=%%B"
        if "!CAND:~-1!"=="\" set "CAND=!CAND:~0,-1!"
        if exist "!CAND!\python.exe" call :try_py "!CAND!\python.exe"
    )
)
exit /b 0

:no_python
echo.
echo   [x] 没有找到可用的 Python 3.9+（需要带 tkinter）
echo.
echo   解决办法（任选其一）：
echo     1. 双击 setup_env.bat，自动在项目目录建 .venv（推荐）
echo     2. 到 https://www.python.org/downloads/ 安装官方版，
echo        安装时勾选 "Add python.exe to PATH" 和 "tcl/tk and IDLE"
echo     3. 如果已装 Python，设置环境变量 A3CN_PYTHON 指向 python.exe
echo        例如：set A3CN_PYTHON=D:\Python311\python.exe
echo.
echo   当前 PATH 里的 python：
where python 2>nul
if errorlevel 1 echo     （无）
echo.
pause
exit /b 1
