<#
.SYNOPSIS
    一键启动 cwagent serve（默认云·星穹铁道无头后台模式）+ 网页端 + Pi 对局终端。
.DESCRIPTION
    适用于本机与公司办公本迁移（无需管理员权限、无需本地游戏与 ViGEmBus）：
    1. 首次运行自动检查并补齐 .venv、知识库与 web/dist；
    2. 如 127.0.0.1:8770 尚未运行，在新窗口启动 cwagent serve 并等待就绪；
    3. 默认将网页端客户端预设为 cloud（可加 -Local 切回本地 PC 客户端并提权启动）；
    4. 可选自动打开登录窗口（-Login）或直接后台进云游戏（-AutoCloud）；
    5. 自动检查 Pi 集成安装并在空目录启动 `pi --no-context-files`（避免读入仓库 AGENTS.md）。
.EXAMPLE
    .\scripts\start-cloud-pi.ps1
    .\scripts\start-cloud-pi.ps1 -Login
    .\scripts\start-cloud-pi.ps1 -AutoCloud
    .\scripts\start-cloud-pi.ps1 -Local
    .\scripts\start-cloud-pi.ps1 -NoPi -AutoCloud
#>
param(
    [int]$Port = 8770,
    [switch]$Local,
    [switch]$NoPi,
    [switch]$NoBrowser,
    [switch]$Login,
    [switch]$AutoCloud
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BaseUrl = "http://127.0.0.1:$Port"

function Write-Step([string]$msg) {
    Write-Host "[cwagent] $msg" -ForegroundColor Cyan
}

function Invoke-LocalApi {
    param(
        [string]$Path,
        [string]$Method = "GET",
        [string]$JsonBody = "",
        [int]$TimeoutSec = 5
    )
    Add-Type -AssemblyName System.Net.Http -ErrorAction SilentlyContinue
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $client = New-Object System.Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds($TimeoutSec)
    try {
        $uri = "$BaseUrl$Path"
        $req = New-Object System.Net.Http.HttpRequestMessage((New-Object System.Net.Http.HttpMethod($Method)), $uri)
        if ($JsonBody) {
            $req.Content = New-Object System.Net.Http.StringContent($JsonBody, [System.Text.Encoding]::UTF8, "application/json")
        }
        $resp = $client.SendAsync($req).GetAwaiter().GetResult()
        $text = $resp.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        return @{ Ok = $resp.IsSuccessStatusCode; Status = [int]$resp.StatusCode; Body = $text }
    } catch {
        return @{ Ok = $false; Status = 0; Body = $_.Exception.Message }
    } finally {
        $client.Dispose()
        $handler.Dispose()
    }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "未找到 uv，请先安装 uv: https://docs.astral.sh/uv/"
    exit 1
}

# 1. 首次迁移自动补齐依赖、知识库与前端构建产物
if (-not (Test-Path (Join-Path $RepoRoot ".venv"))) {
    Write-Step "首次运行：执行 uv sync 安装依赖..."
    & uv sync --directory $RepoRoot
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if (-not (Test-Path (Join-Path $RepoRoot "data\knowledge.sqlite"))) {
    Write-Step "未检测到知识库：执行 cwagent knowledge sync..."
    & uv run --directory $RepoRoot cwagent knowledge sync
}

if (-not (Test-Path (Join-Path $RepoRoot "web\dist\index.html"))) {
    if (Get-Command npm -ErrorAction SilentlyContinue) {
        Write-Step "未检测到 web/dist：正在构建网页界面..."
        Push-Location (Join-Path $RepoRoot "web")
        try {
            if (-not (Test-Path "node_modules")) { & npm install --no-audit --no-fund }
            & npm run build
        } finally {
            Pop-Location
        }
    } else {
        Write-Step "未检测到 web/dist 且无 npm：下载官方预构建网页包..."
        & uv run --directory $RepoRoot cwagent web download
    }
}

# 2. 启动或复用 cwagent serve
$probe = Invoke-LocalApi -Path "/api/status" -TimeoutSec 2
if ($probe.Ok) {
    Write-Step "检测到 cwagent serve 已在 $BaseUrl 运行，直接复用。"
} else {
    $serveCmd = "uv run --directory `"$RepoRoot`" cwagent serve --port $Port"
    if ($Local) {
        Write-Step "以管理员权限在新窗口启动 cwagent serve（本地 PC 客户端模式）..."
        Start-Process powershell -Verb RunAs -ArgumentList @("-NoExit", "-Command", $serveCmd)
    } else {
        Write-Step "在新窗口启动 cwagent serve（云·星穹铁道后台模式，无需管理员权限）..."
        Start-Process powershell -ArgumentList @("-NoExit", "-Command", $serveCmd)
    }

    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        $r = Invoke-LocalApi -Path "/api/status" -TimeoutSec 2
        if ($r.Ok) { $ready = $true; break }
    }
    if (-not $ready) {
        Write-Warning "等待 $BaseUrl 就绪超时，请检查新打开的 cwagent serve 窗口日志。"
    } else {
        Write-Step "cwagent serve 已就绪：$BaseUrl"
    }
}

# 3. 写入默认客户端偏好（默认 cloud，传 -Local 时切 local）
$clientKind = if ($Local) { "local" } else { "cloud" }
$null = Invoke-LocalApi -Path "/api/play/prefs" -Method "PATCH" -JsonBody "{`"client`":`"$clientKind`"}" -TimeoutSec 5

if ($Login -and -not $Local) {
    Write-Step "打开云·星穹铁道登录窗口..."
    $res = Invoke-LocalApi -Path "/api/cloud/login" -Method "POST" -TimeoutSec 30
    if (-not $res.Ok) { Write-Warning "打开登录窗口失败：$($res.Body)" }
} elseif ($AutoCloud -and -not $Local) {
    Write-Step "正在后台启动无头云·星穹铁道并进入游戏..."
    $res = Invoke-LocalApi -Path "/api/cloud/start" -Method "POST" -TimeoutSec 130
    if ($res.Ok) {
        Write-Step "云·星穹铁道后台已就绪。"
    } else {
        Write-Warning "自动进云游戏未完成：$($res.Body)"
    }
}

if (-not $NoBrowser) {
    Start-Process $BaseUrl
}

# 4. 启动 Pi（可选）
if ($NoPi) {
    Write-Step "已跳过 Pi（-NoPi），可直接在网页 $BaseUrl 操作。"
    exit 0
}

$piBin = (Get-Command pi -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $piBin) {
    $candidate = Join-Path $env:USERPROFILE ".pi\agent\bin\pi.cmd"
    if (Test-Path $candidate) { $piBin = $candidate }
}

if (-not $piBin) {
    Write-Warning "未检测到 Pi CLI，已为你打开网页端 $BaseUrl；安装 Pi 后重新运行本脚本即可自动拉起。"
    exit 0
}

$piExt = Join-Path $env:USERPROFILE ".pi\agent\extensions\cwagent\index.ts"
if (-not (Test-Path $piExt)) {
    Write-Step "首次使用 Pi：正在安装 cwagent Pi 集成..."
    & uv run --directory $RepoRoot python (Join-Path $RepoRoot "integrations\pi\install.py") --url $BaseUrl
}

$piWork = Join-Path $RepoRoot "data\pi_workspace"
New-Item -ItemType Directory -Force -Path $piWork | Out-Null
Write-Step "正在空目录启动 Pi（输入 /cwagent-play 开局，/cwagent 选模型）..."
Set-Location $piWork
& $piBin --no-context-files
