# Starts AI CodeGuard (Plan 1 backend) on http://127.0.0.1:8000
# First run: creates backend/.env (random JWT secret + your admin password hash).
# Usage:  powershell -ExecutionPolicy Bypass -File D:/codeguard/start.ps1
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location "$root/backend"
$py = "./.venv/Scripts/python.exe"
if (-not (Test-Path $py)) { throw "Virtualenv not found at backend/.venv - see backend/README.md (setup)." }

Write-Host "Starting Postgres..."
docker compose -f "$root/docker-compose.yml" up -d postgres
if ($LASTEXITCODE -ne 0) { throw "docker compose failed - is Docker Desktop running?" }
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    docker compose -f "$root/docker-compose.yml" exec -T postgres pg_isready -U codeguard *> $null
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 2
}
if (-not $ready) { throw "Postgres did not become ready in time." }

if (-not (Test-Path ".env")) {
    Write-Host "First run: creating backend/.env"
    $plain = $env:CODEGUARD_ADMIN_PASSWORD
    if (-not $plain) {
        $secure = Read-Host "Choose an admin password (max 72 bytes)" -AsSecureString
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
    }
    if (-not $plain) { throw "A password is required." }
    $jwt = (& $py -c "import secrets;print(secrets.token_hex(32))").Trim()
    $env:CG_PW = $plain
    $hash = (& $py -c "import os;from app.auth import hash_password;print(hash_password(os.environ['CG_PW']))").Trim()
    Remove-Item Env:CG_PW
    if ($LASTEXITCODE -ne 0 -or -not $hash) { throw "Could not hash the password." }
    $lines = @("JWT_SECRET=$jwt", "ADMIN_PASSWORD_HASH=$hash")
    Set-Content -Path ".env" -Value $lines -Encoding ascii
}

Write-Host "Applying database migrations..."
& $py -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw "Migrations failed." }

# PR review worker: only when GITHUB_TOKEN is set in backend/.env (the value is never printed).
$hasToken = $false
foreach ($line in (Get-Content ".env")) {
    if ($line -match '^\s*GITHUB_TOKEN\s*=\s*(.*)$') {
        $val = $Matches[1].Trim().Trim('"').Trim("'")
        if ($val) { $hasToken = $true }
    }
}
$worker = $null
if ($hasToken) {
    Write-Host "Starting the PR review worker (logs: backend/worker.log)"
    $wargs = @{
        FilePath = (Resolve-Path $py).Path; ArgumentList = @("-m", "app.worker")
        WorkingDirectory = (Get-Location).Path; WindowStyle = "Hidden"; PassThru = $true
        RedirectStandardOutput = (Join-Path (Get-Location).Path "worker.out.log")
        RedirectStandardError = (Join-Path (Get-Location).Path "worker.log")
    }
    $worker = Start-Process @wargs
} else {
    Write-Host "GITHUB_TOKEN is not set in backend/.env: PR review worker skipped (PR review disabled)."
}

Write-Host "AI CodeGuard is starting on http://127.0.0.1:8000  (Ctrl+C to stop)"
try {
    & $py -m uvicorn app.main:app --host 127.0.0.1 --port 8000
} finally {
    if ($worker) {
        # Kill the whole tree: the venv python.exe may be a launcher stub with a child interpreter.
        try { & taskkill /PID $worker.Id /T /F *> $null } catch { }
        $global:LASTEXITCODE = 0
    }
}
