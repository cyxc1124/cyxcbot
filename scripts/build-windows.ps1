# Build CyxcBot Windows distribution (onedir + Playwright Chromium).
param(
    [string]$Version = "dev"
)

$ErrorActionPreference = "Stop"

Write-Host "=========================================="
Write-Host "CyxcBot Windows Build"
Write-Host "Version: $Version"
Write-Host "=========================================="

# Build web frontend
Write-Host "Building web frontend..."
Push-Location web
try {
    if (Test-Path package-lock.json) {
        node ../scripts/secure_npm.cjs ci
    } else {
        node ../scripts/secure_npm.cjs install
    }
    if ($LASTEXITCODE -ne 0) { throw "Web frontend build failed" }

    # Extract frontend versions for build-info.env (exact versions from lockfile)
    try {
        $lockJson = Get-Content -Raw package-lock.json | ConvertFrom-Json -AsHashtable
        $env:REACT_VERSION = $lockJson.packages.'node_modules/react'.version
        $env:TAILWIND_VERSION = $lockJson.packages.'node_modules/tailwindcss'.version
        Write-Host "Frontend versions: React $env:REACT_VERSION, Tailwind $env:TAILWIND_VERSION"
    } catch {
        Write-Warning "Failed to extract frontend versions from lockfile: $_"
    }
    node ../scripts/secure_npm.cjs run build
    if ($LASTEXITCODE -ne 0) { throw "Web frontend build failed" }
} finally {
    Pop-Location
}

# Python dependencies
Write-Host "Installing Python dependencies..."
python scripts/secure_pip.py install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed" }
python scripts/secure_pip.py install "pyinstaller==6.22.3" "tzdata==2026.6"
if ($LASTEXITCODE -ne 0) { throw "Packaging tool installation failed" }

Write-Host "Checking TLS trust policy..."
python -m pytest -q tests/test_aiohttp_tls.py tests/test_dependency_security.py tests/test_tls_policy.py tests/test_ca_chains.py tests/test_secure_pip.py tests/test_secure_npm.py
if ($LASTEXITCODE -ne 0) { throw "TLS trust regression checks failed" }

# Playwright browser (bundled into dist after PyInstaller)
Write-Host "Installing Playwright Chromium..."
# Runtime always launches channel="chromium" (full build); the headless shell is never used.
python scripts/playwright_install.py install --no-shell chromium
if ($LASTEXITCODE -ne 0) { throw "Playwright install failed" }
python -m pytest -q tests/test_browser_security.py tests/test_screenshot_lifecycle.py tests/test_douyin_qrcode_login.py tests/test_dynamic_timestamps.py
if ($LASTEXITCODE -ne 0) { throw "Browser TLS regression checks failed" }

# Build metadata (read by admin about page / startup logs)
$env:BUILD_VERSION = $Version
if (-not $env:GIT_COMMIT) {
    $env:GIT_COMMIT = (git rev-parse HEAD 2>$null)
    if (-not $env:GIT_COMMIT) { $env:GIT_COMMIT = "unknown" }
}
if (-not $env:BUILD_TIME) {
    $env:BUILD_TIME = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
}

# PyInstaller
Write-Host "Running PyInstaller..."
python -m PyInstaller --noconfirm cyxcbot.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$distDir = Join-Path "dist" "cyxcbot"

# Bundle only the runtime Chromium next to the executable (no headless shell, ffmpeg or unrelated cached browsers)
$browserPathScript = @'
from pathlib import Path
from playwright.sync_api import sync_playwright
from shared.security.playwright import configure_playwright_tls

configure_playwright_tls()
with sync_playwright() as playwright:
    print(Path(playwright.chromium.executable_path).parents[1])
'@
$chromiumSrc = python -X utf8 -c $browserPathScript
if ($LASTEXITCODE -ne 0) { throw "Playwright browser location lookup failed" }
$playwrightDst = Join-Path $distDir "ms-playwright"
if (Test-Path -LiteralPath $chromiumSrc) {
    Write-Host "Copying Playwright Chromium..."
    if (Test-Path $playwrightDst) { Remove-Item -Recurse -Force $playwrightDst }
    New-Item -ItemType Directory -Path $playwrightDst | Out-Null
    Copy-Item -Recurse -Force -LiteralPath $chromiumSrc -Destination $playwrightDst
    # Playwright uses winldd on Windows when it periodically re-validates browser DLL dependencies.
    Get-ChildItem -LiteralPath (Split-Path $chromiumSrc) -Directory -Filter "winldd-*" |
        Copy-Item -Recurse -Force -Destination $playwrightDst

    $chromeDir = Join-Path $playwrightDst (Split-Path $chromiumSrc -Leaf) "chrome-win64"
    # Headless automation never runs Chrome's installer, system services or PWA helpers.
    foreach ($helper in "setup.exe", "elevation_service.exe", "elevated_tracing_service.exe",
        "notification_helper.exe", "chrome_pwa_launcher.exe", "chrome_proxy.exe") {
        Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $chromeDir $helper)
    }
} else {
    throw "Playwright browsers not found at $chromiumSrc"
}

python scripts/check_tls_artifacts.py $distDir
if ($LASTEXITCODE -ne 0) { throw "Packaged CA bundle verification failed" }

# Include example env for first-time setup
Copy-Item -Force env.example (Join-Path $distDir "env.example")

# Write build metadata (loaded at runtime via pyi_rth_build_info)
$buildInfo = @(
    "BUILD_VERSION=$Version",
    "GIT_COMMIT=$($env:GIT_COMMIT)",
    "GIT_TAG=$($env:GIT_TAG)",
    "GIT_BRANCH=$($env:GIT_BRANCH)",
    "BUILD_TIME=$($env:BUILD_TIME)",
    "BUILD_NUMBER=$($env:BUILD_NUMBER)",
    "REACT_VERSION=$($env:REACT_VERSION)",
    "TAILWIND_VERSION=$($env:TAILWIND_VERSION)"
) -join "`n"
$buildInfo | Out-File -FilePath (Join-Path $distDir "build-info.env") -Encoding utf8NoBOM

# Create zip archive (SmallestSize is ~3% smaller than Compress-Archive's default level)
$zipName = "cyxcbot-windows-$Version.zip"
if (Test-Path $zipName) { Remove-Item -Force $zipName }
Write-Host "Creating archive: $zipName"
# .NET resolves relative paths against the process directory, not the PowerShell location.
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    (Resolve-Path -LiteralPath $distDir).ProviderPath, (Join-Path $PWD.ProviderPath $zipName),
    [System.IO.Compression.CompressionLevel]::SmallestSize, $true)

Write-Host "=========================================="
Write-Host "Build complete: $zipName"
Write-Host "Run: dist\cyxcbot\cyxcbot.exe"
Write-Host "=========================================="
