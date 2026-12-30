$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$guiUrl = "http://localhost:6080/vnc.html?autoconnect=true&resize=scale&cache_bust=$([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())"

if (-not (Test-Path ".env")) {
    throw "Missing .env. Copy scraper.env.example to .env and set EXPRESSVPN_ACTIVATION_CODE."
}
$activationLine = Get-Content ".env" | Where-Object { $_ -match '^\s*EXPRESSVPN_ACTIVATION_CODE\s*=' } | Select-Object -Last 1
$activationCode = if ($activationLine) { (($activationLine -replace '^\s*EXPRESSVPN_ACTIVATION_CODE\s*=\s*', '').Trim()).Trim('"', "'") } else { "" }
if ([string]::IsNullOrWhiteSpace($activationCode) -or $activationCode -eq "your_activation_code_here") {
    throw "EXPRESSVPN_ACTIVATION_CODE is missing or empty in .env; refusing to start Docker."
}

Write-Host "Starting ExpressVPN container..."
docker compose up -d expressvpn *> $null
Write-Host "Waiting for ExpressVPN to connect..."

$connected = $false
for ($attempt = 1; $attempt -le 36; $attempt++) {
    $status = docker exec expressvpn expressvpnctl --timeout 5 status 2>&1
    if ($status -match "(?m)^Connected") {
        $connected = $true
        break
    }

    if ($status -match '(?i)requires a logged in account|not logged in|not activated') {
        Start-Sleep -Seconds 10
        continue
    }

    docker exec expressvpn expressvpnctl --timeout 5 connect 2>$null | Out-Null
    Start-Sleep -Seconds 10
}

if (-not $connected) {
    throw "ExpressVPN did not connect. Check the activation code in .env."
}

docker exec expressvpn sh -c "ps | grep -v grep | grep -q vpn-rotator"
if ($LASTEXITCODE -ne 0) {
    docker exec -d expressvpn sh /vpn-rotator.sh | Out-Null
}

docker compose up -d --build --wait --wait-timeout 60 poe_scraper_gui

Start-Process $guiUrl
Write-Host "Scraper GUI opened. Choose categories in the GUI and click Start."
