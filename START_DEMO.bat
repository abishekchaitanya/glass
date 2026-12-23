@echo off
setlocal
cd /d "%~dp0"

echo [Glass Shield] Cleaning up any stale process on port 8000...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"

netsh advfirewall firewall show rule name="Glass Shield 8000" >nul 2>&1
if %errorlevel% neq 0 (
  echo [Glass Shield] Note: Laptop-only demo works immediately. For judge phone QR access over Wi-Fi/hotspot, run once as Admin:
  echo   netsh advfirewall firewall add rule name="Glass Shield 8000" dir=in action=allow protocol=TCP localport=8000
)

echo [Glass Shield] Opening http://localhost:8000/demo.html in 2 seconds...
start "" /b powershell -NoProfile -Command "Start-Sleep -Seconds 2; Start-Process 'http://localhost:8000/demo.html'"

echo [Glass Shield] Starting server on http://0.0.0.0:8000 ...
.\.venv\Scripts\uvicorn.exe app:app --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 1
