@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
echo 请先保存工程并关闭 TSOV 和 MCP 服务。按任意键检查兼容更新，取消请关闭本窗口。
pause >nul
"%~dp0python-base\python.exe" -I -X utf8 "%~dp0update_tsov.py"
set "rc=%errorlevel%"
pause
exit /b %rc%
