<#
.SYNOPSIS
    Deploy AIGenesis on a workstation and wire its Blender addon in.

.DESCRIPTION
    For IT, not for artists. Places the built distribution, anchors the CLI with a
    machine environment variable, and installs the Blender addon into every
    Blender version the current user has, enabled, with no checkbox to tick.

    What it deliberately does NOT do: download ComfyUI, PyTorch or the ~19 GB of
    models. That is comfyui-installer.exe's job and it runs on first launch of
    AIGenesis.exe. Doing it here would mean re-implementing a 23 GB download that
    already exists, and getting it wrong quietly.

    Two things about this deployment are worth knowing before you plan a rollout:

      * The env var is the anchor, not the stamp. build.py records an absolute
        path to the exe inside the addon file, which is only correct on the
        machine that built it — copy the distribution and that path is wrong, or
        worse, still resolves and points at the build it was copied from. Setting
        AIGENESIS_CLI removes the guesswork: the addon checks it before anything
        it inferred.

      * The addon step is per-user by nature. Blender keeps addons in the roaming
        profile (%APPDATA%\Blender Foundation\Blender\<version>\scripts), so a
        machine-wide run cannot place it for users who have not logged in yet.
        Run this in the user's context — a logon script, or Intune in user
        context — or re-run with -NoPackage once per user.

.PARAMETER Source
    The built distribution folder: the one holding AIGenesis.exe,
    aigenesis-cli.exe and aigenesis_bridge.py. Defaults to this script's own
    folder, so the script works when it ships inside the distribution.

.PARAMETER InstallDir
    Where the package goes. Default C:\Program Files\AIGenesis.

.PARAMETER InPlace
    Do not copy anything: treat -Source as the installed location. Use this when
    a legacy comfyui\ tree is already sitting in that folder and copying it again
    would be an hour of disk for no reason. (New installs keep the engine in the
    user profile, so the package itself is well under a gigabyte.)

.PARAMETER BlenderVersions
    Which Blender versions to wire, e.g. 4.5,5.0. Default: every version found
    that is 4.2 or newer, which is what the addon declares it needs.

.PARAMETER BlenderConfigRoot
    Override where Blender's per-user configuration lives, e.g. a redirected
    APPDATA. Default: %APPDATA%\Blender Foundation\Blender.

.PARAMETER NoPackage
    Skip the package and the environment variable; only do the Blender addon.
    This is the per-user pass after a machine-wide install.

.PARAMETER NoBlender
    Skip the Blender addon; only place the package.

.PARAMETER AddToPath
    Add the install folder to the machine PATH, so `aigenesis-cli` works in any
    shell.

.PARAMETER Uninstall
    Remove the addon and the auto-enable script from every Blender version, clear
    the environment variable and the PATH entry. Leaves the package on disk —
    deleting a folder that may hold 35 GB of models is not something a script
    should decide.

.PARAMETER DryRun
    Report every action without performing any of it.

.EXAMPLE
    .\install-aigenesis.ps1
    Install from this folder to C:\Program Files\AIGenesis and wire every Blender.

.EXAMPLE
    .\install-aigenesis.ps1 -InPlace -AddToPath
    Leave the package where it is, anchor it, and put it on PATH.

.EXAMPLE
    .\install-aigenesis.ps1 -NoPackage
    The per-user pass: just the Blender addon, no admin rights needed.
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]   $Source = $PSScriptRoot,
    # ProgramW6432, not ProgramFiles: in a 32-bit PowerShell host — which is what
    # Intune and many logon scripts hand you by default — ProgramFiles resolves to
    # "C:\Program Files (x86)", so a 64-bit app would land in the 32-bit tree, and
    # the install path would differ per machine depending on which host ran this.
    # AIGENESIS_CLI is meant to be the one anchor; it cannot be if the thing it
    # anchors moves. ProgramW6432 is "C:\Program Files" from either host, and is
    # unset only on a genuine 32-bit OS, where ProgramFiles is already right.
    [string]   $InstallDir = "$(if ($env:ProgramW6432) { $env:ProgramW6432 } else { $env:ProgramFiles })\AIGenesis",
    [switch]   $InPlace,
    [string[]] $BlenderVersions,
    [string]   $BlenderConfigRoot,
    [switch]   $NoPackage,
    [switch]   $NoBlender,
    [switch]   $AddToPath,
    [switch]   $Uninstall,
    [switch]   $DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$CliName    = 'aigenesis-cli.exe'
