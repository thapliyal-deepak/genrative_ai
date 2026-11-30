@echo off&&cd /D %~dp0&&chcp 65001>nul
setlocal enabledelayedexpansion
set "node_name=FaithContouring"
Title '%node_name% (requires Trellis2)' for 'ComfyUI Easy Install' by ivo
:: Pixaroma Community Edition ::

set "DIR_LVL=..\"
call :SET_COLORS
call :CHECK_FOLDER "ComfyUI-Easy-Install\Add-ons"
call :CHECK_INUSE "Start ComfyUI.bat"
call :GET_VERSIONS "3.12" "2.8" "12.8"

set "PIPargs=--no-cache-dir --no-warn-script-location --timeout=1000 --retries 20 --use-pep517"

:: Erasing ~* folders ::
if exist "%DIR_LVL%python_embeded\Lib\site-packages\~*" (powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem '%DIR_LVL%python_embeded\Lib\site-packages\' -Directory | Where-Object {$_.Name -like '~*'} | Remove-Item -Recurse -Force")

:: Skip downloading LFS (Large File Storage) files ::
set GIT_LFS_SKIP_SMUDGE=1

:: Erase existing torch_scatter and atom3d folders ::
call :ERASE_FOLDER %DIR_LVL%python_embeded\Lib\site-packages\torch_scatter
call :ERASE_FOLDER %DIR_LVL%python_embeded\Lib\site-packages\torch_scatter-2.1.2+cu128torch2.8.dist-info
call :ERASE_FOLDER %DIR_LVL%python_embeded\Lib\site-packages\atom3d
call :ERASE_FOLDER %DIR_LVL%python_embeded\Lib\site-packages\atom3d-0.1.0.dist-info

:: Installing FaithContouring ::
echo %green%::::::::::::::: Installing%yellow% %node_name%%reset%
echo.
if exist "%DIR_LVL%ComfyUI\custom_nodes\ComfyUI-FaithContouring" rmdir /s /q "%DIR_LVL%ComfyUI\custom_nodes\ComfyUI-FaithContouring"
git.exe clone https://github.com/krishnancr/ComfyUI-FaithContouring %DIR_LVL%ComfyUI\custom_nodes\ComfyUI-FaithContouring

:: Install standard requirements (torch and torch_scatter handled separately) ::
%PYTHON_EXE% -I -m pip install trimesh scipy einops --no-deps %PIPargs%
echo.

:: Install torch_scatter CUDA pre-built wheel (avoids source compile without CUDA support) ::
%PYTHON_EXE% -I -m pip install https://github.com/PozzettiAndrea/cuda-wheels/releases/download/torch_scatter-latest/torch_scatter-2.1.2+cu128torch2.8-cp312-cp312-win_amd64.whl %PIPargs%

:: Install atom3d wheel ::
%PYTHON_EXE% -I -m pip install %DIR_LVL%ComfyUI\custom_nodes\ComfyUI-FaithContouring\wheels\Windows\Torch280\atom3d-0.1.0-cp312-cp312-win_amd64.whl %PIPargs%

:: Installing Pulse-MeshAudit ::
echo %green%::::::::::::::: Installing%yellow% Pulse-MeshAudit%reset%
echo.
if exist "%DIR_LVL%ComfyUI\custom_nodes\ComfyUI-Pulse-MeshAudit" rmdir /s /q "%DIR_LVL%ComfyUI\custom_nodes\ComfyUI-Pulse-MeshAudit"
git.exe clone https://github.com/krishnancr/ComfyUI-Pulse-MeshAudit %DIR_LVL%ComfyUI\custom_nodes\ComfyUI-Pulse-MeshAudit
%PYTHON_EXE% -I -m pip install comfy-env==0.2.7 --no-deps %PIPargs%
echo.

:: Restoring Numpy 1.26.4 ::
%PYTHON_EXE% -c "import numpy, sys; sys.exit(0 if numpy.__version__ == '1.26.4' else 1)" 2>nul || %PYTHON_EXE% -I -m pip install --force-reinstall numpy==1.26.4 --no-deps --no-warn-script-location

:: Final Messages ::
echo.
echo %green%:::::::::::::::%yellow% %node_name% + Pulse-MeshAudit %green%Installation Complete%reset%
echo.
if "%~1"=="" (
    echo %green%::::::::::::::: %yellow%Press any key to exit%reset%&Pause>nul
    exit
)
exit /b

:: ---------------------------------------- END ---------------------------------------- ::

:SET_COLORS
for /f %%a in ('"prompt $E & for %%b in (1) do rem"') do set "ESC=%%a"
set "warning=%ESC%[33m"
set "   gray=%ESC%[90m"
set "    red=%ESC%[91m"
set "  green=%ESC%[92m"
set " yellow=%ESC%[93m"
set "   blue=%ESC%[94m"
set "magenta=%ESC%[95m"
set "   cyan=%ESC%[96m"
set "  white=%ESC%[97m"
set "  reset=%ESC%[0m"
GOTO :EOF

:CHECK_INUSE
set "StartComfyUI=%DIR_LVL%%~1"
set "path=%windir%\System32;%windir%\System32\WindowsPowerShell\v1.0;%localappdata%\Microsoft\WindowsApps;%PATH%"
if exist %StartComfyUI% (
	set PORT=8188
	for /f %%A in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "([regex]::Match((Get-Content '%StartComfyUI%' -Raw), '--port\s+(\d+)')).Groups[1].Value"') do set PORT=%%A
	for /f %%A in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { 1 } else { 0 }"') do set INUSE=%%A
	if "%INUSE%"=="1" (
		echo.
		echo    %white%ComfyUI%reset% is already running on port %green%%PORT%%reset%. %white%Please close it first.%reset%
		echo.
		echo    %gray%Press any key to exit...%reset%&&pause>nul&&exit
)
)
GOTO :EOF

:CHECK_FOLDER
set "PYTHON_EXE="
set "PREF_FOLDER=%~1"

if exist "%DIR_LVL%python_embeded\python.exe" (set "PYTHON_EXE=%DIR_LVL%python_embeded\python.exe")

if "%PYTHON_EXE%"=="" (
	echo.
    echo    %green%Please run this file from the %yellow%%~1%green% folder.%reset%
	echo.
    echo    %gray%Press any key to exit...%reset%&Pause>nul
    exit
)
GOTO :EOF

:ERASE_FOLDER
set "folder_to_erase=%~1"
if exist %folder_to_erase% rmdir /s /q %folder_to_erase%
GOTO :EOF

:GET_VERSIONS
set "ALLOWED_PYTHON=%~1"
set "ALLOWED_TORCH=%~2"
set "ALLOWED_CUDA=%~3"

echo %green%::::::::::::::: Checking %yellow%Python, Torch, CUDA %green%versions%reset%
echo.
for /f "tokens=2" %%i in ('%PYTHON_EXE% --version 2^>^&1') do (
    for /f "tokens=1,2 delims=." %%a in ("%%i") do set "PYTHON_VERSION=%%a.%%b"
)
set "TORCH_VERSION=Not found"
set "CUDA_VERSION=Not available"
for /f "tokens=1,2 delims=|" %%a in ('%PYTHON_EXE% -c "import torch; v=torch.__version__.split(chr(43))[0]; cv=torch.version.cuda or chr(78); print(v.rsplit(chr(46),1)[0],cv,sep=chr(124))" 2^>nul') do (
    set "TORCH_VERSION=%%a"
    set "CUDA_VERSION=%%b"
)

echo %green%::::::::::::::: Python Version:%yellow% %PYTHON_VERSION%%reset%
echo %green%::::::::::::::: Torch Version:%yellow% %TORCH_VERSION%%reset%
echo %green%::::::::::::::: CUDA Version:%yellow% %CUDA_VERSION%%reset%
echo.

set WARNINGS=0
call :CHECK_VERSION "%PYTHON_VERSION%" "%ALLOWED_PYTHON%" "Python"
call :CHECK_VERSION "%TORCH_VERSION%"  "%ALLOWED_TORCH%"  "Torch"
call :CHECK_VERSION "%CUDA_VERSION%"   "%ALLOWED_CUDA%"   "CUDA"

if !WARNINGS!==0 (
    echo %green%::::::::::::::: All versions are supported!%reset%
    echo.
) else (
    echo.
    echo %red%::::::::::::::: Press any key to exit%reset%&Pause>nul
    exit
)
GOTO :EOF

:CHECK_VERSION
set "CURRENT=%~1"
set "ALLOWED=%~2"
set "DISPLAY=%~3"
set "FOUND=0"

if "!CURRENT!"=="Not available" (
    echo %warning%WARNING: %red%%DISPLAY% is not available.%reset%
    set "WARNINGS=1"
    GOTO :EOF
)
if "!CURRENT!"=="Not found" (
    echo %warning%WARNING: %red%%DISPLAY% is not found.%reset%
    set "WARNINGS=1"
    GOTO :EOF
)

for %%v in (%ALLOWED%) do (
    if "!CURRENT!"=="%%v" set "FOUND=1"
)

if "!FOUND!"=="0" (
    echo %warning%WARNING: %red%%DISPLAY% !CURRENT! is not supported. %green%Supported: %ALLOWED%%reset%
    set "WARNINGS=1"
)
GOTO :EOF
