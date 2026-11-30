@echo off&&cd /d %~dp0
set "node_name=ComfyUI-SAM3 (Fixed)"
Title '%node_name%' for 'ComfyUI Easy Install'
:: Pixaroma Community Edition ::

call :SET_COLORS

set "PIPargs=--no-cache-dir --no-warn-script-location --timeout=1000 --retries 20 --use-pep517"

:: Detect ComfyUI root - try Add-Ons location first, then prompt ::
set "COMFYUI_ROOT="

:: Check if running from Add-Ons folder ::
if exist "..\python_embeded\python.exe" (
    set "COMFYUI_ROOT=%~dp0.."
    goto :found
)

:: Check if running from ComfyUI root ::
if exist "python_embeded\python.exe" (
    set "COMFYUI_ROOT=%~dp0"
    goto :found
)

:: Prompt the user ::
echo %green%::::::::::::::: Could not auto-detect ComfyUI folder%reset%
echo.
set /p "COMFYUI_ROOT=%yellow%Drag and drop your ComfyUI-Easy-Install folder here: %reset%"
set "COMFYUI_ROOT=%COMFYUI_ROOT:"=%"

:found
set "PYTHON_PATH=%COMFYUI_ROOT%\python_embeded\python.exe"

if not exist "%PYTHON_PATH%" (
    echo.
    echo %red%::::::::::::::: ERROR: python_embeded not found in "%COMFYUI_ROOT%"%reset%
    echo %green%::::::::::::::: Make sure you point to the ComfyUI-Easy-Install root folder%reset%
    echo %green%::::::::::::::: Press any key to exit...%reset%&Pause>nul
    exit
)

echo %green%::::::::::::::: ComfyUI folder:%yellow% %COMFYUI_ROOT%%reset%
echo.

:: Skip downloading LFS (Large File Storage) files ::
set GIT_LFS_SKIP_SMUDGE=1

:: Erasing ~* folders ::
if exist "%COMFYUI_ROOT%\python_embeded\Lib\site-packages\~*" (powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem '%COMFYUI_ROOT%\python_embeded\Lib\site-packages\' -Directory | Where-Object {$_.Name -like '~*'} | Remove-Item -Recurse -Force")

:: Installing ComfyUI-SAM3 (Fixed) ::
echo %green%::::::::::::::: Installing%yellow% %node_name%%reset%
echo.
if exist "%COMFYUI_ROOT%\ComfyUI\custom_nodes\ComfyUI-SAM3" rmdir /s /q "%COMFYUI_ROOT%\ComfyUI\custom_nodes\ComfyUI-SAM3"
git.exe clone https://github.com/pixelartistry/ComfyUI-SAM3 "%COMFYUI_ROOT%\ComfyUI\custom_nodes\ComfyUI-SAM3"
"%PYTHON_PATH%" -I -m pip install -r "%COMFYUI_ROOT%\ComfyUI\custom_nodes\ComfyUI-SAM3\requirements.txt" --no-deps %PIPargs%
echo.

:: Final Messages ::
echo.
echo %green%:::::::::::::::%yellow% %node_name% %green%Installation Complete%reset%
echo.
if "%~1"=="" (
    echo %green%::::::::::::::: %yellow%Press any key to exit%reset%&Pause>nul
    exit
)
exit /b

:SET_COLORS
set warning=[33m
set    gray=[90m
set     red=[91m
set   green=[92m
set  yellow=[93m
set    blue=[94m
set magenta=[95m
set    cyan=[96m
set   white=[97m
set   reset=[0m
GOTO :EOF
