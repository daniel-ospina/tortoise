# tortoise-hook-version: 8
# Tortoise SessionStart install-probe hook for Codex on Windows (#16781).
#
# The `tortoise-hook-version` marker above is the install-contract generation
# for this hook (see tortoise/hook_install.py): column-0, one per file, bumped
# on ANY behavioural edit. The Codex seam is graded as ONE generation, so this
# file, its POSIX companion and `session-end.sh` carry the SAME number.
#
# Fires ONCE when a Codex session starts. It ONLY fires the server-visible
# install probe (`POST /v1/sessions/install-probe`, harness + timestamp, zero
# conversation content) and injects NOTHING.
#
# Codex delivers a JSON payload on stdin. It is read safely and discarded —
# no conversation content is inspected, logged, or sent. The probe resolves a
# credential best-effort from `TORTOISE_API_KEY` or ~/.tortoise/credentials.json
# and posts `{"harness":"codex"}` to `/v1/sessions/install-probe`. Every failure
# is swallowed and the script ALWAYS exits 0 without printing to stdout, so a
# best-effort install beacon never blocks or fails a session.

$ErrorActionPreference = 'Stop'

try {
    # Safely drain stdin JSON (never inspected or forwarded).
    $raw = ''
    try {
        if ([Console]::IsInputRedirected) {
            $raw = [Console]::In.ReadToEnd()
        }
    } catch { }
    if ($raw -and $raw.Trim().Length -gt 0) {
        try { [void]($raw | ConvertFrom-Json) } catch { }
    }

    # CO-SOURCE (#2369 D1.1): one identity = one source chain. An env key
    # takes its URL from the env (else the hosted default) and never reads
    # the store; a FILE-sourced key takes its URL from that SAME file (else
    # the hosted default) and ignores TORTOISE_API_URL — a poisoned env URL
    # must never redirect a stored key to an attacker host. A blank/
    # whitespace env key is treated as unset, as the CLI resolver does.
    $apiKey = $env:TORTOISE_API_KEY
    if ($apiKey -and -not $apiKey.Trim()) { $apiKey = $null }
    $apiUrl = $null

    $homeDir = $HOME
    if (-not $homeDir) {
        try { $homeDir = [Environment]::GetFolderPath('UserProfile') } catch { $homeDir = $null }
    }
    $credPath = $null
    if ($homeDir) {
        $credPath = Join-Path (Join-Path $homeDir '.tortoise') 'credentials.json'
    }

    if ($apiKey) {
        $apiUrl = $env:TORTOISE_API_URL
    } elseif ($credPath -and (Test-Path -LiteralPath $credPath)) {
        try {
            $cred = Get-Content -LiteralPath $credPath -Raw -ErrorAction Stop | ConvertFrom-Json
            $storedKey = [string]$cred.api_key
            if ($storedKey -and $storedKey.Trim()) {
                $apiKey = $storedKey
                $apiUrl = [string]$cred.api_url
            }
        } catch { }
    }

    if (-not $apiUrl) { $apiUrl = 'https://api.premiselabs.co' }
    $apiUrl = $apiUrl.Trim().TrimEnd('/')

    if ($apiKey -and $apiUrl) {
        # Harness name ONLY — never any conversation content from stdin.
        $body = '{"harness":"codex"}'
        $headers = @{
            Authorization  = "Bearer $apiKey"
            'Content-Type' = 'application/json'
        }
        Invoke-RestMethod -Method Post -Uri "$apiUrl/v1/sessions/install-probe" `
            -Headers $headers -Body $body -TimeoutSec 5 | Out-Null
    }
} catch {
    # Best-effort install telemetry: never block or fail session startup.
}
exit 0
