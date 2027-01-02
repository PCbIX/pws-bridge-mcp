# Fix Low integrity label on pws-bridge-mcp's venv.
#
# The DSH workspace is often marked Low Mandatory Level. A .venv created under
# it inherits that label; Python and PWS launched by that MCP then run at Low
# integrity, and PWS cloud login fails even though the account/password and
# network are fine. Medium integrity restores login and still allows the MCP
# server to inject pws_probe.dll into its own PWS child.
param(
    [string]$Venv = (Join-Path $PSScriptRoot '..\..\mcp-servers\pws-bridge-mcp\.venv')
)
$ErrorActionPreference = 'Stop'
$resolved = (Resolve-Path -LiteralPath $Venv).Path
Write-Output "Setting Medium Mandatory Level on $resolved (recursive)..."
& icacls $resolved /setintegritylevel '(OI)(CI)Medium' /T /C /Q
if ($LASTEXITCODE -ne 0) { throw "icacls failed: $LASTEXITCODE" }
$python = Join-Path $resolved 'Scripts\python.exe'
$check = & $python -c "import subprocess; print(''.join(l for l in subprocess.check_output(['whoami','/groups']).decode('mbcs','replace').splitlines(True) if 'Mandatory Label' in l))"
if ($LASTEXITCODE -ne 0) { throw "python integrity check failed: $LASTEXITCODE" }
$checkText = ($check -join ' ')
if ($checkText -notmatch 'Medium Mandatory Level' -and $checkText -notmatch 'S-1-16-8192') {
    throw "Unexpected integrity after label change: $checkText"
}
Write-Output 'OK: pws-bridge-mcp venv Python runs at Medium Mandatory Level.'
