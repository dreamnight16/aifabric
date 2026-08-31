# =============================================================================
# aifabric.ps1  —  Convenience launcher for `aifabric serve`
# =============================================================================
#
# PURPOSE
#   A thin, machine-agnostic wrapper that:
#     1) sets NO_PROXY for localhost + the overlay/loopback fabric, and
#     2) runs `python -m aifabric serve` from this file's own directory,
#        preferring a local virtualenv if one exists.
#
# PROXY BYPASS — READ THIS FIRST
#   The NO_PROXY mutation below is a CONVENIENCE ONLY, and it is deliberately
#   paper-thin. The real proxy-bypass belongs in the CODE, not in this file:
#   every HTTP client in aifabric (backends, the node-agent, the gateway's
#   outbound calls) must be built with `trust_env=False` so a user's ambient
#   HTTP(S)_PROXY / NO_PROXY environment can never hijack in-cluster traffic
#   (loopback, peers, announce/metrics/health endpoints). This wrapper only
#   masks the problem for the single shot of python you launch from this shell;
#   it does not cover subprocesses, other shells, or daemonized processes.
#
# SCOPE / PORTABILITY
#   This launcher ships in the public repo and therefore must stay generic:
#   no private IPs, no hostnames, no hardware model names, no proxy ports.
#   The overlay range below is the CGNAT block used by common VPN/mesh
#   fabrics; adjust it to your fabric's CIDR rather than hardcoding a site.
#
# =============================================================================

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0

# --- Resolve the project root (this script lives at the repo root) -----------
$Root = $PSScriptRoot
Set-Location -LiteralPath $Root

# --- Select the Python interpreter, preferring an existing virtualenv --------
# Windows venv layout:  <root>\.venv\Scripts\python.exe
# POSIX venv layout:    <root>\.venv\bin\python
$VenvPython = $null
foreach ($candidate in @(
        (Join-Path $Root '.venv\Scripts\python.exe'),
        (Join-Path $Root '.venv\bin\python'))) {
    if (Test-Path -LiteralPath $candidate) {
        $VenvPython = $candidate
        break
    }
}
$Python = if ($VenvPython) { $VenvPython } else { 'python' }

# --- Proxy bypass for localhost + overlay/loopback ---------------------------
# Convenience only (see the comment block above). NOT the authoritative fix;
# the authoritative bypass is trust_env=False inside the aifabric code.
$ByPass = @(
    'localhost',
    '127.0.0.1',
    '::1',
    '0.0.0.0',
    # CGNAT block used by overlay / mesh / tailnet loopback fabrics.
    # Substitute your fabric's CIDR (e.g. 10.0.0.0/8, 192.168.0.0/16) as
    # needed; never bake a site-specific address into a public repo.
    '100.64.0.0/10'
)

$Existing = @()
if ($env:NO_PROXY) { $Existing += ($env:NO_PROXY -split ',' | ForEach-Object { $_.Trim() }) }
if ($env:no_proxy) { $Existing += ($env:no_proxy -split ',' | ForEach-Object { $_.Trim() }) }

$Merged = (@($Existing + $ByPass) | Select-Object -Unique) -join ','
$env:NO_PROXY = $Merged
$env:no_proxy  = $Merged

Write-Host "[aifabric] launching gateway from $Root"
Write-Host "[aifabric] python     : $Python"
Write-Host "[aifabric] NO_PROXY   : $Merged"

# --- Run the gateway ---------------------------------------------------------
& $Python -m aifabric serve
exit $LASTEXITCODE
