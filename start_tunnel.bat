@echo off
title Cloudflare Tunnel - Panel 8081
echo ========================================================
echo  Public HTTPS tunnel to the seller panel (localhost:8081)
echo  Keep this window open. The URL is printed below and
echo  saved in storage\tunnel_url.txt by tunnel_keep_alive.ps1
echo ========================================================
echo.
if exist "C:\Program Files (x86)\cloudflared\cloudflared.exe" (
    set "CF=C:\Program Files (x86)\cloudflared\cloudflared.exe"
) else (
    set "CF=C:\Program Files\cloudflared\cloudflared.exe"
)
"%CF%" tunnel --url http://localhost:8081 --no-autoupdate
pause
