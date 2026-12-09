<#
用法：scripts\run_desktop.ps1 -Script <路径> [-TimeoutSec 600] [-Python <pythonw 路径>]
在桌面会话（会话 1，ssh 在会话 0 看不到 SolidWorks）里跑脚本，等完成并回传日志。
被跑脚本约定：在脚本同目录写 <名>.log（输出）和 <名>.flag（结束时最后写，内容不限）。
超时退出码 2（脚本不存在 1），不杀进程。
坑：任务命令一律加引号且写进 .bat（schtasks /TR 超 261 字符被截断，路径含空格会被截成 C:\Program）；
    ssh 里 schtasks /Create 可能不报错也建不出任务，这里用 Register-ScheduledTask（Interactive）并查询核对。
#>
param(
    [Parameter(Mandatory)][string]$Script,
    [int]$TimeoutSec = 600,
    [string]$Python
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
if (-not (Test-Path -LiteralPath $Script)) { [Console]::Error.WriteLine("脚本不存在: $Script"); exit 1 }
$Script = (Resolve-Path -LiteralPath $Script).Path
$dir = Split-Path $Script -Parent
$name = [IO.Path]::GetFileNameWithoutExtension($Script)
$log = Join-Path $dir "$name.log"
$flag = Join-Path $dir "$name.flag"
$bat = Join-Path $dir "$name.run.bat"
$task = "run_desktop_$name"

if (-not $Python) {
    $cmd = Get-Command pythonw.exe, python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { $Python = $cmd.Source }
}
if ($Script -like '*.ps1') { $line = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$Script`"" }
elseif (-not $Python) { [Console]::Error.WriteLine('找不到 pythonw/python，请用 -Python 指定'); exit 1 }
else { $line = "`"$Python`" `"$Script`"" }

Remove-Item -LiteralPath $flag, $log -Force -ErrorAction SilentlyContinue
Set-Content -LiteralPath $bat -Value "@echo off`r`n$line" -Encoding ASCII
$ok = $false
try {
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $act = New-ScheduledTaskAction -Execute $bat
    $prin = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $task -Action $act -Principal $prin -Force | Out-Null
    if (-not (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)) { throw "计划任务 $task 没建出来" }
    Start-ScheduledTask -TaskName $task
    $end = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $end) {
        if (Test-Path -LiteralPath $flag) { $ok = $true; break }
        Start-Sleep -Seconds 2
    }
} finally {
    Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $bat -Force -ErrorAction SilentlyContinue
}
if (Test-Path -LiteralPath $log) {
    Get-Content -LiteralPath $log -Encoding UTF8
}
Write-Output "flag: $ok"
$sw = Get-Process SLDWORKS -ErrorAction SilentlyContinue | Select-Object -First 1
if ($sw) { Write-Output ("SLDWORKS 内存: {0:N2} GB, 响应: {1}" -f ($sw.WorkingSet64 / 1GB), $sw.Responding) }
if (-not $ok) { [Console]::Error.WriteLine("超时 ${TimeoutSec}s：脚本可能还在跑，没有杀进程"); exit 2 }
