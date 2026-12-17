<#
 phone_copy.ps1 - list phones connected over USB (MTP / Windows Portable Devices) and
 COPY their photos to a PC folder. READ-ONLY on the phone: it only ever calls CopyHere
 from the phone to the PC. It never deletes, moves or renames anything on the phone.

   powershell -ExecutionPolicy Bypass -File phone_copy.ps1 -List
   powershell -ExecutionPolicy Bypass -File phone_copy.ps1 -Dest C:\Users\Kevin\Pictures\PhoneImport [-Device "Pixel 8"]
#>
param(
  [switch]$List,
  [string]$Dest,
  [string]$Device = "",
  [string[]]$Folders = @("DCIM", "Pictures"),
  [string]$Find = "",
  [string]$SourcePath = "",
  [switch]$Flat
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$imageExt = @(".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff", ".gif")
$shell = New-Object -ComObject Shell.Application

function Get-Phones {
  $pc = $shell.NameSpace(17)   # "This PC"
  foreach ($it in @($pc.Items())) {
    if ($it.IsFileSystem -or -not $it.IsFolder) { continue }   # skip normal drives
    $f = $null
    try { $f = $it.GetFolder } catch { continue }
    if ($null -eq $f) { continue }
    $storages = @()
    try { foreach ($s in @($f.Items())) { if ($s.IsFolder) { $storages += $s } } } catch {}
    $roots = @()
    foreach ($s in $storages) {
      try {
        foreach ($c in @($s.GetFolder.Items())) {
          if ($c.IsFolder -and ($Folders -contains $c.Name)) {
            $roots += [pscustomobject]@{ Storage = $s.Name; Folder = $c.Name; Item = $c }
          }
        }
      } catch {}
    }
    $kind = if ("$($it.Name) $($it.Type)" -match 'iPhone|iPad|Apple') { 'iPhone' } else { 'Android/MTP' }
    # Only report things that look like portable devices (have storage, or are Apple / phone-type items)
    if ($storages.Count -eq 0 -and $kind -ne 'iPhone' -and "$($it.Type)" -notmatch 'Phone|Portable|Device|Media') { continue }
    [pscustomobject]@{ Name = $it.Name; Type = $it.Type; Kind = $kind; Storages = @($storages | ForEach-Object { $_.Name }); Roots = $roots; Item = $it }
  }
}

function Get-FileName($item) {
  $n = $null
  try { $n = $item.ExtendedProperty("System.FileName") } catch {}
  if ([string]::IsNullOrWhiteSpace($n)) { $n = $item.Name }
  return [string]$n
}

function Safe([string]$s) { return ($s -replace '[\\/:*?"<>|]', '_').Trim() }


function Find-Folders($folderItem, [string]$rel, [string]$word, [int]$depth, $acc) {
  if ($depth -lt 0) { return }
  foreach ($c in @($folderItem.GetFolder.Items())) {
    if (-not $c.IsFolder) { continue }
    if ($c.Name -in @('Android', '.thumbnails', '.trash')) { continue }
    $p = if ($rel) { "$rel\$($c.Name)" } else { $c.Name }
    if ($c.Name -like "*$word*") {
      $n = 0; foreach ($x in @($c.GetFolder.Items())) { if (-not $x.IsFolder -and $imageExt -contains [IO.Path]::GetExtension((Get-FileName $x)).ToLower()) { $n++ } }
      $acc.Add([pscustomobject]@{ Path = $p; Images = $n }) | Out-Null
    }
    Find-Folders $c $p $word ($depth - 1) $acc
  }
}
function Resolve-PhonePath($phoneItem, [string]$path) {
  $cur = $phoneItem
  foreach ($part in $path.Split('\')) {
    $next = $null
    foreach ($c in @($cur.GetFolder.Items())) { if ($c.IsFolder -and $c.Name -eq $part) { $next = $c; break } }
    if (-not $next) { return $null }
    $cur = $next
  }
  return $cur
}

$stats = @{ copied = 0; existing = 0; skippedType = 0; failed = 0 }

function Copy-Tree($folderItem, [string]$destDir) {
  New-Item -ItemType Directory -Force -Path $destDir | Out-Null
  $destNs = $shell.NameSpace($destDir)
  foreach ($child in @($folderItem.GetFolder.Items())) {
    if ($child.IsFolder) { Copy-Tree $child (Join-Path $destDir (Safe $child.Name)); continue }
    $name = Get-FileName $child
    $ext = [IO.Path]::GetExtension($name).ToLower()
    if ($imageExt -notcontains $ext) { $stats.skippedType++; continue }
    $target = Join-Path $destDir $name
    $stem = [IO.Path]::GetFileNameWithoutExtension($name)
    $size = [int64]0
    try { $size = [int64]$child.ExtendedProperty("System.Size") } catch {}
    if (Test-Path -LiteralPath $target) {
      $len = (Get-Item -LiteralPath $target).Length
      if ($size -eq 0 -or $len -eq $size) { $stats.existing++; continue }
    }
    $before = @{}
    Get-ChildItem -LiteralPath $destDir -File -Filter "$stem.*" -ErrorAction SilentlyContinue | ForEach-Object { $before[$_.Name] = $true }
    $destNs.CopyHere($child, 1556)   # 4 no progress UI + 16 yes-to-all + 512 no mkdir prompt + 1024 no error UI
    $ok = $false
    $deadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $deadline) {
      Start-Sleep -Milliseconds 150
      $f = $null
      if (Test-Path -LiteralPath $target) { $f = Get-Item -LiteralPath $target }
      else {   # iPhone "Automatic" transfer can convert HEIC to JPG on the fly
        $f = Get-ChildItem -LiteralPath $destDir -File -Filter "$stem.*" -ErrorAction SilentlyContinue | Where-Object { -not $before.ContainsKey($_.Name) } | Select-Object -First 1
      }
      if ($f) {
        if ($size -gt 0 -and $f.Length -ge $size -and $f.FullName -eq $target) { $ok = $true; break }
        $l1 = $f.Length; Start-Sleep -Milliseconds 600; $f.Refresh()
        if ($f.Length -gt 0 -and $f.Length -eq $l1) { $ok = $true; break }
      }
    }
    if ($ok) {
      $stats.copied++
      if (($stats.copied % 25) -eq 0) { Write-Host "  copied $($stats.copied) photos..." }
    } else { $stats.failed++; Write-Host "  [warn] timed out copying $name" }
  }
}

$phones = @(Get-Phones)

if ($List) {
  $out = @($phones | ForEach-Object {
    [pscustomobject]@{ Name = $_.Name; Type = $_.Type; Kind = $_.Kind; Storages = @($_.Storages);
      PhotoFolders = @($_.Roots | ForEach-Object { "$($_.Storage)\$($_.Folder)" }) }
  })
  ConvertTo-Json -InputObject $out -Depth 4 -Compress
  exit 0
}


if ($Find) {
  $acc = New-Object System.Collections.ArrayList
  foreach ($ph in $phones) {
    $tmp = New-Object System.Collections.ArrayList
    Find-Folders $ph.Item "" $Find 4 $tmp
    foreach ($t in $tmp) { $acc.Add([pscustomobject]@{ Device = $ph.Name; Kind = $ph.Kind; Path = $t.Path; Images = $t.Images }) | Out-Null }
  }
  ConvertTo-Json -InputObject @($acc) -Depth 3 -Compress
  exit 0
}
if (-not $Dest) { Write-Error "Give -Dest <folder>"; exit 2 }
if ($phones.Count -eq 0) { Write-Host "No phone found. Plug it in, unlock it, choose 'File transfer' (Android) or tap 'Trust' (iPhone)."; exit 3 }
$ph = $phones[0]
if ($Device) { $ph = $phones | Where-Object { $_.Name -eq $Device } | Select-Object -First 1 }
if (-not $ph) { Write-Host "Phone '$Device' not found."; exit 3 }
if ($SourcePath) {
  $src = Resolve-PhonePath $ph.Item $SourcePath
  if (-not $src) { Write-Host "Folder '$SourcePath' not found on $($ph.Name)."; exit 4 }
  $target = if ($Flat) { $Dest } else { Join-Path (Join-Path $Dest (Safe $ph.Name)) (Safe ($SourcePath -replace '\\','_')) }
  Write-Host "Phone: $($ph.Name) [$($ph.Kind)]  copying $SourcePath -> $target"
  Copy-Tree $src $target
  Write-Host "Done: $($stats.copied) copied, $($stats.existing) already on the PC, $($stats.skippedType) non-image files skipped, $($stats.failed) failed."
  exit 0
}
if ($ph.Roots.Count -eq 0) { Write-Host "Found '$($ph.Name)' but no DCIM/Pictures folder is visible. Unlock the phone and allow access (Android: USB mode 'File transfer'; iPhone: 'Trust this computer'), then retry."; exit 4 }

$devDir = Join-Path $Dest (Safe $ph.Name)
Write-Host "Phone: $($ph.Name) [$($ph.Kind)] -> $devDir"
foreach ($r in $ph.Roots) {
  Write-Host "Copying $($r.Storage)\$($r.Folder) ..."
  Copy-Tree $r.Item (Join-Path (Join-Path $devDir (Safe $r.Storage)) (Safe $r.Folder))
}
Write-Host "Done: $($stats.copied) copied, $($stats.existing) already on the PC, $($stats.skippedType) non-photo files (videos etc.) skipped, $($stats.failed) failed."
exit 0
