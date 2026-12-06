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
"D:\Dev\marvel_rag\.venv\Scripts\python.exe" -c "import json,ssl,sys,time,urllib.request; ctx=ssl._create_unverified_context(); data=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}}).encode(); deadline=time.time()+15; ok=False
while time.time()<deadline:
    try:
        req=urllib.request.Request('https://127.0.0.1:8765/mcp',data=data,headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req,context=ctx,timeout=3) as r:
            if r.status==200 and 'result' in json.loads(r.read().decode()):
                ok=True; break
    except Exception:
        time.sleep(1)
print('[OK] Enforcer MCP Server is ONLINE on :8765 (supervised).' if ok else '[WARN] Server did not respond within 15s. Check D:\\Share\\mcp_enforcer_logs\\'); sys.exit(0 if ok else 1)"

timeout /t 4 /nobreak >nul
