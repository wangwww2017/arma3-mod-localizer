@echo off
rem 带控制台启动，出错时能看到完整堆栈（排查问题用）
cd /d "%~dp0.."
call "%~dp0..\run.bat" --debug %*
