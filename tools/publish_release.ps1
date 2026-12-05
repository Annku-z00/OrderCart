<#
.SYNOPSIS
    Publish the current portable OrderCart build to the public GitHub Releases
    repository used by the in-app updater.

.DESCRIPTION
    This is the seller-side release step.  It never pushes source code and
    never commits a build into git history: the only things uploaded are the
    pipeline's archives and dist\SHA256SUMS.txt, as assets of a GitHub Release.

    Both archive names ship, because installs older than 2.3.0 only accept the
    second one:

      dist\OrderCart_v<APP_VERSION>_Win64.zip      one OrderCart/ root
      dist\OrderCart_Portable_v<APP_VERSION>.zip   same payload, the legacy
                                                   OrderCart_Portable/ root

    The script:
      1. Reads APP_VERSION from updater.py (the same source of truth used by
         build_pipeline/build.ps1).
      2. Finds the versioned archives (or falls back to the unversioned
         OrderCart_Portable.zip and copies it to the versioned name).
      3. Computes each archive's SHA-256, rejects a checksum file that
         disagrees with a file, and rewrites SHA256SUMS.txt with one line per
         archive (the in-app updater looks the asset up by name).
      4. Validates that each ZIP looks like the protected portable payload and
         does not contain first-party source, config.yaml, tests or .git.
      5. Checks gh is installed and authenticated, and that
         Annku-z00/OrderCart-Updates exists and is public.  A missing repo is
         created with --public --add-readme (zero source code).
      6. Publishes v<APP_VERSION> with gh release create, replacing an existing
         release only when -Force is passed (-Append uploads the missing assets
         into the existing release instead).
      7. Queries the live GitHub Releases API and prints the tag, asset names
         and browser_download_url values the updater will read.

.PARAMETER Notes
    Release notes.  Defaults to "Release v<APP_VERSION>".

.PARAMETER Force
    Delete an existing release and tag for this version before publishing.

.PARAMETER Append
    Upload the archives and checksum into an existing release instead of
    deleting and republishing it.

.EXAMPLE
    .\tools\publish_release.ps1

.EXAMPLE
    .\tools\publish_release.ps1 -Notes "Fix duplicate crop handling" -Force

.EXAMPLE
    .\tools\publish_release.ps1 -Append
#>
[CmdletBinding()]
param(
    [string]$Notes = "",
    [switch]$Force,
    [switch]$Append
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Definition)
Set-Location $Root

$UpdaterPath = Join-Path $Root "updater.py"
$DistDir = Join-Path $Root "dist"
$Repo = "Annku-z00/OrderCart-Updates"
$SumsName = "SHA256SUMS.txt"
$UserAgent = "OrderCart-Publisher"

function Fail([string]$Message) {
    Write-Host ""
    Write-Host "*** $Message ***" -ForegroundColor Red
    exit 1
}

function Read-UpdaterConstant([string]$Name) {
    if (-not (Test-Path -LiteralPath $UpdaterPath)) {
        Fail "updater.py was not found at $UpdaterPath"
    }
    $match = Select-String -Path $UpdaterPath -Pattern ("^" + [regex]::Escape($Name) + "\s*=\s*['""]([^'""]+)['""]") |
        Select-Object -First 1
    if (-not $match) {
        Fail "Could not read $Name from updater.py"
    }
    return $match.Matches[0].Groups[1].Value
}

function Read-ChecksumEntries([string]$Path) {
    $entries = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $entries
    }
    foreach ($line in Get-Content -LiteralPath $Path) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $parts = $trimmed -split "\s+", 2
        if ($parts.Count -ne 2) { continue }
        if ($parts[0] -notmatch "^[0-9a-fA-F]{64}$") { continue }
        $name = [System.IO.Path]::GetFileName($parts[1].Trim().TrimStart("*"))
        if ($name) {
            $entries[$name] = $parts[0].ToLowerInvariant()
        }
    }
    return $entries
}

