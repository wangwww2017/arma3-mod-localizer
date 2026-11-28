@echo off
rem ===================================================================
rem  打包成独立 exe（运行时不需要 Python）
rem  产物：dist\A3ModLocalizer\  —— 整个文件夹拷走即可运行
rem  注意：只有「打包」这一步需要 PyInstaller，运行 exe 不需要
rem ===================================================================
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title 打包 exe

set "PY=%~dp0.venv\Scripts\python.exe"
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

echo [2/3] 清理旧产物 …
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [3/3] 开始打包（约 1 分钟）…
"%PY%" -m PyInstaller --noconfirm --clean --windowed --onedir ^
    --name A3ModLocalizer app.py
if errorlevel 1 goto :fail

echo.
echo 完成：dist\A3ModLocalizer\A3ModLocalizer.exe
echo 把这个文件夹整个压缩发给别人即可，对方不需要装 Python。
pause
exit /b 0

:fail
echo.
echo 打包失败，看上面的报错。
pause
exit /b 1
