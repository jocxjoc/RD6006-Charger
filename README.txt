RD6006 Charger - build instructions

EASIEST (no setup, builds both apps for you)
 1. Make a free GitHub account, create a new repository, upload everything in this folder
    (including the hidden .github folder).
 2. Open the repository's Actions tab > "Build RD6006 Charger" > Run workflow.
 3. When it finishes, download the two artifacts: one is the Windows .exe, one is the Mac app.
    (The Mac build runs on Apple Silicon Macs only.)

ON YOUR OWN COMPUTER
 Windows: install Python from python.org (tick "Add to PATH"), then double-click build_windows.bat.
          Result: dist\RD6006 Charger.exe
 Mac:     install Python from python.org, then double-click build_mac.command
          (first time: right-click > Open). Result: dist/RD6006 Charger
 You must build on each system you want the app for.

RUNNING
 Double-click the app. A console/Terminal window opens and the charger page opens in your browser.
 Close that window to quit. First run: allow network access if the firewall asks.
 Windows SmartScreen: More info > Run anyway. Mac: right-click > Open the first time.
 CSV logs still go to "RD6006 Charger Logs" in your home folder.
