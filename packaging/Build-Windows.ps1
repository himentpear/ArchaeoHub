param([Parameter(Mandatory=$true)][string]$OutputDirectory)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$output=[IO.Path]::GetFullPath($OutputDirectory)
if(Test-Path -LiteralPath $output){throw 'Use a new output directory'}
New-Item -ItemType Directory -Path $output | Out-Null
$zip=Join-Path $output 'client.zip'
$entries=@('src','scripts','assets','configs','Start-ArchaeoHub.ps1','Start-ArchaeoHub.cmd','README.md','requirements.txt')|ForEach-Object{Join-Path $root $_}
Compress-Archive -LiteralPath $entries -DestinationPath $zip -CompressionLevel Optimal
$csc=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$exe=Join-Path $output 'ArchaeoHub-0.1.0-preview.1-Windows-x64-Setup.exe'
& $csc /nologo /target:winexe /platform:anycpu "/out:$exe" /r:System.Windows.Forms.dll /r:Microsoft.CSharp.dll /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll "/resource:$zip,client.zip" (Join-Path $PSScriptRoot 'Setup.cs')
if($LASTEXITCODE -ne 0){throw "csc failed ($LASTEXITCODE)"}
$hash=(Get-FileHash -Algorithm SHA256 -LiteralPath $exe).Hash.ToLowerInvariant()
Set-Content -Encoding ascii -LiteralPath (Join-Path $output 'SHA256SUMS.txt') -Value ($hash+'  '+[IO.Path]::GetFileName($exe))
Write-Output $exe