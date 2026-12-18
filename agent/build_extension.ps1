param(
    [switch] $StageOnly,
    [string] $Blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Path $PSScriptRoot -Parent
$source = Join-Path $project 'extension'
$release = Join-Path $project 'release'
$manifest = Join-Path $source 'blender_manifest.toml'
$version = [regex]::Match((Get-Content -LiteralPath $manifest -Raw), '(?m)^version\s*=\s*"([^"]+)"').Groups[1].Value
if (-not $version) {
    throw "Missing extension version in $manifest"
}
$stage = Join-Path $env:TEMP ('compositor-frame-cache-build-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null

Get-ChildItem -LiteralPath $source -Filter '*.py' -File |
    Copy-Item -Destination $stage
Copy-Item -LiteralPath $manifest, (Join-Path $source 'LICENSE.txt') -Destination $stage
# Keep the user guide and API in sync with the project, omitting repository-only links.
$readme = Get-Content -LiteralPath (Join-Path $project 'README.md') -Raw -Encoding utf8
$readme = $readme -replace '(?m)^本页提供安装、使用和 Python API。.*\r?\n', ''
$readme = $readme -replace '(?ms)^### 教程示例.*?(?=^## 刷新行为)', ''
$readme = $readme -replace '(?ms)^## 构建和验证.*', ''
if ($readme -notmatch '## Python API' -or $readme -match '\]\((agent|visualization|tutorial)/') {
    throw 'Check the installation README and its links.'
}
[IO.File]::WriteAllText((Join-Path $stage 'README.md'), $readme.TrimEnd() + [Environment]::NewLine)
if ($StageOnly) { Write-Output $stage; return }

New-Item -ItemType Directory -Path $release -Force | Out-Null
& $Blender --factory-startup --command extension build --source-dir $stage --output-dir $release
if ($LASTEXITCODE -ne 0) {
    throw "Blender extension build failed. Staged files are in $stage."
}
