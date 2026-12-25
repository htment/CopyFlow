@echo off
pushd "%~dp0"
where py >nul 2>&1
if errorlevel 1 (python check_storage.py) else (py -3 check_storage.py)
pause
popd
