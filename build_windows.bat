@echo off
cd /d "%~dp0"
py -m pip install --upgrade pyinstaller rd6006
py -m PyInstaller --onefile --name "RD6006 Charger" --hidden-import rd6006 --hidden-import minimalmodbus --hidden-import serial rd6006_charger_app.py
echo.
echo Done. Your app is in the "dist" folder: RD6006 Charger.exe
pause
