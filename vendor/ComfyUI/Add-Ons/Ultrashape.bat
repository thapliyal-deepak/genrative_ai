@echo off
cd /d %~dp0
set "node_name=UltraShape"
Title '%node_name%' Installation

:: Set colors ::
call :set_colors

:: Set arguments ::
set "PIPargs=--no-cache-dir --no-warn-script-location --timeout=1000 --retries 200 --use-pep517"

:: Check Add-ons folder ::
set "PYTHON_PATH=..\python_embeded\python.exe"
if not exist %PYTHON_PATH% (
    cls
    echo %green%::::::::::::::: Run this file from the %red%'ComfyUI-Easy-Install\Add-ons'%green% folder
    echo %green%::::::::::::::: Press any key to exit...%reset%&Pause>nul
    exit
)

:: Clear Pip Cache ::
if exist "%localappdata%\pip\cache" rd /s /q "%localappdata%\pip\cache"&&md "%localappdata%\pip\cache"
echo %green%::::::::::::::: Clearing Pip Cache %yellow%Done%green%%reset%
echo.

:: Add PowerShell Path (just in case) ::
if exist %windir%\System32\WindowsPowerShell\v1.0 set path=%PATH%;%windir%\System32\WindowsPowerShell\v1.0

:: Define Model Paths ::
set "model_url=https://huggingface.co/infinith/UltraShape/resolve/main/ultrashape_v1.pt"
set "model_name=ultrashape_v1.pt"
set "model_folder=..\ComfyUI\models\ultrashape"

:: 1. Download the Model ::
echo %green%::::::::::::::: Checking Model Folder%reset%
if not exist "%model_folder%" md "%model_folder%"

echo %green%Downloading %yellow%UltraShape Model (%model_name%)%reset%
echo.
powershell -Command "Start-BitsTransfer -Source '%model_url%' -Destination '%model_folder%\%model_name%'"

echo %yellow%UltraShape %model_name%%green% download attempt complete%reset%
echo.

:: 2. Installing UltraShape Node ::
echo %green%::::::::::::::: Installing%yellow% %node_name% Node%reset%
echo.

if exist "..\ComfyUI\custom_nodes\ComfyUI-UltraShape" (
    echo %green%ComfyUI-UltraShape folder already exists, skipping clone.%reset%
) else (
    git.exe clone https://github.com/Rizzlord/ComfyUI-UltraShape ..\ComfyUI\custom_nodes\ComfyUI-UltraShape
)

:: 3. Installing Python Dependencies ::
echo.
echo %green%::::::::::::::: Installing Dependencies (Safe Mode)%reset%
echo.

%PYTHON_PATH% -m pip install trimesh omegaconf einops pymeshlab rembg pytorch-lightning numpy==1.26.4 %PIPargs%

:: Final Messages ::
echo.
echo %green%:::::::::::::::%yellow% %node_name% %green%Installation Complete%reset%
echo.
echo %green%::::::::::::::: %yellow%Press any key to exit%reset%&Pause>nul
exit

:set_colors
set warning=[33m
set     red=[91m
set   green=[92m
set  yellow=[93m
set    bold=[1m
set   reset=[0m
goto :eof