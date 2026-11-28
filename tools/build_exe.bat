@echo off
rem ===================================================================
rem  打包成独立 exe（运行时不需要 Python）
rem  产物默认输出到「项目文件夹外面」的 A3ModLocalizer-releases\
rem  仓库里只留源码和本脚本，不含任何 exe / zip。
rem  可用环境变量 A3CN_DIST_PATH 改输出位置。
rem ===================================================================
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0.."
title 打包 exe

rem 输出目录：默认在项目文件夹的父目录下，绝不在项目内生成 exe
set "OUT=%A3CN_DIST_PATH%"
if not defined OUT set "OUT=%~dp0..\..\A3ModLocalizer-releases"
if not exist "%OUT%" mkdir "%OUT%"

set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [提示] 没找到 .venv，改用 PATH 里的 python。建议先双击 setup_env.bat。
    set "PY=python"
)

echo [1/3] 检查 PyInstaller …
"%PY%" -c "import PyInstaller" >nul 2>nul
if errorlevel 1 (
    echo         未安装，正在安装 …
    "%PY%" -m pip install --upgrade pyinstaller
    if errorlevel 1 goto :fail
)

echo [2/3] 清掉项目里可能残留的旧产物 …
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist A3ModLocalizer.spec del /q A3ModLocalizer.spec

echo [3/3] 开始打包（约 1 分钟）…
"%PY%" -m PyInstaller --noconfirm --clean --windowed --onedir ^
    --name A3ModLocalizer ^
    --distpath "%OUT%" ^
    --workpath "%OUT%\_build" ^
    app.py
if errorlevel 1 goto :fail

rem 中间产物与 spec 都不留在项目里
if exist "%OUT%\_build" rmdir /s /q "%OUT%\_build"
if exist A3ModLocalizer.spec del /q A3ModLocalizer.spec

echo.
echo 完成：%OUT%\A3ModLocalizer\A3ModLocalizer.exe
echo 产物在项目文件夹外面，仓库里没有 exe；把 A3ModLocalizer\ 整个文件夹压缩即可分发。
echo 想换输出位置：先 set A3CN_DIST_PATH=D:\somewhere 再运行本脚本。
pause
exit /b 0

:fail
echo.
echo 打包失败，看上面的报错。
pause
exit /b 1
