param([int]$Port = 8013, [switch]$WithRag)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw '请按 README 创建项目 .venv 并安装依赖。'
}
if ($WithRag) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'Start-RAG.ps1') -Background
    if ($LASTEXITCODE -ne 0) { throw '无法启动本地向量检索服务。' }
    & $python -B (Join-Path $PSScriptRoot 'rag_cli.py') index
    if ($LASTEXITCODE -ne 0) { throw '无法构建排查手册向量索引。' }
}
$parent = Split-Path -Parent $PSScriptRoot
if (-not $env:METRIC_AGENT_ENV_FILE -and -not (Test-Path -LiteralPath '.env' -PathType Leaf)) {
    $workspaceConfig = @(
        (Join-Path $parent '.env')
        (Join-Path $parent 'agent-learning-workspace\.env')
    ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if ($workspaceConfig) {
        $env:METRIC_AGENT_ENV_FILE = $workspaceConfig
    }
}
& $python -B -m uvicorn metric_agent.api:app --host 127.0.0.1 --port $Port
exit $LASTEXITCODE
