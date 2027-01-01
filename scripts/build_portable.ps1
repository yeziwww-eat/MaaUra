param(
    [string]$OutputDir = '',
    [string]$Version = '',
    [switch]$IncludeExe = $true
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = [IO.Directory]::GetParent($PSScriptRoot).FullName
if (!$OutputDir) { $OutputDir = [IO.Path]::Combine($root, '.runtime\tmp\dist') }
if (!$Version) {
    $project = [IO.File]::ReadAllText([IO.Path]::Combine($root, 'pyproject.toml'))
    if ($project -notmatch '(?m)^version\s*=\s*"([^"]+)"') { throw 'Missing project version' }
    $Version = $Matches[1]
}
if ($Version -cnotmatch '\A[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)?\z') {
    throw "Invalid version: $Version"
}
$OutputDir = [IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir))
$name = "MaaUra-v$Version-portable"
$stage = [IO.Path]::Combine($OutputDir, $name)
$zip = "$stage.zip"
foreach ($path in @($stage, $zip, "$zip.sha256")) {
    if ([IO.File]::Exists($path) -or [IO.Directory]::Exists($path)) { throw "Output already exists: $path" }
}
$trees = 'src','assets\examples','docs','scripts'
foreach ($tree in $trees) {
    $source = [IO.Path]::Combine($root, $tree)
    if ($stage.StartsWith("$source\", [StringComparison]::OrdinalIgnoreCase)) { throw "Nested output: $stage" }
}
$blocked = '^(\.runtime|py_libs|\.git|__pycache__)$|\.(py[cod]|png|jpe?g|onnx|local\.json|sqlite3?|lock|pid)$'
function Copy-CleanItem($item, $dest) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Link: $item" }
    if ($item.Name -eq '__pycache__' -or $item.Name -match '\.py[cod]$') { return }
    if ($item.Name -match $blocked) { throw "Forbidden input: $item" }
    if ($item -is [IO.DirectoryInfo]) {
        [void][IO.Directory]::CreateDirectory($dest)
        foreach ($child in $item.GetFileSystemInfos()) {
            Copy-CleanItem $child ([IO.Path]::Combine($dest, $child.Name))
        }
    } else {
        [IO.File]::Copy($item.FullName, $dest)
    }
}
[void][IO.Directory]::CreateDirectory($OutputDir)
$stageDir = [IO.Directory]::CreateDirectory($stage)
$checkout = [IO.DirectoryInfo]::new($root)
$inputs = $trees + @('README.md','LICENSE','THIRD_PARTY.md','requirements.txt','pyproject.toml')
if ($IncludeExe -and [IO.File]::Exists([IO.Path]::Combine($root, 'MaaUra.exe'))) {
    $inputs += 'MaaUra.exe'
}
foreach ($relative in $inputs) {
    $item = $checkout.GetFileSystemInfos($relative)[0]
    if (!$item) { throw "Missing input: $relative" }
    Copy-CleanItem $item ([IO.Path]::Combine($stage, $relative))
}
$items = $stageDir.GetFileSystemInfos('*', [IO.SearchOption]::AllDirectories)
foreach ($item in $items) {
    if ($item.Name -match $blocked -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Forbidden staging entry: $item"
    }
}
if ($PSVersionTable.PSEdition -eq 'Desktop') {
    [void][Reflection.Assembly]::Load('System.IO.Compression.FileSystem, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089')
}
$archive = [IO.Compression.ZipFile]::Open($zip, 'Create')
try {
    foreach ($item in $items) {
        if ($item -is [IO.FileInfo]) {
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
$sha256 = [Security.Cryptography.SHA256]::Create()
try {
    $stream = [IO.File]::OpenRead($zip)
    try {
        $hash = ([BitConverter]::ToString($sha256.ComputeHash($stream)) -replace '-', '').ToLowerInvariant()
    } finally { $stream.Dispose() }
} finally { $sha256.Dispose() }
[IO.File]::WriteAllText("$zip.sha256", "$hash  $name.zip`n", [Text.Encoding]::ASCII)
"$hash  $name.zip"
