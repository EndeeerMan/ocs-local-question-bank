$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$build = Join-Path $PSScriptRoot ".build"
$packages = Join-Path $build "packages"
if (-not (Test-Path -LiteralPath (Join-Path $packages "PyInstaller")) -or
    -not (Test-Path -LiteralPath (Join-Path $packages "PIL"))) {
    python -m pip install --disable-pip-version-check --target $packages --only-binary=:all: "pyinstaller==6.22.3" "pillow==13.0.0"
    if ($LASTEXITCODE -ne 0) { throw "Build dependency installation failed." }
}
$env:PYTHONPATH = $packages
$icon = Join-Path $PSScriptRoot "app.ico"
$appName = "OCS本地题库"
$versionFile = Join-Path $build "app.version"
$stamp = Get-Date
$fileVersion = "$($stamp.Year).$($stamp.Month).$($stamp.Day).$($stamp.Hour * 100 + $stamp.Minute)"
[IO.File]::WriteAllText($versionFile, @"
VSVersionInfo(ffi=FixedFileInfo(filevers=($($fileVersion.Replace('.', ',')))), kids=[
    StringFileInfo([StringTable('080404B0', [
        StringStruct('FileVersion', '$fileVersion'),
        StringStruct('FileDescription', '$appName'),
        StringStruct('ProductName', '$appName'),
        StringStruct('InternalName', '$appName'),
        StringStruct('OriginalFilename', '$appName.exe')])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])])
"@)
$env:PYINSTALLER_CONFIG_DIR = Join-Path $build "cache"
python -B -m PyInstaller --onefile --windowed --noconfirm --noupx --log-level WARN `
    --name $appName --version-file $versionFile --icon $icon --add-data "$icon;." `
    --specpath $build --distpath $PSScriptRoot --workpath (Join-Path $build "work") (Join-Path $PSScriptRoot "main.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
Write-Output (Join-Path $PSScriptRoot "$appName.exe")
