param(
    [string]$OutputDir = '',
    [string]$Version = '',
    [switch]$IncludeExe = $true
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
if (!$OutputDir) { $OutputDir = Join-Path $root '.runtime\tmp\dist' }
if (!$Version) {
    $project = Get-Content -LiteralPath (Join-Path $root 'pyproject.toml') -Raw -Encoding UTF8
    if ($project -notmatch '(?m)^version\s*=\s*"([^"]+)"') { throw 'Missing project version' }
    $Version = $Matches[1]
}
if ($Version -cnotmatch '\A[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)?\z') {
    throw "Invalid version: $Version"
}
$OutputDir = [IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir))
$name = "MaaUra-v$Version-portable"
$stage = Join-Path $OutputDir $name
$zip = "$stage.zip"
foreach ($path in @($stage, $zip, "$zip.sha256")) {
    if (Test-Path -LiteralPath $path) { throw "Output already exists: $path" }
}
$trees = 'src','assets\examples','docs','scripts'
foreach ($tree in $trees) {
    $source = Join-Path $root $tree
    if ($stage.StartsWith("$source\", [StringComparison]::OrdinalIgnoreCase)) { throw "Nested output: $stage" }
}
$blocked = '^(\.runtime|py_libs|\.git|__pycache__)$|\.(py[cod]|png|jpe?g|onnx|local\.json|sqlite3?|lock|pid)$'
function Copy-CleanItem($item, $dest) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Link: $item" }
    if ($item.Name -eq '__pycache__' -or $item.Name -match '\.py[cod]$') { return }
    if ($item.Name -match $blocked) { throw "Forbidden input: $item" }
    if ($item.PSIsContainer) {
        [void][IO.Directory]::CreateDirectory($dest)
        foreach ($child in @(Get-ChildItem -LiteralPath $item.FullName -Force)) {
            if ($null -eq $child) { continue }
            Copy-CleanItem $child (Join-Path $dest $child.Name)
        }
    } else {
        [IO.File]::Copy($item.FullName, $dest)
    }
}
[void][IO.Directory]::CreateDirectory($OutputDir)
[void][IO.Directory]::CreateDirectory($stage)
$stage = (Get-Item -LiteralPath $stage -Force).FullName
$inputs = $trees + @('README.md','LICENSE','THIRD_PARTY.md','requirements.txt','pyproject.toml')
if ($IncludeExe -and (Test-Path -LiteralPath (Join-Path $root 'MaaUra.exe') -PathType Leaf)) {
    $inputs += 'MaaUra.exe'
}
foreach ($relative in $inputs) {
    Copy-CleanItem (Get-Item -LiteralPath (Join-Path $root $relative) -Force) (Join-Path $stage $relative)
}
$items = @(Get-ChildItem -LiteralPath $stage -Recurse -Force)
foreach ($item in $items) {
    if ($item.Name -match $blocked -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Forbidden staging entry: $item"
    }
}
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::Open($zip, 'Create')
try {
    foreach ($item in $items) {
        if (!$item.PSIsContainer) {
            $entry = $item.Name
            $parent = $item.Directory
            while ($parent.Name -ne $name) {
                $entry = $parent.Name + '/' + $entry
                $parent = $parent.Parent
                if (!$parent) { throw "Outside stage: $item" }
            }
            $entry = $name + '/' + $entry
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $item.FullName, $entry)
        }
    }
} finally { $archive.Dispose() }
$hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
[IO.File]::WriteAllText("$zip.sha256", "$hash  $name.zip`n", [Text.Encoding]::ASCII)
Write-Output "$hash  $name.zip"
