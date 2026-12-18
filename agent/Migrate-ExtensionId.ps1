# SPDX-License-Identifier: GPL-3.0-or-later

param(
    [Parameter(Mandatory)][string] $Archive,
    [switch] $Apply,
    [string] $Blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
)

$ErrorActionPreference = 'Stop'
$archivePath = (Get-Item -LiteralPath $Archive).FullName
$profile = Join-Path $env:APPDATA 'Blender Foundation\Blender\5.2'
$repo = (Get-Item -LiteralPath (Join-Path $profile 'extensions\user_default')).FullName
$old = Join-Path $repo 'compositor_volume_cache'
$new = Join-Path $repo 'compositor_frame_cache'
$userPrefs = (Get-Item -LiteralPath (Join-Path $profile 'config\userpref.blend')).FullName
if ((Get-Item -LiteralPath $repo).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
    (Get-Item -LiteralPath $old).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
    (Resolve-Path -LiteralPath $old).Path -ne $old -or
    (Test-Path -LiteralPath $new)) {
    throw 'Expected a regular User Default repository with only the previous package installed.'
}

$backup = Join-Path $env:TEMP ('blender-frame-cache-migration-' + [guid]::NewGuid().ToString('N'))
$resources = Join-Path $backup 'resources'
$config = Join-Path $resources 'config'
$extensions = Join-Path $resources 'extensions'
$stageRepo = Join-Path $extensions 'user_default'
$stageOld = Join-Path $stageRepo 'compositor_volume_cache'
$stageNew = Join-Path $stageRepo 'compositor_frame_cache'
New-Item -ItemType Directory -Path $config,$stageOld | Out-Null

$sourceHash = (Get-FileHash -LiteralPath $userPrefs).Hash
$archiveHash = (Get-FileHash -LiteralPath $archivePath).Hash
$stagePrefs = Join-Path $config 'userpref.blend'
Copy-Item -LiteralPath $userPrefs -Destination $stagePrefs
if ((Get-FileHash -LiteralPath $stagePrefs).Hash -ne $sourceHash) {
    throw 'The source preferences changed during the copy. Please retry with a fresh copy.'
}
Get-ChildItem -LiteralPath $old -File | Copy-Item -Destination $stageOld
$env:BLENDER_USER_RESOURCES = $resources
$env:BLENDER_USER_CONFIG = $config
$env:BLENDER_USER_EXTENSIONS = $extensions
$env:BLENDER_USER_SCRIPTS = Join-Path $resources 'scripts'
$env:BLENDER_USER_DATAFILES = Join-Path $resources 'datafiles'
$env:TEMP = $backup
$env:TMP = $backup
$env:TMPDIR = $backup
$env:CACHE_MIGRATION_WORK = $backup
$script = Join-Path $PSScriptRoot 'migrate_extension_id.py'

Write-Output ('STAGE_DIR=' + $backup)
Write-Output ('ARCHIVE_SHA256=' + $archiveHash)
& $Blender --disable-autoexec --command extension install-file --repo user_default --no-prefs $archivePath
if ($LASTEXITCODE -or !(Test-Path -LiteralPath (Join-Path $stageNew 'blender_manifest.toml'))) {
    throw 'The ZIP did not install the compositor_frame_cache extension into staging.'
}
if ((Get-FileHash -LiteralPath $archivePath).Hash -ne $archiveHash) {
    throw 'The extension archive changed during the validation.'
}
$env:CACHE_MIGRATION_ACTION = 'migrate'
& $Blender -b --disable-autoexec --python-exit-code 13 --python $script
if ($LASTEXITCODE) { throw 'The staged preference migration failed.' }

# Verify a fresh process with only the renamed package present in the repository.
$stagedRetired = Join-Path $backup 'staged-old-extension'
if ((Resolve-Path -LiteralPath $stageOld).Path -ne $stageOld) { throw 'Unexpected staging path.' }
Move-Item -LiteralPath $stageOld -Destination $stagedRetired
$env:CACHE_MIGRATION_ACTION = 'verify'
& $Blender -b --disable-autoexec --python-exit-code 13 --python $script
if ($LASTEXITCODE) { throw 'The new extension failed to start with the staged preferences.' }

if (!$Apply) {
    Write-Output 'DRY_RUN_SUCCESS'
    exit 0
}
if ((Get-FileHash -LiteralPath $userPrefs).Hash -ne $sourceHash) {
    throw 'The real user preferences changed during validation. No migration was applied.'
}
if ((Resolve-Path -LiteralPath $stageNew).Path -ne $stageNew -or
    (Resolve-Path -LiteralPath $old).Path -ne $old -or
    (Test-Path -LiteralPath $new)) {
    throw 'An extension directory changed during validation. No migration was applied.'
}

$manifestHash = (Get-FileHash -LiteralPath (Join-Path $stageNew 'blender_manifest.toml')).Hash
$verifiedPrefsHash = (Get-FileHash -LiteralPath $stagePrefs).Hash
$replacement = Join-Path $backup 'replacement-userpref.blend'
Copy-Item -LiteralPath $stagePrefs -Destination $replacement
$previousPrefs = Join-Path $backup 'original-userpref.blend'
$previousExtension = Join-Path $backup 'original-extension'
$failedExtension = Join-Path $backup 'failed-extension'
Move-Item -LiteralPath $stageNew -Destination $new
$prefsReplaced = $false
$oldMoved = $false
try {
    [IO.File]::Replace($replacement, $userPrefs, $previousPrefs)
    $prefsReplaced = $true
    Move-Item -LiteralPath $old -Destination $previousExtension
    $oldMoved = $true
    if ((Get-FileHash -LiteralPath $previousPrefs).Hash -ne $sourceHash -or
        (Get-FileHash -LiteralPath $userPrefs).Hash -ne $verifiedPrefsHash -or
        (Get-FileHash -LiteralPath (Join-Path $new 'blender_manifest.toml')).Hash -ne $manifestHash -or
        (Test-Path -LiteralPath $old)) {
        throw 'The applied files differ from the migration verified in staging.'
    }
}
catch {
    if ($oldMoved -and (Resolve-Path -LiteralPath $previousExtension).Path -eq $previousExtension) {
        Move-Item -LiteralPath $previousExtension -Destination $old
    }
    if ($prefsReplaced -and (Get-FileHash -LiteralPath $userPrefs).Hash -eq $verifiedPrefsHash) {
        [IO.File]::Replace($previousPrefs, $userPrefs, (Join-Path $backup 'failed-userpref.blend'))
    }
    if ((Resolve-Path -LiteralPath $new).Path -eq $new) {
        Move-Item -LiteralPath $new -Destination $failedExtension
    }
    throw
}

Write-Output ('INSTALLED=' + $new)
Write-Output ('BACKUP=' + $backup)
Write-Output ('APPLIED_PREFS_SHA256=' + $verifiedPrefsHash)
