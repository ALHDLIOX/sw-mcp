﻿<#
用法：powershell -ExecutionPolicy Bypass -File scripts\run_desktop.ps1 -Script <路径> [-TimeoutSec 600] [-Python <pythonw 路径>]，在桌面会话（会话 1）里跑脚本，等结束并回传日志。
完成信号：被跑脚本在同目录写 <名>.log（输出），结束时最后写 <名>.flag；本脚本等任务结束后再读 flag。
退出码：脚本自己的退出码；超时 124（不杀进程、保留任务，别重试）；脚本已退出但没写 flag 3；脚本不存在 1；同一 flag 路径的上一次还在跑 4（互斥）。
启动器自己返回 1/3/4/124 时 stderr 都有一行说明；没有说明的就是脚本自己的退出码。
#>
param(
    [Parameter(Mandatory)][string]$Script,
    [int]$TimeoutSec = 600,
    [string]$Python
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Fail($msg, $code) { [Console]::Error.WriteLine($msg); exit $code }
if (-not (Test-Path -LiteralPath $Script)) { Fail "脚本不存在: $Script" 1 }
$Script = (Resolve-Path -LiteralPath $Script).Path
$dir = Split-Path $Script -Parent
$name = [IO.Path]::GetFileNameWithoutExtension($Script)
$log = Join-Path $dir "$name.log"
$flag = Join-Path $dir "$name.flag"
$sha = [Security.Cryptography.SHA1]::Create()
$hash = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($flag.ToLowerInvariant()))[0..3] | ForEach-Object { $_.ToString('x2') })
$task = "run_desktop_${name}_$hash"

if ($Script -like '*.ps1') { $exe = 'powershell.exe'; $arg = "-NoProfile -ExecutionPolicy Bypass -File `"$Script`"" }
else {
    if (-not $Python) {
        $cmd = Get-Command pythonw.exe, python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $Python = $cmd.Source } else { Fail '找不到 pythonw/python，请用 -Python 指定' 1 }
    }
    $exe = $Python; $arg = "`"$Script`""
}

# 命名互斥按 flag 路径哈希，从检查到结束一直持有；进程退出时系统自动释放
$mutex = New-Object Threading.Mutex($false, "Global\run_desktop_$hash")
$got = $false
try { $got = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $got = $true }
if (-not $got) { Fail "同一 flag（$flag）的上一次还在跑，别重试" 4 }
$old = Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
if ($old -and $old.State -eq 'Running') { Fail "任务 $task 上次还在跑，别重试" 4 }
foreach ($f in $flag, $log) { if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force } }

$code = 0
$timedOut = $false
try {
    $act = New-ScheduledTaskAction -Execute $exe -Argument $arg -WorkingDirectory $dir
    $prin = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $task -Action $act -Principal $prin -Force | Out-Null
    if (-not (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)) { throw "计划任务 $task 没建出来" }
    Start-ScheduledTask -TaskName $task
    $end = (Get-Date).AddSeconds($TimeoutSec)
    while ($true) {
        $running = (Get-ScheduledTask -TaskName $task).State -eq 'Running'
        $last = (Get-ScheduledTaskInfo -TaskName $task).LastTaskResult
        if (-not $running -and $last -ne 267011) {   # 267011 = 还没跑过
            if (Test-Path -LiteralPath $flag) { $code = $last } else { $code = 3; [Console]::Error.WriteLine('脚本已退出但没写 flag') }
            break
        }
        $left = ($end - (Get-Date)).TotalSeconds
        if ($left -le 0) { $timedOut = $true; $code = 124; [Console]::Error.WriteLine("超时 ${TimeoutSec}s：脚本可能还在跑，没有杀进程"); break }
        Start-Sleep -Milliseconds ([Math]::Min(2, $left) * 1000)
    }
} finally {
    # 只有确认任务已结束才注销；超时、等待异常、Ctrl+C 时任务还在跑（或状态查不到）就保留
    $state = 'Unknown'
    try { $state = (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue).State } catch {}
    if ($timedOut -or $state -eq 'Running' -or $state -eq 'Unknown') { [Console]::Error.WriteLine("任务 $task 保留（脚本可能还在跑），下次启动会据此拦截") }
    else { try { Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction Stop }
    catch { [Console]::Error.WriteLine("任务没注销，请手动删: $task") } }
}
if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding UTF8 }
Write-Output "flag: $(Test-Path -LiteralPath $flag)"
try {
    $sw = Get-Process SLDWORKS -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($sw) { Write-Output ("SLDWORKS 内存: {0:N2} GB, 响应: {1}" -f ($sw.WorkingSet64 / 1GB), $sw.Responding) }
} catch {}
$mutex.ReleaseMutex()
exit $code
