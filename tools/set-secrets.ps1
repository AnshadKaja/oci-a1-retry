# Run this YOURSELF in PowerShell. It uploads your Oracle API credentials to this repo's
# encrypted GitHub Actions secrets. Nothing is printed and nothing is sent anywhere else.
# Usage:  .\tools\set-secrets.ps1 -SshPublicKeyFile "C:\path\to\your-ssh-key.pub"
param(
  [Parameter(Mandatory = $true)][string]$SshPublicKeyFile,
  [string]$Repo = "AnshadKaja/oci-a1-retry"
)
$ErrorActionPreference = "Stop"
$cfgPath = Join-Path $HOME ".oci\config"
$cfg = @{}
Get-Content $cfgPath | ForEach-Object {
  if ($_ -match '^\s*([A-Za-z_]+)\s*=\s*(.+?)\s*$') { $cfg[$Matches[1]] = $Matches[2] }
}
foreach ($k in "user", "fingerprint", "tenancy", "region", "key_file") {
  if (-not $cfg.ContainsKey($k)) { throw "Missing '$k' in $cfgPath" }
}
if (-not (Test-Path $cfg["key_file"])) { throw "Private key file not found." }
if (-not (Test-Path $SshPublicKeyFile)) { throw "SSH public key file not found." }

$cfg["user"]        | gh secret set OCI_USER --repo $Repo
$cfg["fingerprint"] | gh secret set OCI_FINGERPRINT --repo $Repo
$cfg["tenancy"]     | gh secret set OCI_TENANCY --repo $Repo
$cfg["region"]      | gh secret set OCI_REGION --repo $Repo
Get-Content $cfg["key_file"] -Raw | gh secret set OCI_PRIVATE_KEY --repo $Repo
Get-Content $SshPublicKeyFile -Raw | gh secret set SSH_PUBLIC_KEY --repo $Repo
Write-Host "Done. 6 secrets uploaded to $Repo."
