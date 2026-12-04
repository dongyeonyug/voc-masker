param([int]$Port = 8777, [switch]$Restart)
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$pythonPath = Join-Path $projectRoot 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw "Python environment missing: $pythonPath" }
$occupied = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if ($occupied) {
    if ($Restart) {
        $identity = Invoke-RestMethod "http://127.0.0.1:$Port/api/health"
        if ([System.IO.Path]::GetFullPath($identity.project_dir) -ne [System.IO.Path]::GetFullPath($projectRoot)) {
            throw "Port $Port belongs to a different project: $($identity.project_dir). Stop that server in its own terminal."
        }
        foreach ($listener in $occupied) { Stop-Process -Id $listener.OwningProcess -ErrorAction Stop }
    } else {
    Write-Host "Port $Port is already in use. Check http://127.0.0.1:$Port/api/health for project_dir and review_ui."
    throw 'Stop the old server in its terminal before restarting. No random fallback port is used.'
    }
}
Push-Location (Join-Path $projectRoot 'frontend')
try {
    & npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
} finally { Pop-Location }
Write-Host "Project: $projectRoot"
Write-Host "Spreadsheet review: http://127.0.0.1:$Port/"
Push-Location (Join-Path $projectRoot 'backend')
try {
    & $pythonPath -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port $Port
} finally { Pop-Location }
