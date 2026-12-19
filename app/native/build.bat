@echo off
rem Builds the compiled replay reader into this app's Python, when Rust is on this PC (https://rustup.rs). Called by run.bat.
rem Without Rust, or when it cannot be built, Python reads the replays, with the same results. The build files (~200 MB) stay
rem outside the project folder.
setlocal
cd /d "%~dp0..\.."
set "PATH=%PATH%;%USERPROFILE%\.cargo\bin"
where cargo >nul 2>nul
if errorlevel 1 exit /b 0
echo [build] Building the replay reader...
set "PYO3_PYTHON=%CD%\.venv\Scripts\python.exe"
set "CARGO_TARGET_DIR=%LOCALAPPDATA%\EchoCombatStats\native"
cargo build -q --release --locked --manifest-path app\native\Cargo.toml
if errorlevel 1 (
  echo [build] It could not be built: replays are read by Python, with the same results.
  exit /b 0
)
copy /y "%CARGO_TARGET_DIR%\release\echostats_native.dll" ".venv\Lib\site-packages\echostats_native.pyd" >nul
if errorlevel 1 echo [build] The replay reader is in use by another window of this app: the one from before stays.
exit /b 0
