@echo off
rem Double-click to start Robin's data collection (broker + laptop program, restarts on crash).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_robin.ps1"
