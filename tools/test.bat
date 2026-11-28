@echo off
rem ===================================================================
rem  跑全部自检（用项目内 .venv，找不到则退回 PATH 里的 python）
rem  tests\selftest.py  单元自检：XML 读写、占位符保护、提示词
rem  tests\e2e_test.py  本地 mock 服务跑完整翻译链路（不联网、不花钱）
rem  tests\pbo_test.py  PBO 解析 / 解包 / 打包 / 整合模组
rem  tests\ui_smoke.py  界面无人值守冒烟（会真开一个隐藏窗口）
rem  tests\regression_test.py  边界缺陷回归（路径安全 / 缓存 / 配置兜底）
rem ===================================================================
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0.."
title 自检

set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [提示] 没找到 .venv，改用 PATH 里的 python。建议先双击 setup_env.bat。
    set "PY=python"
)

set "FAILED="
call :run tests\selftest.py
call :run tests\e2e_test.py
call :run tests\pbo_test.py
call :run tests\ui_smoke.py
call :run tests\regression_test.py

echo.
if defined FAILED (
    echo === 有测试未通过，看上面标 FAIL 的项 ===
) else (
    echo === 全部通过 ===
)
pause
exit /b 0

:run
echo.
echo ==================== %~1 ====================
"%PY%" "%~1"
if errorlevel 1 set "FAILED=1"
exit /b 0
