# 认出正在运行的 优动漫PAINT / CLIP STUDIO PAINT —— 不写死 exe 名。
#
# 按《优动漫PAINT-EX版-专项笔记》第 2 节：
#   进程名前缀  udmpaint* / udpaint* / clipstudiopaint* / 精确 cspaint.exe
#   窗口标题兜底  优动漫paint / clip studio paint / クリスタ / クリップスタジオ
#   两版同时开  ① 前台窗口 ② Z 序最上层 ③ 第一个家族进程
#
# 用法：  . "$PSScriptRoot\gameid.ps1";  $proc = Find-Game
# 依赖：[Win]（oklab.cs 里的 user32 声明）用于 Z 序枚举；没有它时退化为按进程名找。

$GamePrefixes = @('udmpaint', 'udpaint', 'clipstudiopaint')
$GameExact = @('cspaint')
$GameTitles = @('优动漫paint', '优动漫 paint', 'clip studio paint', 'クリスタ', 'クリップスタジオ')

function Test-GameName([string]$name) {
    if ([string]::IsNullOrWhiteSpace($name)) { return $false }
    $n = $name.Trim().ToLower()
    if ($GameExact -contains $n) { return $true }
    foreach ($p in $GamePrefixes) { if ($n.StartsWith($p)) { return $true } }
    return $false
}

function Test-GameTitle([string]$title) {
    if ([string]::IsNullOrWhiteSpace($title)) { return $false }
    $t = $title.Trim().ToLower()
    foreach ($g in $GameTitles) { if ($t.Contains($g)) { return $true } }
    return $false
}

function Get-VisibleWindows {
    $out = New-Object System.Collections.ArrayList
    if (-not ('Win' -as [type])) { return $out }      # 没加载 oklab.cs 就跳过 Z 序
    $cb = [Win+EnumProc]{
        param($h, $extra)
        if (-not [Win]::IsWindowVisible($h)) { return $true }
        $sb = New-Object System.Text.StringBuilder 512
        [void][Win]::GetWindowTextW($h, $sb, 512)
        $wpid = [uint32]0
        [void][Win]::GetWindowThreadProcessId($h, [ref]$wpid)
        if ($wpid -ne 0) {
            [void]$out.Add([pscustomobject]@{ Handle = $h; Pid = [int]$wpid; Title = $sb.ToString() })
        }
        return $true
    }
    [void][Win]::EnumWindows($cb, [IntPtr]::Zero)
    return $out
}

function Find-Game {
    $wins = Get-VisibleWindows

    # ① 前台窗口
    if ('Win' -as [type]) {
        $fg = [Win]::GetForegroundWindow()
        foreach ($w in $wins) {
            if ($w.Handle -ne $fg) { continue }
            $proc = Get-Process -Id $w.Pid -ErrorAction SilentlyContinue
            if ($proc -and (Test-GameName $proc.ProcessName)) { return $proc }
        }
    }

    # ② Z 序最上层（EnumWindows 顺序即 Z 序），进程名或标题命中都算
    foreach ($w in $wins) {
        $proc = Get-Process -Id $w.Pid -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        if ((Test-GameName $proc.ProcessName) -or (Test-GameTitle $w.Title)) { return $proc }
    }

    # ③ 第一个家族进程
    foreach ($proc in (Get-Process -ErrorAction SilentlyContinue)) {
        if (Test-GameName $proc.ProcessName) { return $proc }
    }
    return $null
}

# 直接跑这个文件 = 自检；被 panel2 载入时把 $GameIdQuiet 设成 $true 就不打印
if (-not $GameIdQuiet) {
    Write-Host '--- 家族名 ---'
    foreach ($n in @('UDMPaintPRO', 'UDMPaintEX', 'UDPaintPRO', 'UDPaintEX',
                     'CLIPStudioPaint', 'CLIPStudioPaintEX', 'CSPaint',
                     'paint', 'photoshop', 'notepad')) {
        Write-Host ("  {0,-22} {1}" -f $n, $(if (Test-GameName $n) { 'OK' } else { 'reject' }))
    }
    Write-Host '--- 标题 ---'
    foreach ($t in @('优动漫PAINT4.0', '优动漫PAINT4.0 EX', 'CLIP STUDIO PAINT EX', '记事本')) {
        Write-Host ("  {0,-22} {1}" -f $t, $(if (Test-GameTitle $t) { 'OK' } else { 'reject' }))
    }
    Write-Host '--- 正在运行 ---'
    $p = Find-Game
    if ($p) { Write-Host ("  pid={0}  {1}" -f $p.Id, $p.ProcessName) } else { Write-Host '  (没找到)' }
}
