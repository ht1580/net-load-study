# Windows Defender 防火墙一键放行脚本（需以管理员身份运行 PowerShell）
# 仅对 Private（局域网专用网络）放行 19888 (TCP/UDP) 与 19889 (UDP)

$ErrorActionPreference = "Stop"

$rules = @(
    @{ Name = "NetLoad Studio TCP 19888"; Proto = "TCP"; Port = 19888 },
    @{ Name = "NetLoad Studio UDP 19888"; Proto = "UDP"; Port = 19888 },
    @{ Name = "NetLoad Studio Discovery UDP 19889"; Proto = "UDP"; Port = 19889 }
)

foreach ($r in $rules) {
    $existing = Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "[已存在] $($r.Name)" -ForegroundColor Yellow
    } else {
        New-NetFirewallRule `
            -DisplayName $r.Name `
            -Direction Inbound `
            -Protocol $r.Proto `
            -LocalPort $r.Port `
            -Action Allow `
            -Profile Private | Out-Null
        Write-Host "[已放行] $($r.Name) ($($r.Proto) $($r.Port), Private)" -ForegroundColor Green
    }
}

Write-Host "`n[完成] Windows 局域网防火墙规则已就绪。" -ForegroundColor Cyan
