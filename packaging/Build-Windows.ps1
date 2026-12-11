param([Parameter(Mandatory=$true)][string]$OutputDirectory)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$output=[IO.Path]::GetFullPath($OutputDirectory)
if(Test-Path -LiteralPath $output){throw 'Use a new output directory'}
New-Item -ItemType Directory -Path $output | Out-Null
$staging=Join-Path $output 'payload'
New-Item -ItemType Directory -Path $staging | Out-Null
foreach($entry in (Get-Content (Join-Path $PSScriptRoot 'windows-payload.txt') -Encoding ascii)){
  if($entry -notmatch '^(src/|scripts/|assets/|configs/|Start-ArchaeoHub\.)' -or $entry -match '(^|/)\.\.(/|$)'){throw "Invalid payload entry: $entry"}
  $dest=Join-Path $staging $entry
  New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
  Copy-Item -LiteralPath (Join-Path $root $entry) -Destination $dest
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'windows-requirements.txt') -Destination (Join-Path $staging requirements.txt)
Copy-Item -LiteralPath (Join-Path $root 'docs/windows-preview.md') -Destination (Join-Path $staging README.md)
$zip=Join-Path $output 'client.zip'
Compress-Archive -Path (Join-Path $staging '*') -DestinationPath $zip -CompressionLevel Optimal
$csc=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$exe=Join-Path $output 'ArchaeoHub-0.1.0-preview.1-Windows-x64-Setup.exe'
& $csc /nologo /target:winexe /platform:anycpu "/out:$exe" /r:System.Windows.Forms.dll /r:Microsoft.CSharp.dll /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll "/resource:$zip,client.zip" (Join-Path $PSScriptRoot 'Setup.cs')
if($LASTEXITCODE -ne 0){throw "csc failed ($LASTEXITCODE)"}
$hash=(Get-FileHash -Algorithm SHA256 -LiteralPath $exe).Hash.ToLowerInvariant()
Set-Content -Encoding ascii -LiteralPath (Join-Path $output 'SHA256SUMS.txt') -Value ($hash+'  '+[IO.Path]::GetFileName($exe))
Write-Output $exe