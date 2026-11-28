@echo off
rem ===================================================================
rem  创建 / 修复项目内虚拟环境 .venv
rem  用法：双击即可。已存在且可用时只做校验，不会重复安装。
rem  重建时加参数 -y 可跳过确认。
rem ===================================================================
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
title 初始化虚拟环境

echo ===============================================================
echo   Arma 3 Mod 汉化工具 - 虚拟环境初始化
echo ===============================================================
echo.

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "FORCE=0"
if /i "%~1"=="-y" set "FORCE=1"
if /i "%~1"=="--yes" set "FORCE=1"

rem ---------- 已有环境：能用就直接收工 ----------
if exist "%VENV_PY%" (
    call :probe "%VENV_PY%"
    if defined PROBE_OK (
        call :report
        echo [OK] 虚拟环境已就绪，无需重复创建。
        goto :done
    )
    echo [提示] 现有 .venv 已损坏或缺少 tkinter（常见原因：拷贝到别的机器、
    echo        或系统里原来的 Python 被卸载）。
    if "%FORCE%"=="0" (
        set "ANS="
        set /p "ANS=删除并重建？(Y/n) "
        if /i "!ANS!"=="n" goto :cancel
    )
    echo 正在删除旧的 .venv …
    rmdir /s /q ".venv"
    if exist "%VENV_PY%" goto :fail_locked
)

rem ---------- 找一个能当宿主（母版）的 Python ----------
echo [1/3] 查找可用的 Python（需 3.9+ 且带 tkinter）…
set "HOST="

if defined A3CN_PYTHON if exist "%A3CN_PYTHON%" call :probe "%A3CN_PYTHON%"
if defined PROBE_OK if not defined HOST set "HOST=%A3CN_PYTHON%"

if not defined HOST call :from_registry HKCU
if not defined HOST call :from_registry HKLM

if not defined HOST (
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
        if not defined HOST if exist "%%~D\python.exe" (
            call :probe "%%~D\python.exe"
            if defined PROBE_OK set "HOST=%%~D\python.exe"
        )
    )
)

if not defined HOST (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined HOST call :probe "%%P"
        if defined PROBE_OK if not defined HOST set "HOST=%%P"
    )
)

if not defined HOST goto :no_python
echo         宿主：%HOST%

rem ---------- 创建 ----------
echo [2/3] 创建 .venv …
"%HOST%" -m venv ".venv"
if errorlevel 1 goto :fail_venv

rem ---------- 校验 ----------
echo [3/3] 校验 tkinter 与 Python 版本 …
call :probe "%VENV_PY%"
if not defined PROBE_OK goto :fail_verify
call :report

echo.
echo 本项目零第三方依赖（纯标准库），不需要 pip install。
echo 以后直接双击 run.bat 即可，它会自动优先使用 .venv。
goto :done

rem ===================================================================
:probe
rem %1 = python.exe 路径；能用则设 PROBE_OK=1
set "PROBE_OK="
"%~1" -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul
if not errorlevel 1 set "PROBE_OK=1"
exit /b 0

:report
echo         路径：%VENV_PY%
"%VENV_PY%" -c "import sys, tkinter; print('         Python', sys.version.split()[0], '/ Tk', tkinter.TkVersion)"
exit /b 0

:from_registry
for /f "tokens=2,*" %%A in ('reg query "%~1\Software\Python\PythonCore" /s /v InstallPath 2^>nul ^| findstr /i "InstallPath"') do (
    if not defined HOST (
        set "CAND=%%B"
        if "!CAND:~-1!"=="\" set "CAND=!CAND:~0,-1!"
        if exist "!CAND!\python.exe" (
            call :probe "!CAND!\python.exe"
            if defined PROBE_OK set "HOST=!CAND!\python.exe"
        )
    )
)
exit /b 0

:no_python
echo.
echo   [x] 没有找到可用的 Python 3.9+（必须带 tkinter）。
echo.
echo   请到 https://www.python.org/downloads/ 安装官方版，安装时勾选：
echo     - Add python.exe to PATH
echo     - tcl/tk and IDLE
echo   装完再双击本脚本。
echo.
pause
exit /b 1

:fail_venv
echo.
echo   [x] 创建 .venv 失败。
echo       若提示 ensurepip 相关错误，通常是宿主 Python 为精简版（embeddable），
echo       换官方安装版即可。
echo.
pause
exit /b 1

:fail_verify
echo.
echo   [x] .venv 已创建，但校验不通过（缺 tkinter）。
echo       原因多半是宿主 Python 安装时没勾 "tcl/tk and IDLE"。
echo.
pause
exit /b 1

:fail_locked
echo.
echo   [x] 旧 .venv 删不掉，可能有进程正在用它。
echo       关掉所有本程序的窗口（含后台的 pythonw.exe）后重试。
echo.
pause
exit /b 1

:cancel
echo 已取消，未做任何修改。
pause
exit /b 0

:done
echo.
pause
exit /b 0
