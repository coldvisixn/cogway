@echo off
rem Wrapper so the documented commands are `cogway <thing>` on Windows too.
rem No setlocal and no explicit exit: the batch then returns node's own exit
rem code, which `cogway doctor` relies on for scripting.
where node >nul 2>nul
if errorlevel 1 (
  echo Node.js was not found. Install the LTS build from https://nodejs.org/ and reopen this terminal. 1>&2
  exit /b 127
)
node "%~dp0cli\index.mjs" %*
