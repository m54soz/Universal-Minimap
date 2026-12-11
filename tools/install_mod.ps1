<#
.SYNOPSIS
Installs or removes only the Universal Minimap ZIP in a BeamNG user folder.
.DESCRIPTION
Build first with: python tools/build_mod.py
The default user folder is %LOCALAPPDATA%\BeamNG\BeamNG.drive\current.
For a custom profile, pass the folder shown by BeamNG Launcher > Manage User Folder
as -UserPath. This is the profile folder, not the game installation folder.
Close BeamNG before installing/updating, then restart it to discover the app.
No settings, other mods, or mod-manager database files are changed.
.EXAMPLE
pwsh -File tools/install_mod.ps1 -WhatIf
.EXAMPLE
pwsh -File tools/install_mod.ps1 -UserPath 'D:\BeamNG-Profile'
.EXAMPLE
pwsh -File tools/install_mod.ps1 -Uninstall
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateNotNullOrEmpty()]
    [string]$UserPath,
    [ValidateNotNullOrEmpty()]
    [string]$PackagePath = (Join-Path $PSScriptRoot '..\dist\universal-minimap.zip'),
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

if (-not $UserPath) {
    if (-not $env:LOCALAPPDATA) {
        throw 'LOCALAPPDATA is unavailable. Specify the BeamNG user folder with -UserPath.'
    }
    $UserPath = Join-Path $env:LOCALAPPDATA 'BeamNG\BeamNG.drive\current'
}

$profilePath = [IO.Path]::GetFullPath($UserPath)
$modsPath = [IO.Path]::GetFullPath((Join-Path $profilePath 'mods'))
$destinationPath = [IO.Path]::GetFullPath((Join-Path $modsPath 'universal-minimap.zip'))
if ([IO.Path]::GetDirectoryName($destinationPath) -ne $modsPath) {
    throw 'The destination did not resolve inside the selected mods folder.'
}

if ($Uninstall) {
    if (Test-Path -LiteralPath $destinationPath -PathType Leaf) {
        if ($PSCmdlet.ShouldProcess($destinationPath, 'Remove Universal Minimap package')) {
            Remove-Item -LiteralPath $destinationPath
            Write-Output "Removed: $destinationPath"
        }
    } else {
        Write-Output "Package is not installed: $destinationPath"
    }
    return
}

$sourcePath = (Resolve-Path -LiteralPath $PackagePath).ProviderPath
if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) {
    throw "Package not found: $PackagePath. Run python tools/build_mod.py first."
}
if ($sourcePath -eq $destinationPath) {
    throw 'The source package is already the installation destination.'
}

# Check the app layout without extracting or executing anything in the package.
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($sourcePath)
try {
    $members = @{}
    foreach ($entry in $archive.Entries) {
        $name = $entry.FullName
        if ($name.StartsWith('/') -or $name.Contains('\') -or $name.Contains(':') -or $name.Split('/') -contains '..') {
            throw "Unsafe archive path: $name"
        }
        if ($members.ContainsKey($name)) { throw "Duplicate archive path: $name" }
        $members[$name] = $entry
    }
    foreach ($required in @('app.json', 'app.js', 'core.js', 'drift.js', 'app.css', 'app.png')) {
        $requiredPath = "ui/modules/apps/UniversalMinimap/$required"
        if (-not $members.ContainsKey($requiredPath)) { throw "Package is missing $requiredPath" }
    }
    foreach ($extension in @('universalMinimap.lua','universalMinimapDetails.lua','universalMinimapControls.lua','universalMinimapDrift.lua')) {
        if (-not $members.ContainsKey("lua/ge/extensions/$extension")) { throw "Package is missing lua/ge/extensions/$extension" }
    }
    foreach ($inputFile in @('lua/ge/extensions/core/input/actions/universalMinimap.json','settings/inputmaps/keyboard_universal_minimap.json','settings/inputmaps/mouse_universal_minimap.json')) {
        if (-not $members.ContainsKey($inputFile)) { throw "Package is missing $inputFile" }
    }
    $reader = New-Object IO.StreamReader($members['ui/modules/apps/UniversalMinimap/app.json'].Open())
    try { $null = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
} finally {
    $archive.Dispose()
}

if ($PSCmdlet.ShouldProcess($destinationPath, 'Install Universal Minimap package')) {
    if (-not (Test-Path -LiteralPath $modsPath -PathType Container)) {
        $null = New-Item -ItemType Directory -Path $modsPath -Force
    }
    Copy-Item -LiteralPath $sourcePath -Destination $destinationPath -Force
    $sourceHash = (Get-FileHash -LiteralPath $sourcePath -Algorithm SHA256).Hash
    $installedHash = (Get-FileHash -LiteralPath $destinationPath -Algorithm SHA256).Hash
    if ($sourceHash -ne $installedHash) { throw 'Installed package hash does not match the source.' }
    Write-Output "Installed: $destinationPath"
    Write-Output "SHA256: $installedHash"
    Write-Output 'Restart BeamNG, open Esc > System > HUD Apps, and add Universal Minimap to your layout.'
}
