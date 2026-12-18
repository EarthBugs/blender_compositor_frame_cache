# SPDX-License-Identifier: GPL-3.0-or-later

param(
    [Parameter(Mandatory)][string]$Script,
    [Parameter(Mandatory)][string]$Label,
    [string]$ClickMode,
    [switch]$AllowSpannedLeft,
    [switch]$AllowSingleMonitor,
    [switch]$AllowDisconnectedSession,
    [int]$TimeoutSeconds = 40
)

$ErrorActionPreference = 'Stop'
$blenderPath = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
if (!(Test-Path -LiteralPath $blenderPath -PathType Leaf)) { throw 'Blender executable not found' }
$testScript = (Get-Item -LiteralPath $Script).FullName

Add-Type -Path (Join-Path $PSScriptRoot 'PrivateDesktopProof.cs')
$screens = [PrivateDesktopProof]::Monitors()
$left = $screens | Where-Object { $_.Right -le 0 } | Select-Object -First 1
$main = $screens | Where-Object { $_.Left -eq 0 -and $_.Top -eq 0 } | Select-Object -First 1
if (!$left -and $main -and $AllowSpannedLeft -and $screens.Length -eq 1 -and
    ($main.Right - $main.Left) -ge 3 * ($main.Bottom - $main.Top)) {
    $left = [PrivateDesktopProof+Rect]::new()
    $left.Left, $left.Top, $left.Bottom = $main.Left, $main.Top, $main.Bottom
    $left.Right = $main.Left + [int](($main.Right - $main.Left) / 2)
}
if (!$left -and $main -and $AllowSingleMonitor -and $screens.Length -eq 1) {
    $left = $main
}
if (!$left -or !$main) { throw 'The physical left monitor cannot be identified' }

$sessionDir = Join-Path $env:TEMP ('blender-private-qa-' + $Label + '-' + [Guid]::NewGuid().ToString('n'))
$configDir = Join-Path $sessionDir 'resources'
New-Item -ItemType Directory -Path $sessionDir,$configDir | Out-Null
$env:CACHE_TEST_DIR = $sessionDir
$env:CACHE_TEST_CLICK = $ClickMode
$env:TEMP = $sessionDir
$env:TMP = $sessionDir
$env:TMPDIR = $sessionDir
$env:BLENDER_USER_RESOURCES = $configDir
$env:BLENDER_USER_CONFIG = Join-Path $configDir 'config'
$env:BLENDER_USER_SCRIPTS = Join-Path $configDir 'scripts'
$env:BLENDER_USER_DATAFILES = Join-Path $configDir 'datafiles'
$env:BLENDER_USER_EXTENSIONS = Join-Path $configDir 'extensions'

$width = 1400
$height = 1000
$nativeX = $left.Left + 90
$nativeY = $left.Top + 150
if ($nativeX + $width -ge $left.Right -or $nativeY + $height -ge $left.Bottom) {
    throw 'The requested Blender window does not fit the left monitor'
}
$bottomY = $main.Bottom - $nativeY - $height
# Windows paths cannot contain a double quote.
$arguments = '--factory-startup --disable-autoexec --no-window-focus --enable-event-simulate -p {0} {1} {2} {3} --python-exit-code 1 --python "{4}"' -f $nativeX,$bottomY,$width,$height,$testScript
Write-Output ('OUTPUT_DIR=' + $sessionDir)
Write-Output ('GEOMETRY=' + $nativeX + ',' + $bottomY + ',' + $width + ',' + $height)
try {
    $exitCode = [PrivateDesktopProof]::Run(
        $blenderPath, $arguments, (Get-Location).ProviderPath, $sessionDir,
        $left, $nativeX, $nativeY, $width, $height, $TimeoutSeconds, $AllowDisconnectedSession.IsPresent
    )
} finally {
    Get-Content -LiteralPath (Join-Path $sessionDir 'stdout.log') -ErrorAction SilentlyContinue
    Get-Content -LiteralPath (Join-Path $sessionDir 'stderr.log') -ErrorAction SilentlyContinue
}
exit $exitCode
