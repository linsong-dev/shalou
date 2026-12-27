# DGEN sync_shalou v1 - 沙漏 rt->src 单向镜像（运行版为唯一权威）
# 口径（ACC-OPS-099 / 2026-10-05 沙漏自足化对齐）：
#   运行版 .codex\shalou\engine = 可执行面唯一权威；源码库 engine = rt->src 镜像；
#   数据/运行态（memory.db / flip_* / handoffs / var）只属运行版，绝不回灌，故镜像排除。
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File sync_shalou.ps1 check
#   powershell -NoProfile -ExecutionPolicy Bypass -File sync_shalou.ps1 deploy
#   powershell -NoProfile -ExecutionPolicy Bypass -File sync_shalou.ps1 sync-src
#
# 本任务的源码为修改真源：deploy 仅把 engine/shalou 源码复制到运行体，
# 不触碰数据库、状态、日志或已登记运行态文件。check 仍只比较并返回差异。
param($Action = "check")
$ErrorActionPreference = 'Stop'
function OK  { param([string]$m) Write-Host ("  [OK] " + $m) -ForegroundColor Green }
function DIF { param([string]$m) Write-Host ("  [!]  " + $m) -ForegroundColor Yellow; $script:DiffTotal++ }
function WARN{ param([string]$m) Write-Host ("  [WARN] " + $m) -ForegroundColor Red }
function INF { param([string]$m) Write-Host ("  ...  " + $m) -ForegroundColor Cyan }
function ACT { param([string]$m) Write-Host ("  [>>>] " + $m) -ForegroundColor Magenta }

$srcRoot   = $PSScriptRoot
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
$rtEngine  = Join-Path $codexHome "shalou\engine\shalou"
$srcEngine = Join-Path $srcRoot   "engine\shalou"
$script:DiffTotal = 0

# [脱敏排除] 数据/运行态/缓存 —— 绝不入源码库镜像
$EXCL_FILES  = @("memory.db","memory.db-wal","memory.db-shm","flip_state.json","flip_events.jsonl","flip_baseline.json","load_warnings.log")
$EXCL_DIRS   = @("__pycache__","handoffs","var",".venv",".pytest_cache")
# [反向差集 fail-closed 登记] 运行版独有、经登记为合法独有（照 ACC-OPS-067 口径）。当前为空。
$RT_ONLY_REGISTERED = @()

function Test-Excluded([string]$rel) {
    foreach ($p in ($rel -split "[\\/]")) { if ($EXCL_DIRS -contains $p) { return $true } }
    $n = ($rel -split "[\\/]")[-1]
    if ($EXCL_FILES -contains $n) { return $true }
    if ($n -like "*.pyc" -or $n -like "*.pyo") { return $true }
    if ($n -like "*.bak" -or $n -like "*.bak_*" -or $n -like "*.tmp*" -or $n -like "*.pre_*") { return $true }
    return $false
}
function Get-Map([string]$root) {
    $map = @{}
    if (-not (Test-Path -LiteralPath $root)) { return $map }
    $base = (Resolve-Path -LiteralPath $root).Path
    Get-ChildItem -LiteralPath $root -Recurse -File -Force | ForEach-Object {
        $rel = $_.FullName.Substring($base.Length).TrimStart("\","/")
        if (-not (Test-Excluded $rel)) { $map[$rel] = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash }
    }
    return $map
}

INF "沙漏引擎镜像（运行版 = 唯一权威，rt -> src）"
INF ("  运行版: " + $rtEngine)
INF ("  源码库: " + $srcEngine)
if (-not (Test-Path -LiteralPath $rtEngine)) { WARN ("运行版代码根不存在: " + $rtEngine); exit 1 }

$rt  = Get-Map $rtEngine
$src = Get-Map $srcEngine

switch ($Action) {
  "check" {
    $diff = 0
    foreach ($k in ($rt.Keys | Sort-Object)) {
        if (-not $src.ContainsKey($k)) {
            if ($RT_ONLY_REGISTERED -contains $k) { OK ("运行版独有（已登记）: " + $k) }
            else { DIF ("源码库缺: " + $k); $diff++ }
        } elseif ($src[$k] -ne $rt[$k]) { DIF ("内容漂移: " + $k); $diff++ }
    }
    foreach ($k in ($src.Keys | Sort-Object)) {
        if (-not $rt.ContainsKey($k)) { DIF ("源码库独有（禁止 src->rt 方向，请核实）: " + $k); $diff++ }
    }
    if ($diff -eq 0) { OK ("engine 逐文件一致（运行版 " + $rt.Count + " 文件，差异 0）") }
    else { WARN ("engine 差异 " + $diff + " 项 => 执行 sync-src 归位（rt -> src）") }
    if ($diff -eq 0) { exit 0 } else { exit 1 }
  }
  "sync-src" {
    $copied = 0
    foreach ($k in ($rt.Keys | Sort-Object)) {
        if ($RT_ONLY_REGISTERED -contains $k) { continue }
        $dst = Join-Path $srcEngine $k
        $need = $true
        if (Test-Path -LiteralPath $dst) { if ((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash -eq $rt[$k]) { $need = $false } }
        if ($need) {
            $d = Split-Path -Parent $dst
            if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
            Copy-Item -LiteralPath (Join-Path $rtEngine $k) -Destination $dst -Force
            ACT ("copy -> " + $k); $copied++
        }
    }
    foreach ($k in ($src.Keys | Sort-Object)) {
        if (-not $rt.ContainsKey($k)) { WARN ("源码库独有，未删（单向镜像不删源码库文件）: " + $k) }
    }
    OK ("sync-src 完成：复制 " + $copied + " 个文件（运行版 -> 源码库）")
    INF "sync-src 仅供历史回迁；源码为修改真源时使用 deploy（src->runtime）。"
    exit 0
  }
  "deploy" {
    $copied = 0
    foreach ($k in ($src.Keys | Sort-Object)) {
      $dst = Join-Path $rtEngine $k
      $need = $true
      if (Test-Path -LiteralPath $dst) {
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $dst).Hash -eq $src[$k]) { $need = $false }
      }
      if ($need) {
        $d = Split-Path -Parent $dst
        if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
        Copy-Item -LiteralPath (Join-Path $srcEngine $k) -Destination $dst -Force
        ACT ("deploy -> " + $k); $copied++
      }
    }
    foreach ($k in ($rt.Keys | Sort-Object)) {
      if (-not $src.ContainsKey($k)) { WARN ("运行版独有，未删除: " + $k) }
    }
    OK ("deploy 完成：复制 " + $copied + " 个文件（源码 → 运行体）")
    exit 0
  }
  default { WARN ("未知子命令: " + $Action + "（可用: check / sync-src）"); exit 2 }
}
