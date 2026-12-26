param(
    [Parameter(Mandatory)][ValidateSet('detect', 'install', 'uninstall')][string]$Action,
    [switch]$DryRun,
    [string]$Python = 'python'
)
$ErrorActionPreference = 'Stop'
# Keep the launcher-selected executable intact across different Windows code pages.
$interpreterJson = & $Python -c 'import json, sys
if sys.version_info < (3, 10):
    sys.exit(1)
print(json.dumps(sys.executable))'
if ($LASTEXITCODE -ne 0 -or !$interpreterJson) { throw 'Python 3.10 or newer is required; pass -Python with its executable path.' }
$interpreter = ConvertFrom-Json -InputObject $interpreterJson
$arguments = @('-X', 'utf8', '-B', (Join-Path $PSScriptRoot 'lifecycle.py'), $Action)
if ($DryRun) { $arguments += '--dry-run' }
& $interpreter @arguments
exit $LASTEXITCODE
