$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
    throw "Windows .NET Framework C# compiler not found: $compiler"
}
$output = Join-Path $repo 'package.exe'
& $compiler /nologo /target:exe /optimize+ "/out:$output" (Join-Path $PSScriptRoot 'package_launcher.cs')
exit $LASTEXITCODE
