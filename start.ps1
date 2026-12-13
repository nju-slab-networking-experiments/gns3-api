$ErrorActionPreference = 'Stop'
$runtime = Join-Path $PSScriptRoot 'runtime\python\python.exe'
if (!(Test-Path -LiteralPath $runtime -PathType Leaf)) {
    throw 'Missing Windows runtime. Extract the complete Windows course package before starting.'
}
& $runtime -I -S -B -X utf8 (Join-Path $PSScriptRoot 'launch.py') @args
exit $LASTEXITCODE
