@echo off
setlocal
set "HERE=%~dp0"
if exist "%HERE%.venv\Scripts\python.exe" (
  "%HERE%.venv\Scripts\python.exe" "%HERE%mcp-servers\pws-bridge-mcp\server.py" %*
) else (
  python "%HERE%mcp-servers\pws-bridge-mcp\server.py" %*
)
