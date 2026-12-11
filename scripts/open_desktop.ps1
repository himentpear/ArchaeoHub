param([ValidateRange(1024,65535)][int]$Port = 18914)
$ErrorActionPreference = 'Stop'
$url = "http://127.0.0.1:$Port/"
$view = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 4
if ($view.Content -notmatch 'catalog-desktop\.css') {
  throw "The ArchaeoHub Desktop catalog is not available at $url."
}
$browser = @(
  "$([Environment]::GetFolderPath('ProgramFilesX86'))\Microsoft\Edge\Application\msedge.exe",
  "$([Environment]::GetFolderPath('ProgramFiles'))\Microsoft\Edge\Application\msedge.exe",
  "$([Environment]::GetFolderPath('ProgramFiles'))\Google\Chrome\Application\chrome.exe"
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (!$browser) { throw 'Microsoft Edge or Google Chrome is required for the desktop window.' }
Start-Process -FilePath $browser -ArgumentList "--app=$url"