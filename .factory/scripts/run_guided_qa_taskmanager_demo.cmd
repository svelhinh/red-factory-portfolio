@echo off
setlocal
REM Démonstration Task Manager — lanceur QA guidé Step 11CG (sans REPL Python).
REM Ne modifie pas la session QA native de l'artefact historique si --no-native-qa est utilisé.

set "ROOT=%~dp0.."
set "FACTORY=%ROOT%"
set "ARTIFACT=714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
set "WORKSPACE=%FACTORY%\runtime\feature-deliveries\3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a\worktree"
set "DESCRIPTOR=%FACTORY%\tests\fixtures\guided_qa_taskmanager_descriptor.json"

python "%ROOT%\scripts\factory.py" feature-qa launch-guided ^
  --workspace "%WORKSPACE%" ^
  --descriptor "%DESCRIPTOR%" ^
  --no-native-qa ^
  %ARTIFACT%

endlocal
