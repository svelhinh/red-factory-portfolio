@echo off
setlocal EnableDelayedExpansion
REM Cockpit web QA Task Manager (Step 11CJ) — interface recommandée pour l'opérateur.
REM Mode démo : --no-native-qa (n'écrit pas dans human-qa-sessions historiques).

set "ROOT=%~dp0.."
set "FACTORY=%ROOT%"
set "ARTIFACT=714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
set "WORKSPACE=%FACTORY%\runtime\feature-deliveries\3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a\worktree"
set "DESCRIPTOR=%FACTORY%\tests\fixtures\guided_qa_taskmanager_descriptor.json"

if not exist "%WORKSPACE%\tasks.py" (
  echo Echec : workspace Task Manager introuvable ou incomplet.
  echo Verifiez : %WORKSPACE%
  pause
  exit /b 1
)

echo Demarrage du cockpit QA local sur 127.0.0.1 ...
python "%ROOT%\scripts\factory.py" feature-qa launch-web ^
  --workspace "%WORKSPACE%" ^
  --descriptor "%DESCRIPTOR%" ^
  --open-browser ^
  --no-native-qa ^
  %ARTIFACT%

if errorlevel 1 (
  echo.
  echo Le serveur QA n'a pas pu demarrer. Utilisez la console technique :
  echo   scripts\run_guided_qa_taskmanager_demo.cmd
  pause
  exit /b 1
)

endlocal
