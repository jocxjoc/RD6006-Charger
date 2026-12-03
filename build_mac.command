#!/bin/bash
cd "$(dirname "$0")"
python3 -m pip install --upgrade pyinstaller rd6006
python3 -m PyInstaller --onefile --name "RD6006 Charger" --hidden-import rd6006 --hidden-import minimalmodbus --hidden-import serial rd6006_charger_app.py
echo
echo 'Done. Your app is in the "dist" folder: RD6006 Charger'
read -n 1 -s -r -p "Press any key to close"
