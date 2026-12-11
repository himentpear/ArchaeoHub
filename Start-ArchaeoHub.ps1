param(
 [string]$PythonExe,
 [string]$Library = (Join-Path $env:LOCALAPPDATA 'ArchaeoHub\library'),
 [string]$Runtime = (Join-Path $PSScriptRoot 'runtime'),
 [ValidateRange(1024,65535)][int]$Port = 18914,
 [switch]$NoBrowser,
 [string]$Wheelhouse
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$venv = Join-Path $Runtime 'Scripts\python.exe'
$marker = Join-Path $Runtime '.packages-ready'
if (!(Test-Path -LiteralPath $marker)) {
  if (!$PythonExe) {
    $pycmd = Get-Command py.exe -ErrorAction SilentlyContinue
    foreach ($v in '3.13','3.12','3.11') {
      if(!$pycmd){break}
      $candidate = & $pycmd.Source ("-"+$v) -c "import sys; print(sys.executable)" 2>$null
      if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath $candidate)) { $PythonExe=$candidate; break }
    }
  }
  if (!$PythonExe) {
    $candidate = Get-Command python.exe -ErrorAction SilentlyContinue
    if($candidate -and $candidate.Source -notmatch '\\WindowsApps\\'){ $PythonExe=$candidate.Source }
  }
  if (!$PythonExe) { throw 'Install 64-bit Python 3.11-3.13 from https://www.python.org/downloads/windows/ and rerun the app.' }
  & $PythonExe -c "import struct,sys; raise SystemExit(not ((3,11)<=sys.version_info[:2]<=(3,13) and struct.calcsize('P')==8))"
  if ($LASTEXITCODE -ne 0) { throw '64-bit Python 3.11-3.13 is required.' }
  & $PythonExe -m venv $Runtime
  if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment creation failed.' }
  $index=@('--index-url','https://pypi.org/simple')
  if($Wheelhouse){$index=@('--no-index','--find-links',$Wheelhouse)}
  & $venv -m pip --isolated --disable-pip-version-check install --only-binary ':all:' --no-input @index -r (Join-Path $PSScriptRoot 'requirements.txt')
  if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed. Check internet/storage and rerun.' }
  & $venv -c 'import src.server, fitz; from rapidocr import RapidOCR'
  if ($LASTEXITCODE -ne 0) { throw 'Dependency import failed.' }
  Set-Content -LiteralPath $marker -Value 'ArchaeoHub 0.1.0-preview.1' -Encoding ascii
}
if(!(Test-Path -LiteralPath $venv)) { throw 'The isolated runtime is incomplete; reinstall this preview version.' }
New-Item -ItemType Directory -Path $Library -Force | Out-Null
$env:PYTHONNOUSERSITE='1'
if(Test-Path Env:PYTHONPATH){Remove-Item Env:PYTHONPATH}
if(Test-Path Env:PYTHONHOME){Remove-Item Env:PYTHONHOME}
$url="http://127.0.0.1:$Port/"
if (!$NoBrowser) {
  Start-Job -ArgumentList $Port,$PSScriptRoot -ScriptBlock {
    param($port,$root)
    $deadline=[DateTime]::UtcNow.AddSeconds(30)
    while([DateTime]::UtcNow -lt $deadline){
      try {
        $r=Invoke-WebRequest "http://127.0.0.1:$port/" -UseBasicParsing -TimeoutSec 1
        if($r.Content -match 'catalog-desktop\.css'){
          try { & (Join-Path $root 'scripts\open_desktop.ps1') -Port $port -ErrorAction Stop }
          catch { Start-Process "http://127.0.0.1:$port/" }
          return
        }
      } catch {}
      Start-Sleep -Milliseconds 400
    }
  } | Out-Null
}
Write-Host "ArchaeoHub: $url (Ctrl+C stops the app)"
& $venv (Join-Path $PSScriptRoot 'scripts\serve_library.py') --library $Library --port $Port
exit $LASTEXITCODE