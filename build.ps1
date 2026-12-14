param([switch]$SideBySide, [switch]$TestOnly)
$ErrorActionPreference = "Stop"
$build = [IO.Directory]::CreateDirectory((Join-Path $PSScriptRoot ".build"))
$link = [IO.FileAttributes]::ReparsePoint
if ($build.Attributes -band $link) { throw "Refusing a linked build directory." }
$archive = Join-Path $build.FullName "packages.zip"
$id = [guid]::NewGuid().ToString("N")
$root = Join-Path $build.FullName "run-$id"
# 不使用 -Force，目录若已存在就停止。每次只清理本次已标记的目录。
$created = New-Item -ItemType Directory -Path $root
$marker = Join-Path $root ".owner"
$previousPath = $env:PYTHONPATH
$previousCache = $env:PYINSTALLER_CONFIG_DIR
$previousBytecode = $env:PYTHONDONTWRITEBYTECODE
$previousLocation = Get-Location
try {
    [IO.File]::WriteAllText($marker, $id)
    Set-Location -LiteralPath $PSScriptRoot
    $packages = Join-Path $root "packages"
    $env:PYTHONPATH = $packages
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $root "cache"
    $env:PYTHONDONTWRITEBYTECODE = "1"
    if (Test-Path -LiteralPath $archive -PathType Leaf) {
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $packages)
    } else {
        python -B -m pip install --disable-pip-version-check --no-compile --target $packages `
            --only-binary=:all: "pyinstaller==6.22.3" "pillow==13.0.0"
        if ($LASTEXITCODE -ne 0) { throw "Build dependency installation failed." }
        $fresh = Join-Path $root "packages.zip"
        [IO.Compression.ZipFile]::CreateFromDirectory($packages, $fresh)
        [IO.File]::Move($fresh, $archive)
    }
    if (-not (Test-Path -LiteralPath (Join-Path $packages "PyInstaller") -PathType Container) -or
        -not (Test-Path -LiteralPath (Join-Path $packages "PIL") -PathType Container)) {
        throw "Invalid build dependency archive."
    }
    if ($TestOnly) {
        python -B -m unittest discover -s tests
        if ($LASTEXITCODE -ne 0) { throw "Tests failed." }
        python -B main.py --self-test
        if ($LASTEXITCODE -ne 0) { throw "Self-test failed." }
        return
    }

    $icon = Join-Path $PSScriptRoot "ocs_proxy/app.ico"
    $appName = "OCS本地题库"
    $fileName = if ($SideBySide) { "$appName-优化版" } else { $appName }
    $versionFile = Join-Path $root "app.version"
    $stamp = Get-Date
    $fileVersion = "$($stamp.Year).$($stamp.Month).$($stamp.Day).$($stamp.Hour * 100 + $stamp.Minute)"
    [IO.File]::WriteAllText($versionFile, @"
VSVersionInfo(ffi=FixedFileInfo(filevers=($($fileVersion.Replace('.', ',')))), kids=[
    StringFileInfo([StringTable('080404B0', [
        StringStruct('FileVersion', '$fileVersion'),
        StringStruct('FileDescription', '$appName'),
        StringStruct('ProductName', '$appName'),
        StringStruct('InternalName', '$appName'),
        StringStruct('OriginalFilename', '$fileName.exe')])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])])
"@)
    $dist = Join-Path $root "dist"
    python -B -m PyInstaller --onefile --windowed --noconfirm --noupx --log-level WARN `
        --name $fileName --version-file $versionFile --icon $icon --add-data "$icon;ocs_proxy" `
        --specpath $root --distpath $dist --workpath (Join-Path $root "work") (Join-Path $PSScriptRoot "main.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
    $output = Join-Path $PSScriptRoot "$fileName.exe"
    [IO.File]::Move((Join-Path $dist "$fileName.exe"), $output, $true)
    Write-Output $output
} finally {
    $env:PYTHONPATH = $previousPath
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    $env:PYTHONDONTWRITEBYTECODE = $previousBytecode
    Set-Location -LiteralPath $previousLocation.Path
    $build.Refresh()
    $created.Refresh()
    if (($build.Attributes -band $link) -or ($created.Attributes -band $link) -or
        $created.FullName -cne $root -or $created.Parent.FullName -cne $build.FullName -or
        $created.Name -cne "run-$id" -or
        (Get-ChildItem -LiteralPath $root -Force -Recurse -Attributes ReparsePoint | Select-Object -First 1) -or
        [IO.File]::ReadAllText($marker) -cne $id) {
        throw "Unsafe temporary directory, cleanup skipped: $root"
    }
    Remove-Item -LiteralPath $root -Recurse -Force
}