$AddonFile  = 'aigenesis_bridge.py'
$AddonMod   = 'aigenesis_bridge'
$StartupPy  = 'aigenesis_autoenable.py'
# The addon's bl_info says (4, 2, 0). Anything older cannot load it.
$MinBlender = [version]'4.2'

$script:Problems = @()
$script:Did      = @()

function Say    { param($m) if (-not $DryRun) { Write-Host "  $m" } else { Write-Host "  [dry-run] $m" } }
function Note   { param($m) Write-Host $m -ForegroundColor Cyan }
function Warn   { param($m) Write-Host "  WARN: $m" -ForegroundColor Yellow; $script:Problems += $m }
function Fail   { param($m) Write-Host "  ERROR: $m" -ForegroundColor Red; $script:Problems += $m }
function Done   { param($m) $script:Did += $m }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltinRole]::Administrator)
}

function Test-NetworkPath {
    <#  A UNC path, or a drive letter that maps to one.

        Not a style preference: setup extracts ~15 GB of ComfyUI, and that was
        measured at ~59 minutes against a NAS share. The app itself refuses to
        install ComfyUI onto one for the same reason.  #>
    param([string] $Path)
    if ($Path -like '\\*') { return $true }
    # try/catch as an *expression* parses only in PowerShell 7; 5.1 needs the
    # statement form, and 5.1 is what powershell.exe still is on a managed box.
    $qualifier = ''
    try { $qualifier = Split-Path -Qualifier $Path } catch { $qualifier = '' }
    if (-not $qualifier) { return $false }
    $drive = Get-PSDrive -Name $qualifier.TrimEnd(':') -ErrorAction SilentlyContinue
    if ($drive -and $drive.DisplayRoot -like '\\*') { return $true }
    return $false
}

function Get-BlenderConfigRoots {
    <#  Blender's per-user config, one folder per version.

        Both default spellings are checked because a roaming profile and a
        redirected APPDATA do not always agree; -BlenderConfigRoot replaces both
        when a site puts it somewhere else.  #>
    if ($BlenderConfigRoot) {
        $roots = @($BlenderConfigRoot) | Where-Object { Test-Path $_ }
    } else {
        $roots = @(
            (Join-Path $env:APPDATA 'Blender Foundation\Blender'),
            (Join-Path $env:USERPROFILE 'AppData\Roaming\Blender Foundation\Blender')
        ) | Select-Object -Unique | Where-Object { Test-Path $_ }
    }
    $out = @()
    foreach ($root in $roots) {
        foreach ($dir in Get-ChildItem $root -Directory -ErrorAction SilentlyContinue) {
            $v = $null
            if (-not [version]::TryParse($dir.Name, [ref] $v)) { continue }
            $out += [pscustomobject]@{ Version = $v; Name = $dir.Name; Path = $dir.FullName }
        }
    }
    $out | Sort-Object Version -Unique
}

$AutoEnableSource = @'
"""Enable the AIGenesis Bridge addon, so a deployment needs no per-user click.

Written by install-aigenesis.ps1. Two things here are not optional:

  * register(), because Blender 4.5 refuses a startup script without one
    ("has no register function, this is now a requirement").
  * putting the addons directory on sys.path first. addon_utils.modules() finds
    the addon by scanning directories, but enable() imports it by name, and at
    startup that directory is not importable yet — enable() fails with
    "No module named 'aigenesis_bridge'" and returns None, silently.

default_set=True writes the addon into the user's preferences, so after the
first launch it is enabled the ordinary way and this script is only a safety
net. It is idempotent: enabling an enabled addon does nothing.
"""
import sys

import addon_utils
import bpy

ADDON = "aigenesis_bridge"


def register():
    addons_dir = bpy.utils.user_resource("SCRIPTS", path="addons")
    if addons_dir and addons_dir not in sys.path:
        sys.path.append(addons_dir)
    if ADDON in {m.__name__ for m in addon_utils.modules()}:
        addon_utils.enable(ADDON, default_set=True, persistent=True)


