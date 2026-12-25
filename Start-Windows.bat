@echo off
pushd "%~dp0"
where py >nul 2>&1
if errorlevel 1 (python copyflow.py) else (py -3 copyflow.py)
if errorlevel 1 pause
popd
