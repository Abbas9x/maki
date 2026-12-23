@echo off
rem Project-local uv wrapper (works regardless of PowerShell execution policy).
rem Keeps every uv artifact under the project; no global PATH/registry changes.
rem Uses .tools\uv if it is there, otherwise the uv on PATH.
setlocal
set "ROOT=%~dp0.."
set "UV_CACHE_DIR=%ROOT%\.uv\cache"
set "UV_PYTHON_INSTALL_DIR=%ROOT%\.uv\python"
set "UV_PYTHON_BIN_DIR=%ROOT%\.uv\python-bin"
set "UV_TOOL_DIR=%ROOT%\.uv\tools"
set "UV_TOOL_BIN_DIR=%ROOT%\.uv\tool-bin"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_NO_MODIFY_PATH=1"
set "UV=%ROOT%\.tools\uv\0.13.8\bin\uv.exe"
if not exist "%UV%" set "UV=uv"
"%UV%" %*
exit /b %ERRORLEVEL%