def unregister():
    pass
'@

# ── validate ────────────────────────────────────────────────────────────────────

Note "`nAIGenesis deployment"
Note ("=" * 72)

$resolved = Resolve-Path -LiteralPath $Source -ErrorAction SilentlyContinue
# .ProviderPath, not .Path. For a UNC source — an admin running this straight off
# the share, which is the normal deployment — .Path returns PowerShell's
# provider-qualified form, "Microsoft.PowerShell.Core\FileSystem::\nas\share\...".
# PowerShell's own cmdlets understand that, so the file checks below still pass;
# robocopy is a native exe and does not, and exits 16 on it. The failure therefore
# appeared only against a network share, and only at the copy — never in -DryRun,
# which does not run robocopy. .ProviderPath is the plain \nas\share\... form.
# It also keeps -InPlace honest: Test-NetworkPath looks for a leading \, which the
# provider-qualified string does not have, so a UNC install would have slipped past
# the very check that exists to stop it.
if ($resolved) { $Source = $resolved.ProviderPath }
if (-not $Uninstall) {
    foreach ($needed in @('AIGenesis.exe', $CliName, $AddonFile)) {
        if (-not (Test-Path (Join-Path $Source $needed))) {
            Fail "$needed not found in $Source — point -Source at the built distribution."
        }
    }
    if ($script:Problems) { Write-Host ''; exit 1 }
}

$targetDir = if ($InPlace) { $Source } else { $InstallDir }

if (-not $Uninstall -and -not $NoPackage) {
    if (Test-NetworkPath $targetDir) {
        Fail ("$targetDir is a network location. The app and its Python runtime " +
              "are loaded from there at every launch, and a frozen build pages " +
              "in hundreds of MB. Install to a local disk.")
        if (-not $DryRun) { Write-Host ''; exit 1 }
    }
    # The engine is a separate question now that it lives in the user's profile
    # rather than beside the exe: a site with AppData redirected to a share
    # would extract ~15 GB over SMB, measured at ~59 minutes. Warn rather than
    # fail — this script runs as the technician, whose profile is not
    # necessarily the artist's, so the path checked here may not be the path
    # used. The app refuses for itself at first run, where it can see the real
    # one.
    $engine = Join-Path $env:LOCALAPPDATA 'AIGenesis'
    if (Test-NetworkPath $engine) {
        Note ("  $engine is on a network location. ComfyUI's ~15 GB extracts " +
              "into the user profile; over SMB that is about an hour. Redirect " +
              "AppData locally, or set COMFYUI_INSTALL_DIR in the installed " +
              ".env to a local disk.")
    }
    # Two different requirements, and conflating them sends people to look in
    # the wrong place: the copy needs the target writable, the environment
    # variable needs elevation whatever the target is.
    $parent = Split-Path -Parent $targetDir
    $canWrite = $true
    try {
        if ($DryRun) {
            # "Nothing was changed" has to include the probe. Creating $targetDir to
            # test whether we may create it leaves C:\Program Files\AIGenesis behind
            # on every rehearsal. Probe the nearest existing ancestor instead: if we
            # may write there, we may make the directory we would have made in it.
            $probeDir = $targetDir
            while ($probeDir -and -not (Test-Path $probeDir)) { $probeDir = Split-Path -Parent $probeDir }
            if (-not $probeDir) { throw "no existing ancestor of $targetDir" }
        } else {
            if (-not (Test-Path $targetDir)) { New-Item -ItemType Directory -Force $targetDir | Out-Null }
            $probeDir = $targetDir
        }
        $probe = Join-Path $probeDir ('.write-probe-' + [guid]::NewGuid().ToString('N'))
        [IO.File]::WriteAllText($probe, 'x'); Remove-Item -LiteralPath $probe -Force
    } catch { $canWrite = $false }
    if (-not $canWrite -and -not $InPlace) {
        Fail "cannot write to $targetDir — run elevated, or pass -InstallDir somewhere writable."
    }
    if (-not (Test-Admin)) {
        Warn ("not elevated: AIGENESIS_CLI is a machine variable and setting it " +
              "will fail. Re-run as administrator, or use -NoPackage for the " +
              "per-user Blender step only.")
    }
    # Under -DryRun the problems are the output, not a reason to stop: aborting
    # here hid the Blender half of the plan, which is the half a per-user rollout
    # is planned from.
    if ($script:Problems -and -not $canWrite -and -not $DryRun) { Write-Host ''; exit 1 }
}

