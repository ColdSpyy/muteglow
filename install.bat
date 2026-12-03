@echo off
echo Installing MuteGlow...
echo.
python -m pip install --user -r "%~dp0requirements.txt"
if errorlevel 1 goto :err
if not exist "%LOCALAPPDATA%\MuteGlow" mkdir "%LOCALAPPDATA%\MuteGlow"
copy /Y "%~dp0muteglow.py" "%LOCALAPPDATA%\MuteGlow\" >nul
start "" pythonw "%LOCALAPPDATA%\MuteGlow\muteglow.py"
echo.
echo Done. MuteGlow is running, look for the mic icon in your system tray.
echo It will start with Windows from now on (you can turn that off from the tray menu).
echo.
pause
exit /b 0

:err
echo.
echo Something went wrong installing the requirements.
echo Make sure Python 3.9+ is installed and "python" works in a command prompt.
pause
exit /b 1
