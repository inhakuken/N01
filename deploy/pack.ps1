# pack.ps1 —— 把 N01 打成迁移包，排除用不到的大东西
#
#   .\deploy\pack.ps1
#
# 排除：
#   tts\                 11.3 GB，本地 TTS 环境和模型，端到端模式用不到
#   __pycache__          编译缓存
#   *.log                日志
#   .venv                虚拟环境
#
# 产物：桌面上的 n01-migrate.zip（约 250 MB）

$ErrorActionPreference = "Stop"

$src = Join-Path $PSScriptRoot ".." | Resolve-Path
$dst = Join-Path ([Environment]::GetFolderPath("Desktop")) "n01-migrate.zip"
$tmp = Join-Path $env:TEMP ("n01pack-" + [guid]::NewGuid().ToString("N").Substring(0, 6))

Write-Host "源目录: $src"
Write-Host "临时目录: $tmp"

# robocopy 排除目录和文件；退出码 0-7 都算成功
robocopy $src $tmp /E `
    /XD "tts" "__pycache__" ".venv" ".git" `
    /XF "*.log" "*.pyc" "*.zip" `
    /NFL /NDL /NJH /NJS /NP | Out-Null

if ($LASTEXITCODE -ge 8) { throw "robocopy 失败，退出码 $LASTEXITCODE" }

$size = (Get-ChildItem $tmp -Recurse -File | Measure-Object Length -Sum).Sum
Write-Host ("打包内容: {0:N0} MB" -f ($size / 1MB))

if (Test-Path $dst) { Remove-Item $dst -Force }
Compress-Archive -Path (Join-Path $tmp "*") -DestinationPath $dst -CompressionLevel Optimal
Remove-Item $tmp -Recurse -Force

$zipMB = (Get-Item $dst).Length / 1MB
Write-Host ("完成: {0}  ({1:N0} MB)" -f $dst, $zipMB)
