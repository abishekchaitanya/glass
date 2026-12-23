@echo off
echo [Glass Shield] Requesting Administrator permission to open TCP port 8000 for phone access...
powershell -NoProfile -Command "Start-Process netsh -Verb RunAs -ArgumentList 'advfirewall firewall add rule name=\"Glass Shield 8000\" dir=in action=allow protocol=TCP localport=8000'"
echo [Glass Shield] Firewall rule command dispatched. If you clicked Yes, phones on your Wi-Fi/hotspot can now connect on port 8000.
pause
