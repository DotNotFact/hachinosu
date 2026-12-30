@echo off
pwsh -NoProfile -File "%~dp0tools\hachi.ps1" %*
exit /b %errorlevel%
