@echo off
rem Night-wandering demo: Robin's brain believes it is 03:00. Needs Mosquitto running and Robin online.
rem Put the cup over Robin BEFORE you start this.
rem Every start uses a FRESH demo database (data\demo.db), so movement from an earlier take can't
rem count as "night walking", and demo rows never mix with the real recordings in data\robin.db.
title Robin night demo (brain thinks it is 03:00)
cd /d "%~dp0backend"
del /q "data\demo.db" "data\demo.db-wal" "data\demo.db-shm" 2>nul
rem The brain learns from a green "I'm fine". In a demo it learns into a COPY of the real model, made fresh
rem every start, so a take never changes Robin's real model and every retake starts from the same model.
if exist "models\episodes-robin-01.joblib" copy /y "models\episodes-robin-01.joblib" "models\demo-episodes.joblib" >nul
echo.
echo   Real time now: %time:~0,5%   -   the brain will believe it is 03:00
echo.
".venv\Scripts\python.exe" -m robin --database data/demo.db run --fake-time 03:00 --window-min 2 --check-every 10 --cooldown-min 10 --answer-timeout 20 --episode-model models/demo-episodes.joblib
pause
