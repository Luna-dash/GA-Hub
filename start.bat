@echo off
setlocal DisableDelayedExpansion

if "%~1"=="" goto managed
if /I "%~1"=="--local-build" if "%~2"=="" goto local_build
echo Usage: start.bat [--local-build] 1>&2
exit /b 2

:managed
rem Never fall back to the repository build when the installed pointer is unavailable.
if not defined GA_ADMIN_DATA set "GA_ADMIN_DATA=%USERPROFILE%\.genericagent-admin"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "try { $ErrorActionPreference = 'Stop'; $pointer = Join-Path $env:GA_ADMIN_DATA 'updates\current.json'; if (-not (Test-Path -LiteralPath $pointer -PathType Leaf)) { throw 'No installed desktop version. Use the Gyra desktop shortcut or run start.bat --local-build after building.' }; $path = (Get-Content -LiteralPath $pointer -Raw -Encoding UTF8 | ConvertFrom-Json).executable; if ($path -isnot [string] -or [IO.Path]::GetFileName($path) -ine 'ga-hub-desktop.exe' -or -not (Test-Path -LiteralPath $path -PathType Leaf)) { throw 'The installed desktop target is invalid or missing.' }; $exe = Get-Item -LiteralPath $path; Start-Process -FilePath $exe.FullName -WorkingDirectory $exe.DirectoryName } catch { [Console]::Error.WriteLine('[Gyra] ' + $_.Exception.Message); exit 1 }"
exit /b %errorlevel%

:local_build
rem Development entry: opt in to starting the repository artifact.
set "TAURI_APP=%~dp0src-tauri\target\x86_64-pc-windows-msvc\release\ga-hub-desktop.exe"
if not exist "%TAURI_APP%" (
  echo [Gyra] Local desktop app not built yet. Run build_all.bat first. 1>&2
  exit /b 1
)
start "" /D "%~dp0." "%TAURI_APP%"
exit /b %errorlevel%