# ── uninstall ───────────────────────────────────────────────────────────────────

if ($Uninstall) {
    Note "`nRemoving the Blender addon"
    foreach ($b in Get-BlenderConfigRoots) {
        $addon   = Join-Path $b.Path "scripts\addons\$AddonFile"
        $startup = Join-Path $b.Path "scripts\startup\$StartupPy"
        foreach ($f in @($addon, $startup)) {
            if (Test-Path $f) {
                Say "remove $f"
                if (-not $DryRun) { Remove-Item -LiteralPath $f -Force }
                Done "removed $f"
            }
        }
    }
    Note "`nClearing the environment"
    if ([Environment]::GetEnvironmentVariable('AIGENESIS_CLI', 'Machine')) {
        Say 'clear AIGENESIS_CLI (machine)'
        if (-not $DryRun) {
            [Environment]::SetEnvironmentVariable('AIGENESIS_CLI', $null, 'Machine')
        }
        Done 'cleared AIGENESIS_CLI'
    }
    $path = [Environment]::GetEnvironmentVariable('PATH', 'Machine')
    if ($path) {
        $kept = ($path -split ';' | Where-Object {
            $_ -and ($_.TrimEnd('\') -ne $targetDir.TrimEnd('\')) }) -join ';'
        if ($kept -ne $path) {
            Say "remove $targetDir from machine PATH"
            if (-not $DryRun) {
                [Environment]::SetEnvironmentVariable('PATH', $kept, 'Machine')
            }
            Done 'PATH entry removed'
        }
    }
    Note "`nThe package itself was left at $targetDir."
    Note 'Delete it by hand if you mean to — it may hold tens of GB of models.'
    Write-Host ''
    exit 0
}

# ── the package ─────────────────────────────────────────────────────────────────

if ($NoPackage) {
    Note "`nPackage: skipped (-NoPackage)"
} elseif ($InPlace) {
    Note "`nPackage: left in place at $targetDir"
} else {
    Note "`nPackage -> $targetDir"
    if (-not $DryRun) { New-Item -ItemType Directory -Force $targetDir | Out-Null }
    # robocopy, not Copy-Item: it is restartable, it reports, and /XD skips the
    # ComfyUI tree, which is the difference between a 1 GB copy and a 35 GB one.
    # An existing comfyui/ in the target is left exactly as it was.
    $roboArgs = @($Source, $targetDir, '/E', '/NFL', '/NDL', '/NJH', '/NJS',
                  '/R:1', '/W:1', '/XD', 'comfyui')
    Say "robocopy $Source -> $targetDir (excluding comfyui\)"
    if (-not $DryRun) {
        $null = & robocopy @roboArgs
        # robocopy: 0-7 are success, 8+ are real failures.
        if ($LASTEXITCODE -ge 8) { Fail "robocopy failed with code $LASTEXITCODE" }
        else { Done "package copied to $targetDir" }
    }
    if (Test-Path (Join-Path $Source 'comfyui')) {
        Note '  comfyui\ was NOT copied — see the note about first-run setup below.'
    }
}

$cliPath = Join-Path $targetDir $CliName

if (-not $NoPackage) {
    Note "`nEnvironment"
    # The anchor. Checked by the addon before the path stamped in at build time,
    # so a copied or relocated distribution still resolves the right exe.
    Say "AIGENESIS_CLI = $cliPath (machine)"
    if (-not $DryRun) {
        try {
            [Environment]::SetEnvironmentVariable('AIGENESIS_CLI', $cliPath, 'Machine')
            Done "AIGENESIS_CLI set"
        } catch { Fail "could not set AIGENESIS_CLI: $($_.Exception.Message)" }
    }
    if ($AddToPath) {
        $path = [Environment]::GetEnvironmentVariable('PATH', 'Machine')
        if (($path -split ';') -notcontains $targetDir) {
            Say "add $targetDir to machine PATH"
            if (-not $DryRun) {
                try {
                    [Environment]::SetEnvironmentVariable(
                        'PATH', "$path;$targetDir", 'Machine')
                    Done 'PATH updated'
                } catch { Fail "could not update PATH: $($_.Exception.Message)" }
            }
        } else { Say "$targetDir is already on PATH" }
    }
}

# ── the Blender addon ───────────────────────────────────────────────────────────

if ($NoBlender) {
    Note "`nBlender: skipped (-NoBlender)"
} else {
    Note "`nBlender addon (per-user: $env:USERNAME)"
    $found = Get-BlenderConfigRoots
    if (-not $found) {
        Warn ("no Blender configuration found under " +
              "%APPDATA%\Blender Foundation\Blender. Blender creates it on first " +
              "launch — start Blender once, then re-run with -NoPackage.")
    }
    $addonSrc = Join-Path $targetDir $AddonFile
    if (-not (Test-Path $addonSrc)) { $addonSrc = Join-Path $Source $AddonFile }

    foreach ($b in $found) {
        if ($BlenderVersions -and ($BlenderVersions -notcontains $b.Name)) {
            Say "$($b.Name): skipped (not in -BlenderVersions)"
            continue
        }
        if ($b.Version -lt $MinBlender) {
            Say "$($b.Name): skipped — the addon needs Blender $MinBlender or newer"
            continue
        }
        $addonsDir  = Join-Path $b.Path 'scripts\addons'
        $startupDir = Join-Path $b.Path 'scripts\startup'
        Say "$($b.Name): $addonsDir"
        if (-not $DryRun) {
            New-Item -ItemType Directory -Force $addonsDir  | Out-Null
            New-Item -ItemType Directory -Force $startupDir | Out-Null
            Copy-Item -LiteralPath $addonSrc `
                      -Destination (Join-Path $addonsDir $AddonFile) -Force
            # WriteAllText with an explicit no-BOM encoder, not Set-Content:
            # Windows PowerShell 5.1 has no utf8NoBOM, and its plain utf8 writes
            # a BOM that Blender reports as a syntax error on line 1.
            [IO.File]::WriteAllText(
                (Join-Path $startupDir $StartupPy), $AutoEnableSource,
                (New-Object System.Text.UTF8Encoding $false))
            Done "Blender $($b.Name): addon installed and set to auto-enable"
        }
    }
}

# ── report ──────────────────────────────────────────────────────────────────────

Note "`n$('=' * 72)"
if ($script:Did) {
    Note 'Done:'
    $script:Did | ForEach-Object { Write-Host "  + $_" -ForegroundColor Green }
} elseif ($DryRun) {
    Note 'Dry run — nothing was changed.'
}
if ($script:Problems) {
    Note 'Needs attention:'
    $script:Problems | ForEach-Object { Write-Host "  ! $_" -ForegroundColor Yellow }
}

Note @"

Next, on each workstation:

  1. Sign out and back in, or reboot. A machine environment variable does not
     reach processes that are already running, Blender included.
  2. Launch AIGenesis.exe once, as the artist who will use it. First run
     hands off to comfyui-installer.exe, which downloads ComfyUI, PyTorch and
     the models: about 23 GB down and ~35 GB on disk. It needs an NVIDIA GPU
     with a CUDA 13 driver, and a local disk. See SYSTEM_REQUIREMENTS.md
     beside the exe.

     The engine is installed PER USER, in %LOCALAPPDATA%\AIGenesis\comfyui, so
     it is downloaded once per account that runs the app -- doing this from an
     administrator account installs it for that account and nobody else. Point
     COMFYUI_INSTALL_DIR in the installed .env at a local disk if the profile
     drive cannot hold ~35 GB. Renders go to Documents\AIGenesis\output.
  3. In Blender, look for the AIGenesis tab in the 3D viewport sidebar (N).
     Its preferences name which CLI and which ComfyUI it resolved — that line is
     the fastest way to see a machine is wired correctly.

Local generation needs ComfyUI running. Either leave AIGenesis.exe open, which
starts it, or press Start ComfyUI in the Blender sidebar.
"@
Write-Host ''
if ($script:Problems) { exit 1 }
