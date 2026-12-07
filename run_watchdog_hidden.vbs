' Hidden launcher for GoLoginFarmWatchdog — runs the watchdog with no console window.
' Task Scheduler calls this via wscript.exe //B so PowerShell never flashes a window.
Dim sh
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""D:\Unigram\gologin_farm_windows\keep_alive.ps1""", 0, False
Set sh = Nothing
