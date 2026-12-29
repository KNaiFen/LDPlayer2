@echo off
setlocal EnableExtensions

set "SCRIPT_DIR=%~dp0"

rem Set LDP_SYNC_SOURCE_DIR and LDP_SYNC_TARGET_DIR before running this script.
set "SOURCE_DIR="
set "TARGET_DIR="
if defined LDP_SYNC_SOURCE_DIR set "SOURCE_DIR=%LDP_SYNC_SOURCE_DIR%"
if defined LDP_SYNC_TARGET_DIR set "TARGET_DIR=%LDP_SYNC_TARGET_DIR%"

rem Mirror deletion is disabled unless --mirror is passed explicitly.
set "MIRROR_MODE=0"
set "PAUSE_ON_DONE=1"
set "RUN_FRONTEND_BUILD=1"
if defined LDP_SYNC_PAUSE_ON_DONE set "PAUSE_ON_DONE=%LDP_SYNC_PAUSE_ON_DONE%"

rem Options:
rem   --dry-run   Preview robocopy changes without copying or building.
rem   --no-build  Copy files but skip frontend build.
rem   --mirror    Delete stale target code files after all path guards pass.
set "DRY_RUN="

:parse_args
if "%~1"=="" goto :after_args
if /I "%~1"=="--dry-run" (
  set "DRY_RUN=/L"
  shift /1
  goto :parse_args
)
if /I "%~1"=="--no-build" (
  set "RUN_FRONTEND_BUILD=0"
  shift /1
  goto :parse_args
)
if /I "%~1"=="--mirror" (
  set "MIRROR_MODE=1"
  shift /1
  goto :parse_args
)
echo ERROR: unknown option %~1
goto :fail

:after_args

set "LOG_STAMP=%DATE%_%TIME%"
set "LOG_STAMP=%LOG_STAMP:/=%"
set "LOG_STAMP=%LOG_STAMP:-=%"
set "LOG_STAMP=%LOG_STAMP::=%"
set "LOG_STAMP=%LOG_STAMP:.=%"
set "LOG_STAMP=%LOG_STAMP: =0%"
set "LOG_FILE=%TEMP%\ldplayer2_sync_%LOG_STAMP%.log"

set "COPY_MODE=/E"
if "%MIRROR_MODE%"=="1" set "COPY_MODE=/MIR"

rem Directories excluded from sync. Directory names match at any depth.
set "EXCLUDE_DIRS=.git .github .venv venv env node_modules dist build __pycache__ .pytest_cache .mypy_cache .ruff_cache .cache .reference .sandbox .sandbox_paths .migration docs data logs config_backups simulation tests ddns_receiver_configs state"

rem Files excluded from sync. Keep Windows runtime config and local secrets intact.
set "EXCLUDE_FILES=AGENTS.md config.json core_agent.json *.last-good *.corrupt .config.json.*.tmp .core_agent.json.*.tmp Log.log .DS_Store Thumbs.db desktop.ini core_agent.example.json .gitattributes .gitignore *.pyc *.pyo *.pyd *.log *.sqlite *.sqlite3 *.sqlite3-wal *.sqlite3-shm *.db *.db-shm *.db-wal *.tsbuildinfo *.pem *.crt *.key .env .env.*"

echo.
echo LDPlayer2 project sync
echo Source: %SOURCE_DIR%
echo Target: %TARGET_DIR%
if defined DRY_RUN echo Mode: dry-run preview
if "%MIRROR_MODE%"=="1" echo Mode: mirror code files
if not "%MIRROR_MODE%"=="1" echo Mode: copy/update only
if "%RUN_FRONTEND_BUILD%"=="1" echo Frontend build: enabled
if not "%RUN_FRONTEND_BUILD%"=="1" echo Frontend build: skipped
echo Log: %LOG_FILE%
echo.

if "%SOURCE_DIR%"=="" (
  echo ERROR: source directory is empty.
  goto :fail
)
if "%TARGET_DIR%"=="" (
  echo ERROR: target directory is empty.
  goto :fail
)

for %%I in ("%SOURCE_DIR%") do set "SOURCE_FULL=%%~fI"
for %%I in ("%TARGET_DIR%") do set "TARGET_FULL=%%~fI"
where python.exe >nul 2>nul
if errorlevel 1 (
  echo ERROR: python.exe is required to validate sync paths.
  goto :fail
)
python.exe "%SCRIPT_DIR%validate_sync_paths.py" --source "%SOURCE_DIR%" --target "%TARGET_DIR%"
if errorlevel 1 (
  echo ERROR: unsafe sync path configuration.
  goto :fail
)

if not exist "%SOURCE_FULL%\" (
  echo ERROR: source directory does not exist.
  goto :fail
)

if not exist "%TARGET_FULL%\" mkdir "%TARGET_FULL%"
if errorlevel 1 (
  echo ERROR: failed to create target directory.
  goto :fail
)

robocopy "%SOURCE_FULL%" "%TARGET_FULL%" %COPY_MODE% %DRY_RUN% /XJ /FFT /R:2 /W:2 /COPY:DAT /DCOPY:DAT /NP /TEE /LOG:"%LOG_FILE%" /XD %EXCLUDE_DIRS% /XF %EXCLUDE_FILES%
set "ROBOCOPY_EXIT=%ERRORLEVEL%"

echo.
if %ROBOCOPY_EXIT% GEQ 8 (
  echo ERROR: robocopy failed with exit code %ROBOCOPY_EXIT%.
  goto :fail
)

echo Sync finished. Robocopy exit code: %ROBOCOPY_EXIT%
if defined DRY_RUN (
  echo No files were copied because --dry-run was used.
  goto :done
)

if "%RUN_FRONTEND_BUILD%"=="1" (
  call :build_frontend
  if errorlevel 1 goto :fail
) else (
  echo Frontend build skipped by --no-build.
)

:done
if "%PAUSE_ON_DONE%"=="1" pause
exit /b 0

:build_frontend
echo.
echo Building frontend in %TARGET_FULL%...
where npm.cmd >nul 2>nul
if errorlevel 1 (
  echo ERROR: npm.cmd not found. Install Node.js or run with --no-build.
  exit /b 1
)
pushd "%TARGET_FULL%"
if errorlevel 1 (
  echo ERROR: failed to enter target directory.
  exit /b 1
)
call npm.cmd --prefix frontend run build
set "BUILD_EXIT=%ERRORLEVEL%"
popd
if not "%BUILD_EXIT%"=="0" (
  echo ERROR: frontend build failed with exit code %BUILD_EXIT%.
  exit /b %BUILD_EXIT%
)
echo Frontend build finished.
exit /b 0

:fail
echo Sync failed.
if "%PAUSE_ON_DONE%"=="1" pause
exit /b 1
