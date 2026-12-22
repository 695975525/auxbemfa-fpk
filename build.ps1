$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Get-Command fnpack -ErrorAction SilentlyContinue)) {
    Write-Host "未找到 fnpack，请先从 https://developer.fnnas.com/docs/cli/fnpack/ 下载并加入 PATH"
    exit 1
}
fnpack build --nosign
Get-ChildItem -Filter *.fpk | Format-Table Name, Length
