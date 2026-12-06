@echo off
cd /d "D:\Dev\mcp_enforcer"
title Enforcer MCP Server - Restart & Verify

echo ============================================================================
echo   Enforcer Archival MCP Server (Supervised Background :8765)
echo ============================================================================
echo [1/3] Stopping any running supervisor / server instances...
schtasks /End /TN "EnforcerMcpServer" >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -like '*mcp_enforcer*supervisor.py*' -or $_.CommandLine -like '*server:app*8765*' -or $_.CommandLine -like '*mcp_enforcer*server.py*') -and $_.ProcessId -ne $PID } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :8765 ^| findstr LISTENING') do taskkill /f /t /pid %%a >nul 2>&1
timeout /t 2 /nobreak >nul

echo [2/3] Starting EnforcerMcpServer scheduled task...
schtasks /Run /TN "EnforcerMcpServer" >nul 2>&1
if errorlevel 1 (
    echo       Scheduled task unavailable; launching supervisor.py directly...
    start "" /B "D:\Dev\marvel_rag\.venv\Scripts\pythonw.exe" "D:\Dev\mcp_enforcer\supervisor.py"
)

echo [3/3] Verifying HTTPS :8765 health...
"D:\Dev\marvel_rag\.venv\Scripts\python.exe" "D:\Dev\mcp_enforcer\verify_mcp.py"

timeout /t 4 /nobreak >nul
