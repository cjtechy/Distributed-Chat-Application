# Quick HTTP smoke benchmark using hey (optional).
# Install hey: go install github.com/rakyll/hey@latest
#
# Usage:
#   .\test\http-smoke.ps1
#   .\test\http-smoke.ps1 -BaseUrl http://127.0.0.1:8000 -Concurrency 100

param(
    [string]$BaseUrl = "http://127.0.0.1:8000",
    [int]$Concurrency = 50,
    [int]$Requests = 2000
)

Write-Host "==> GET /v1/health ($Requests requests, $Concurrency concurrent)"
hey -n $Requests -c $Concurrency "$BaseUrl/v1/health"

Write-Host "`n==> Guest sign-in + GET /v1/messages"
$suffix = Get-Random -Maximum 99999999
$bytes = New-Object byte[] 32
$random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
try { $random.GetBytes($bytes) } finally { $random.Dispose() }
$secret = -join ($bytes | ForEach-Object { $_.ToString("x2") })
$captcha = Invoke-RestMethod -Uri "$BaseUrl/v1/captcha"
$captchaPath = Join-Path ([System.IO.Path]::GetTempPath()) ("chat-captcha-" + $captcha.id + ".png")
[System.IO.File]::WriteAllBytes($captchaPath, [Convert]::FromBase64String($captcha.image))
$captchaAnswer = Read-Host "Open $captchaPath and enter the CAPTCHA"
$guestBody = @{ secret = $secret; accepted_terms_version = "v2"; captcha_id = $captcha.id; captcha_answer = $captchaAnswer } | ConvertTo-Json
$guest = Invoke-RestMethod -Method POST -Uri "$BaseUrl/v1/guest" -ContentType "application/json" -Body $guestBody
$token = $guest.access_token
$groupBody = @{ name = "Smoke $suffix" } | ConvertTo-Json
$group = Invoke-RestMethod -Method POST -Uri "$BaseUrl/v1/groups" -Headers @{ Authorization = "Bearer $token" } -ContentType "application/json" -Body $groupBody
hey -n 1000 -c $Concurrency -H "Authorization: Bearer $token" "$BaseUrl/v1/messages?group_id=$($group.id)"