function Test-PortablePayload([string]$ZipPath, [string]$Version) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem

    $archive = $null
    try {
        $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
        $names = @($archive.Entries | ForEach-Object { $_.FullName.Replace("\", "/") })

        if ($names.Count -eq 0) {
            Fail "The update ZIP is empty: $ZipPath"
        }

        # Accept both the current release layout (``OrderCart/``) and the legacy
        # one (``OrderCart_Portable/``): the in-app updater unwraps whichever
        # single root folder the archive carries.
        $roots = @($names | ForEach-Object { ($_ -split "/")[0] } | Sort-Object -Unique)
        if ($roots.Count -ne 1 -or ($roots[0] -ne "OrderCart" -and $roots[0] -ne "OrderCart_Portable")) {
            Fail ("The ZIP must have one OrderCart/ (or OrderCart_Portable/) root folder, found: {0}" -f ($roots -join ", "))
        }
        $root = $roots[0]
        if (-not ($names -contains "$root/OrderCart.exe")) {
            Fail "The ZIP has no $root/OrderCart.exe"
        }
        $internalFiles = @($names | Where-Object { $_.StartsWith("$root/_internal/") })
        if ($internalFiles.Count -eq 0) {
            Fail "The ZIP has no $root/_internal folder"
        }
        $updater = @($names | Where-Object {
            $_ -match ("^" + [regex]::Escape($root) + "/_internal/updater[^/]*\.pyd$")
        })
        if ($updater.Count -eq 0) {
            Fail "The ZIP has no native _internal/updater*.pyd - rebuild the portable release."
        }

        $versionEntry = $archive.GetEntry("$root/VERSION")
        if ($null -eq $versionEntry) {
            Fail "The ZIP has no $root/VERSION"
        }
        $reader = New-Object System.IO.StreamReader($versionEntry.Open())
        try {
            $zipVersion = $reader.ReadToEnd().Trim()
        } finally {
            $reader.Dispose()
        }
        if ($zipVersion -ne $Version) {
            Fail "The ZIP is version '$zipVersion' but updater.py says '$Version'"
        }

        $sourcePatterns = @(
            "(?i)(^|/)config\.yaml$",
            "(?i)(^|/)\.env$",
            "(?i)(^|/)\.git(/|$)",
            "(?i)(^|/)tests?(/|$)",
            "(?i)(^|/)(private\.pem|keys\.local\.json|licenses\.json|licence\.json)$",
            "(?i)(^|/)(admin_keymaker|keymaker|msguard_keys|build_protected|ui-mockups)(/|$)",
            "(?i)(^|/)state(/|$)",
            "(?i)(^|/)guard\.bin$",
            "(?i)(^|/)[^/]*\.(db|sqlite|sqlite3)(-wal|-shm)?$",
            "(?i)(^|/)(main_web|updater|frameflow_config|setup_check|waha_discovery)\.py$",
            "(?i)(^|/)(core|ocr|extractor|output|whatsapp|state|msguard|client_guard|licence|labels)/.*\.py$"
        )
        foreach ($name in $names) {
            foreach ($pattern in $sourcePatterns) {
                if ($name -match $pattern) {
                    Fail "Refusing to publish: the ZIP contains source/config/state data ($name)"
                }
            }
        }
        if (-not ($names -contains "$root/asset_manifest.json")) {
            Fail "The ZIP has no $root/asset_manifest.json - runtime integrity would be off."
        }
        if (-not ($names -contains "$root/_internal/asset_manifest.json")) {
            Fail "The ZIP has no $root/_internal/asset_manifest.json - a 2.2.0-era upgrade would lose runtime integrity."
        }
    } finally {
        if ($null -ne $archive) {
            $archive.Dispose()
        }
    }
}

Write-Host ""
Write-Host "==============================================="
Write-Host "  OrderCart - publish public release"
Write-Host "==============================================="
Write-Host ""

$AppVersion = Read-UpdaterConstant "APP_VERSION"
$UpdaterRepo = Read-UpdaterConstant "UPDATE_REPO"
if ($UpdaterRepo -ne $Repo) {
    Fail "updater.py points at '$UpdaterRepo', but this publisher targets '$Repo'"
}
$Tag = "v$AppVersion"
if ([string]::IsNullOrWhiteSpace($Notes)) {
    $Notes = "Release $Tag"
}

Write-Host "Version : $AppVersion"
Write-Host "Repo    : $Repo"
Write-Host "Tag     : $Tag"
Write-Host ""

# --- 1. Locate the build(s) and verify their checksums ---------------------
$currentZip = Join-Path $DistDir "OrderCart_v${AppVersion}_Win64.zip"
$legacyZip = Join-Path $DistDir "OrderCart_Portable_v${AppVersion}.zip"
$fallbackZip = Join-Path $DistDir "OrderCart_Portable.zip"
$usedFallback = $false

$zipPaths = @()
foreach ($candidate in @($currentZip, $legacyZip)) {
    if (Test-Path -LiteralPath $candidate) {
        $zipPaths += $candidate
    }
}
if ($zipPaths.Count -eq 0) {
    if (Test-Path -LiteralPath $fallbackZip) {
        Write-Host "Versioned ZIP not found - using the unversioned build."
        Copy-Item -LiteralPath $fallbackZip -Destination $legacyZip -Force
        $zipPaths += $legacyZip
        $usedFallback = $true
    } else {
        Fail ("No build found. Expected {0} or {1}. Run .\build_pipeline\build.ps1 first." -f $currentZip, $legacyZip)
    }
}
if (-not (Test-Path -LiteralPath $legacyZip)) {
    Write-Host "WARNING: the build has no $([System.IO.Path]::GetFileName($legacyZip))." -ForegroundColor Yellow
    Write-Host "         Installs older than 2.3.0 only accept the OrderCart_Portable_v*.zip" -ForegroundColor Yellow
    Write-Host "         asset name: they will see the release but cannot download it." -ForegroundColor Yellow
    Write-Host ""
}

$SumsPath = Join-Path $DistDir $SumsName
$hashes = @{}
$sizes = @{}
foreach ($path in $zipPaths) {
    $name = [System.IO.Path]::GetFileName($path)
    $hashes[$name] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
    $sizes[$name] = (Get-Item -LiteralPath $path).Length
}

# Every archive needs its own line: the in-app updater looks the asset up by
# name.  An existing line that does not match the file means the build and the
# checksum file disagree - never publish that.
if (Test-Path -LiteralPath $SumsPath) {
    $entries = Read-ChecksumEntries $SumsPath
    foreach ($name in $hashes.Keys) {
        if ($entries.ContainsKey($name) -and $entries[$name] -ne $hashes[$name]) {
            Fail ("SHA-256 mismatch for {0}: file is {1}, SHA256SUMS.txt says {2}. Rebuild or fix the checksum file." -f $name, $hashes[$name], $entries[$name])
        }
    }
}
$exePath = Join-Path $DistDir "OrderCart\OrderCart.exe"
$lines = @()
foreach ($name in $hashes.Keys) {
    $lines += ("{0}  {1}" -f $hashes[$name], $name)
}
if (Test-Path -LiteralPath $exePath) {
    $exeHash = (Get-FileHash -LiteralPath $exePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $lines += ("{0}  OrderCart/OrderCart.exe" -f $exeHash)
}
[System.IO.File]::WriteAllText($SumsPath, (($lines -join "`n") + "`n"), [System.Text.Encoding]::ASCII)

# Read the checksum back and verify the exact lines the updater will download.
$verifiedEntries = Read-ChecksumEntries $SumsPath
foreach ($name in $hashes.Keys) {
    if (-not $verifiedEntries.ContainsKey($name) -or $verifiedEntries[$name] -ne $hashes[$name]) {
        Fail "SHA256SUMS.txt does not verify after writing ($name)."
    }
}

foreach ($path in $zipPaths) {
    Write-Host "ZIP     : $path"
    Write-Host "Size    : $($sizes[[System.IO.Path]::GetFileName($path)]) bytes"
    Write-Host "SHA-256 : $($hashes[[System.IO.Path]::GetFileName($path)]) (verified)"
    Test-PortablePayload $path $AppVersion
}
Write-Host "Payload : protected portable build verified (no source/config/tests)"
Write-Host ""

# --- 2. GitHub CLI + public repository -------------------------------------
$ghCommand = Get-Command gh -ErrorAction SilentlyContinue
if (-not $ghCommand) {
    Write-Host "*** GitHub CLI (gh) is not installed. ***" -ForegroundColor Red
    Write-Host ""
    Write-Host "Install it and sign in, then run this script again:"
    Write-Host "    winget install GitHub.cli"
    Write-Host "    gh auth login"
    Write-Host ""
    exit 1
}
$Gh = $ghCommand.Source
Write-Host "GitHub CLI: $Gh"

# Native commands write expected "not found" messages to stderr.  Under
# $ErrorActionPreference='Stop' PowerShell 5.1 turns those into terminating
# errors, so every gh probe/step runs with Continue and we check its exit code.
function Invoke-GhProbe {
    param([string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Gh @Arguments 2>$null | Out-Null
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Get-GhJson {
    param([string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $Gh @Arguments 2>$null
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) {
        return $null
    }
    return (($output | ForEach-Object { "$_" }) -join "`n")
}

function Invoke-GhStep {
    param([string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Gh @Arguments | Out-Host
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
}

# Ask the API who we are instead of using `gh auth status`: that command also
# fails on tokens missing the optional `read:org` scope even when `repo` scope is
# enough to create a release.  An actual authenticated API call is the probe
# that matters here.
if ((Invoke-GhProbe @("api", "user", "--jq", ".login")) -ne 0) {
    Write-Host "*** GitHub CLI is not authenticated. ***" -ForegroundColor Red
    Write-Host ""
    Write-Host "Sign in, then run this script again:"
    Write-Host "    gh auth login"
    Write-Host ""
    exit 1
}

$repoJson = Get-GhJson @("repo", "view", $Repo, "--json", "nameWithOwner,isPrivate,url")
if (-not $repoJson) {
    Write-Host "Repository $Repo does not exist - creating it as a public, binary-only repo..."
    if ((Invoke-GhStep @("repo", "create", $Repo, "--public", "--add-readme", "--description", "OrderCart binary releases (no source code)")) -ne 0) {
        Fail "Could not create $Repo. Check that the signed-in account can create public repositories."
    }
    $repoJson = Get-GhJson @("repo", "view", $Repo, "--json", "nameWithOwner,isPrivate,url")
    if (-not $repoJson) {
        Fail "Could not read $Repo after creation."
    }
}
$repoInfo = $repoJson | ConvertFrom-Json
if ($null -eq $repoInfo.isPrivate) {
    Fail "Could not determine whether $Repo is public. Check it with: gh repo view $Repo"
}
if ($repoInfo.isPrivate) {
    Fail "$Repo is private. The in-app updater needs a public repository. Make it public with: gh repo edit $Repo --visibility public --accept-visibility-change-consequences"
}
Write-Host "Repository: $($repoInfo.nameWithOwner) (public) - $($repoInfo.url)"

# An empty repository has no commit for a release tag to point at.  Add a
# README only (never source, never a build): this is the one commit the
# binary-only repository needs.
if ((Invoke-GhProbe @("api", "repos/$Repo/contents/", "--silent")) -ne 0) {
    Write-Host "Repository is empty - adding a README (no source code)..."
    $readmeText = "# OrderCart Updates`n`nPublic binary releases for OrderCart. The application source code is not stored here.`n"
    $readmeBase64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($readmeText))
    if ((Invoke-GhStep @("api", "-X", "PUT", "repos/$Repo/contents/README.md", "--silent", "-f", "message=Initialize OrderCart release repository", "-f", "content=$readmeBase64")) -ne 0) {
        Fail "Could not initialize $Repo with a README."
    }
}
Write-Host ""

# --- 3. Replace an existing release/tag only with -Force -------------------
$releaseExists = ((Invoke-GhProbe @("release", "view", $Tag, "--repo", $Repo, "--json", "tagName")) -eq 0)
if ($releaseExists) {
    if ($Append) {
        Write-Host "Release $Tag exists - uploading the missing assets (-Append)."
    } elseif (-not $Force) {
        Fail "Release $Tag already exists. Pass -Append to add missing assets, or -Force to delete and republish it."
    } else {
        Write-Host "Deleting the existing $Tag release and tag (-Force)..."
        if ((Invoke-GhStep @("release", "delete", $Tag, "--repo", $Repo, "--cleanup-tag", "-y")) -ne 0) {
            Fail "Could not delete the existing release $Tag."
        }
    }
} else {
    # A tag can exist without a release (for example after a failed upload).
    if ((Invoke-GhProbe @("api", "repos/$Repo/git/ref/tags/$Tag", "--silent")) -eq 0) {
        if (-not $Force) {
            Fail "Tag $Tag already exists without a release. Pass -Force to delete it and publish."
        }
        Write-Host "Deleting the stale tag $Tag (-Force)..."
        if ((Invoke-GhStep @("api", "-X", "DELETE", "repos/$Repo/git/refs/tags/$Tag")) -ne 0) {
            Fail "Could not delete the stale tag $Tag."
        }
    }
}

# --- 4. Publish the archives and the checksum file only --------------------
if ($Append -and $releaseExists) {
    Write-Host "Uploading assets to $Tag..."
    $uploadArgs = @("release", "upload", $Tag) + $zipPaths + @($SumsPath, "--repo", $Repo, "--clobber")
    if ((Invoke-GhStep $uploadArgs) -ne 0) {
        Fail "gh release upload failed. The release was not updated."
    }
} else {
    Write-Host "Publishing $Tag..."
    $createArgs = @("release", "create", $Tag) + $zipPaths + @($SumsPath, "--repo", $Repo, "--title", $Tag, "--notes", $Notes)
    if ((Invoke-GhStep $createArgs) -ne 0) {
        Fail "gh release create failed. The release was not published."
    }
}

Write-Host ""
Write-Host "Release published. Verifying the live GitHub Releases API..."
Write-Host ""

# --- 5. Verify what the in-app updater will actually read ------------------
$ApiUrl = "https://api.github.com/repos/$Repo/releases/latest"
$Headers = @{
    "User-Agent" = $UserAgent
    "Accept"     = "application/vnd.github+json"
}
$live = $null
for ($attempt = 1; $attempt -le 6; $attempt++) {
    try {
        $live = Invoke-RestMethod -Uri $ApiUrl -Method Get -Headers $Headers
        if ($live.tag_name -eq $Tag) {
            break
        }
    } catch {
        if ($attempt -eq 6) {
            Fail "Could not read the live GitHub Releases API: $($_.Exception.Message)"
        }
    }
    if ($attempt -lt 6) {
        Start-Sleep -Seconds 2
    }
}
if ($null -eq $live) {
    Fail "Could not read the live GitHub Releases API."
}
if ($live.tag_name -ne $Tag) {
    Fail "The live latest release is '$($live.tag_name)', not '$Tag'. The updater would not see this release."
}

$sumsAsset = $live.assets | Where-Object { $_.name -eq $SumsName } | Select-Object -First 1
foreach ($name in $sizes.Keys) {
    $asset = $live.assets | Where-Object { $_.name -eq $name } | Select-Object -First 1
    if (-not $asset) {
        Fail "The live release has no $name asset."
    }
    if ([int64]$asset.size -ne [int64]$sizes[$name]) {
        Fail "The live $name size does not match the local file."
    }
}
if (-not $sumsAsset) {
    Fail "The live release has no $SumsName asset."
}

$liveSumsFile = [System.IO.Path]::GetTempFileName()
try {
    # GitHub serves release assets as octet-stream; download to a file so
    # Windows PowerShell cannot hand back a byte[] where a string is expected.
    Invoke-WebRequest -Uri $sumsAsset.browser_download_url -OutFile $liveSumsFile -UseBasicParsing -Headers $Headers
    $liveSums = Get-Content -LiteralPath $liveSumsFile -Raw
} finally {
    Remove-Item -LiteralPath $liveSumsFile -Force -ErrorAction SilentlyContinue
}
foreach ($name in $hashes.Keys) {
    if ($liveSums -notmatch [regex]::Escape($hashes[$name])) {
        Fail "The live $SumsName does not contain the SHA-256 of $name."
    }
}

Write-Host "LIVE RELEASE: $($live.tag_name)  ($($live.name))"
Write-Host "API URL     : $ApiUrl"
foreach ($asset in $live.assets) {
    Write-Host ("ASSET       : {0} ({1} bytes)" -f $asset.name, $asset.size)
    Write-Host ("              {0}" -f $asset.browser_download_url)
}
Write-Host ("CHECKSUM    : {0} (present in the live {1})" -f (($hashes.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Key, $_.Value }) -join ", "), $SumsName)
Write-Host ""
Write-Host "The in-app updater can now reach $Tag. Only the archives and the checksum were uploaded; no source code was pushed."
