# 优动漫 PAINT 调色面板 v2 —— OKLCH 色轮 + 明度条 + 写回
# 读：内存直读当前前景色（exe+0x4AE73B0 -> +0x3C）
# 写：松手时调 commit.cmd（走 app 自己的设色函数）；拖动中用 fastset.cmd 快速写入
param([switch]$NoElevate)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $PSCommandPath

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $NoElevate) {
    Start-Process powershell -Verb RunAs -ArgumentList @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-NoElevate'
    )
    exit
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

Add-Type -Path (Join-Path $scriptDir 'oklab.cs') -ReferencedAssemblies System.Drawing
# 进程识别（PRO / EX / CLIP STUDIO / 改名版）：认进程的规则集中在 gameid.ps1。
# 用 Invoke-Expression 而不是点号，免得受 ExecutionPolicy 限制（启动器虽然带了
# Bypass，但用户手动"用 PowerShell 运行"时策略可能是 RemoteSigned）。
$GameIdQuiet = $true
Invoke-Expression (Get-Content -Raw (Join-Path $scriptDir 'gameid.ps1'))


# 每个发行版一套偏移，运行时从 work\sg.json 的 rvas 取；这里是 4.0.5 个人版兜底
$FallbackRvas = @{ global_obj = 0x4AE73B0; model_vt = 0x3BFE068; manager_vt = 0x3C02DF8
                   setter = 0x159DD30; panel_update = 0x16807A0; notify = 0x159E490
                   wheel_ctrl_vt = 0x3C0E6E0 }
$GLOBAL_RVA = 0x4AE73B0
$COLOR_OFF = 0x3C

function Get-Rva([string]$name) {
    if ($script:rvas -and $null -ne $script:rvas.$name) { return [long]$script:rvas.$name }
    return [long]$FallbackRvas[$name]
}
$MAX = 4294967295.0

$script:appPid = 0
$script:handle = [IntPtr]::Zero
$script:exeBase = [long]0
$script:rgbAddr = [long]0
$script:managerAddr = [long]0
$script:modelAddr = [long]0
$script:saverBase = [long]0
$script:modelTryAt = $null
$script:widgetAddr = [long]0
$script:curL = 0.7
$script:curC = 0.1
$script:curH = 120.0
$script:busy = $false
$script:lastSaver = ''
$script:lastMgr = ''
$script:lastWidget = ''
$script:layoutOk = $null
$script:layoutWhy = ''
$script:layoutName = ''
$script:shownRGB = $null

function Close-App {
    if ($script:handle -ne [IntPtr]::Zero) {
        [void][Mem]::CloseHandle($script:handle)
        $script:handle = [IntPtr]::Zero
    }
    $script:appPid = 0
    $script:exeBase = 0
    $script:rgbAddr = 0
    $script:managerAddr = 0
    $script:modelAddr = 0
    $script:saverBase = 0
    $script:modelTryAt = $null
    $script:widgetAddr = 0
    $script:lastSaver = ''
    $script:lastMgr = ''
    $script:lastWidget = ''
    $script:rvas = $null
    $script:layoutOk = $null
    $script:layoutWhy = ''
    $script:layoutName = ''
    $script:shownRGB = $null
}


function Read-Mem([IntPtr]$h, [long]$addr, [int]$n) {
    $buf = New-Object byte[] $n
    $got = 0
    if (-not [Mem]::ReadProcessMemory($h, [IntPtr]$addr, $buf, $n, [ref]$got)) { return $null }
    if ($got -ne $n) { return $null }
    return $buf
}

# 颜色模型 PWColorSelectionModel：颜色面板那套颜色的真值。
# manager+0x20 只是画笔缓存；模型/控件的指针都由 icall.py warm 扫出来写在
# work\sg.json，这里只验证不重扫。
function Resolve-Model {
    if ($script:modelAddr -ne 0 -and $script:widgetAddr -ne 0) { return $script:modelAddr }
    $now = Get-Date
    if ($script:modelTryAt -and (($now - $script:modelTryAt).TotalMilliseconds -lt 2000)) { return $script:modelAddr }
    $script:modelTryAt = $now
    $f = Join-Path $scriptDir 'work\sg.json'
    if (-not (Test-Path $f)) { return $script:modelAddr }
    try { $j = Get-Content $f -Raw | ConvertFrom-Json } catch { return $script:modelAddr }
    if ($null -eq $j -or [int]$j.pid -ne $script:appPid) { return $script:modelAddr }
    if ($script:modelAddr -eq 0) {
        $arr = @($j.models)
        if ($arr.Count -ge 1) {
            $addr = [long]$arr[0]
            if ($addr -ne 0) {
                $vt = Read-Mem $script:handle $addr 8
                if ($vt -and ([BitConverter]::ToUInt64($vt, 0) -eq [uint64]($script:exeBase + (Get-Rva 'model_vt')))) {
                    $script:modelAddr = $addr
                }
            }
        }
    }
    if ($script:widgetAddr -eq 0 -and $null -ne $j.widget) {
        $w = [long]$j.widget
        if ($w -gt 0) { $script:widgetAddr = $w }
    }
    # 布局核对结果：warm 会验证这份 exe 是不是我们认识的构建。
    # 不认识的构建（比如没登记的 EX）不能瞎读瞎写，标记出来让界面明确报。
    if ($null -ne $j.rvas) { $script:rvas = $j.rvas }
    if ($null -ne $j.layout) {
        $script:layoutOk = [bool]$j.layout.ok
        $script:layoutWhy = [string]$j.layout.why
        $script:layoutName = ("{0} {1}" -f $j.layout.product, $j.layout.version).Trim()
    }
    return $script:modelAddr
}

# 色轮控件自己的 H/S/V float 副本 —— 面板上那三个数字就是用它渲染的。
# 拖优动漫自己的色轮时它必然在变，是"面板当前色"最直接的来源。
function Read-WidgetHSV {
    if ($script:widgetAddr -eq 0) { return $null }
    $mode = Read-Mem $script:handle ($script:widgetAddr + 0x10) 4
    if ($null -eq $mode) { $script:widgetAddr = 0; return $null }
    if ([BitConverter]::ToUInt32($mode, 0) -gt 1) { $script:widgetAddr = 0; return $null }
    $raw = Read-Mem $script:handle ($script:widgetAddr + 0x80) 12
    if (-not $raw) { $script:widgetAddr = 0; return $null }
    $h = [BitConverter]::ToSingle($raw, 0)
    $s = [BitConverter]::ToSingle($raw, 4)
    $v = [BitConverter]::ToSingle($raw, 8)
    if ($h -lt 0 -or $h -gt 1.001 -or $s -lt 0 -or $s -gt 1.001 -or $v -lt 0 -or $v -gt 1.001) { return $null }
    return @($h, $s, $v)
}

function Read-SaverRGB {
    $m = Resolve-Model
    if ($m -eq 0) { return $null }
    if ($script:saverBase -eq 0) {
        $rawArr = Read-Mem $script:handle ($m + 0x58) 8
        if (-not $rawArr) { return $null }
        $script:saverBase = [long][BitConverter]::ToUInt64($rawArr, 0)
        if ($script:saverBase -eq 0) { return $null }
    }
    $rawIdx = Read-Mem $script:handle ($m + 0x70) 4
    if ($null -eq $rawIdx) { return $null }
    $i = [BitConverter]::ToUInt32($rawIdx, 0)
    if ($i -gt 15) { return $null }
    $raw = Read-Mem $script:handle ($script:saverBase + [long]$i * 0x58 + 0x10) 12
    if (-not $raw) { return $null }
    return @([int]$raw[0], [int]$raw[4], [int]$raw[8])
}

function Resolve-Color {
    # 进程识别走家族匹配（PRO / EX / CLIP STUDIO / 改名版都认）
    $p = Find-Game
    if (-not $p) { Close-App; return $null }
    if ($p.Id -ne $script:appPid) {
        Close-App
        $h = [Mem]::OpenProcess(0x0410, $false, $p.Id)
        if ($h -eq [IntPtr]::Zero) { return $null }
        $script:handle = $h
        $script:appPid = $p.Id
        $base = [long]$p.MainModule.BaseAddress
        $script:exeBase = $base
        $raw = Read-Mem $h ($base + (Get-Rva 'global_obj')) 8
        if (-not $raw) { Close-App; return $null }
        $obj = [long][BitConverter]::ToUInt64($raw, 0)
        if ($obj -eq 0) { Close-App; return $null }
        # 管理器是张表：+0x08 是当前项索引，entry k = +0x10 + k*0x58，
        # 读 entry+0x10 的 RGB 三元组（画笔真正读的字段）；+0x2C 那 12 字节
        # 实测不是 3x u32 归一化 HSV，按那个解开出来是暗色。
        $script:managerAddr = $obj
        $script:rgbAddr = $obj + 0x20
        # 模型指针要跟着进程走：后台重扫一次，几秒后 work\sg.json 就是新 pid 的。
        # 不重扫的话 app 一重启，面板就再也看不到面板侧的改色（只剩画笔缓存那条）。
        try {
            Start-Process cmd -WindowStyle Hidden -ArgumentList @(
                '/c', (Join-Path $scriptDir 'icall.cmd'), 'warm'
            ) | Out-Null
        } catch { }
    }
    if ($script:managerAddr -eq 0) { return $null }
    $idx = 0
    $rawIdx = Read-Mem $script:handle ($script:managerAddr + 8) 4
    if ($null -eq $rawIdx) { Close-App; return $null }
    $idx = [BitConverter]::ToInt32($rawIdx, 0)
    $addr = $script:rgbAddr
    if ($idx -ge 0 -and $idx -le 15) { $addr = $script:rgbAddr + [long]$idx * 0x58 }
    $raw = Read-Mem $script:handle $addr 12
    if (-not $raw) { Close-App; return $null }
    [pscustomobject]@{
        R   = [int]$raw[0]
        G   = [int]$raw[4]
        B   = [int]$raw[8]
        Idx = $idx
        Pid = $p.Id
        Sv  = (Read-SaverRGB)
        Wv  = (Read-WidgetHSV)
    }
}

function HSV-Text([System.Drawing.Color]$c) {
    $rf = $c.R / 255.0; $gf = $c.G / 255.0; $bf = $c.B / 255.0
    $mx = [Math]::Max($rf, [Math]::Max($gf, $bf))
    $mn = [Math]::Min($rf, [Math]::Min($gf, $bf))
    $d = $mx - $mn
    $h = 0.0
    if ($d -gt 0) {
        if ($mx -eq $rf) { $h = 60.0 * ((($gf - $bf) / $d) % 6.0) }
        elseif ($mx -eq $gf) { $h = 60.0 * ((($bf - $rf) / $d) + 2.0) }
        else { $h = 60.0 * ((($rf - $gf) / $d) + 4.0) }
    }
    if ($h -lt 0) { $h += 360.0 }
    $s = 0.0
    if ($mx -gt 0) { $s = $d / $mx }
    return ('H{0,3:0}  S{1,3:0}  V{2,3:0}' -f $h, ($s * 100.0), ($mx * 100.0))
}
function HSV-to-Color([double]$h, [double]$s, [double]$v) {
    $hh = ($h % 360.0) / 60.0
    $c = ($v / 100.0) * ($s / 100.0)
    $x = $c * (1 - [Math]::Abs(($hh % 2) - 1))
    $m = ($v / 100.0) - $c
    $r = 0.0; $g = 0.0; $b = 0.0
    switch ([int][Math]::Floor($hh) % 6) {
        0 { $r = $c; $g = $x }
        1 { $r = $x; $g = $c }
        2 { $g = $c; $b = $x }
        3 { $g = $x; $b = $c }
        4 { $r = $x; $b = $c }
        5 { $r = $c; $b = $x }
    }
    [System.Drawing.Color]::FromArgb(255,
        [int][Math]::Round(($r + $m) * 255),
        [int][Math]::Round(($g + $m) * 255),
        [int][Math]::Round(($b + $m) * 255))
}

# ---------------------------------------------------------------- 界面
$W = 580; $H = 300
$form = New-Object System.Windows.Forms.Form
$form.FormBorderStyle = 'None'
$form.StartPosition = 'Manual'
$form.ClientSize = New-Object System.Drawing.Size $W, $H
$form.TopMost = $true
$form.BackColor = [System.Drawing.Color]::FromArgb(28, 28, 32)
$form.Text = '优动漫调色板'
$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$form.Location = New-Object System.Drawing.Point ($wa.Right - ($W + 30)), ($wa.Top + 40)

$wheel = New-Object System.Windows.Forms.PictureBox
$wheel.Location = New-Object System.Drawing.Point 12, 12
$wheel.Size = New-Object System.Drawing.Size 260, 260
$wheel.SizeMode = 'StretchImage'
$form.Controls.Add($wheel)

$strip = New-Object System.Windows.Forms.PictureBox
$strip.Location = New-Object System.Drawing.Point 284, 12
$strip.Size = New-Object System.Drawing.Size 26, 260
$strip.SizeMode = 'StretchImage'
$form.Controls.Add($strip)

$swatch = New-Object System.Windows.Forms.Panel
$swatch.Location = New-Object System.Drawing.Point 324, 12
$swatch.Size = New-Object System.Drawing.Size 76, 76
$swatch.BackColor = [System.Drawing.Color]::Black
$form.Controls.Add($swatch)

$hexLabel = New-Object System.Windows.Forms.Label
$hexLabel.Location = New-Object System.Drawing.Point 408, 16
$hexLabel.Size = New-Object System.Drawing.Size 160, 34
$hexLabel.Font = New-Object System.Drawing.Font('Consolas', 16, [System.Drawing.FontStyle]::Bold)
$hexLabel.ForeColor = [System.Drawing.Color]::White
$hexLabel.Text = '#------'
$form.Controls.Add($hexLabel)

$infoLabel = New-Object System.Windows.Forms.Label
$infoLabel.Location = New-Object System.Drawing.Point 326, 96
$infoLabel.Size = New-Object System.Drawing.Size 240, 60
$infoLabel.Font = New-Object System.Drawing.Font('Consolas', 9)
$infoLabel.ForeColor = [System.Drawing.Color]::FromArgb(175, 175, 185)
$infoLabel.Text = ''
$form.Controls.Add($infoLabel)

$stateLabel = New-Object System.Windows.Forms.Label
$stateLabel.Location = New-Object System.Drawing.Point 326, 160
$stateLabel.Size = New-Object System.Drawing.Size 240, 22
$stateLabel.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 8)
$stateLabel.ForeColor = [System.Drawing.Color]::FromArgb(130, 130, 140)
$stateLabel.Text = '等待优动漫…'
$form.Controls.Add($stateLabel)

$hintLabel = New-Object System.Windows.Forms.Label
$hintLabel.Location = New-Object System.Drawing.Point 326, 186
$hintLabel.Size = New-Object System.Drawing.Size 240, 40
$hintLabel.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 8)
$hintLabel.ForeColor = [System.Drawing.Color]::FromArgb(110, 110, 120)
$hintLabel.Text = '拖色轮选色，松手写入优动漫'
$form.Controls.Add($hintLabel)

$closeLabel = New-Object System.Windows.Forms.Label
$closeLabel.Location = New-Object System.Drawing.Point ($W - 26), 2
$closeLabel.Size = New-Object System.Drawing.Size 24, 24
$closeLabel.Text = '×'
$closeLabel.Font = New-Object System.Drawing.Font('Consolas', 12)
$closeLabel.ForeColor = [System.Drawing.Color]::FromArgb(160, 160, 170)
$closeLabel.TextAlign = 'MiddleCenter'
$form.Controls.Add($closeLabel)
$closeLabel.Add_Click({ $form.Close() })

$script:dragging = $false
$script:dx = 0
$script:dy = 0
$onDown = { $script:dragging = $true; $cp = [System.Windows.Forms.Cursor]::Position; $script:dx = $cp.X - $form.Left; $script:dy = $cp.Y - $form.Top }
$onMove = { if ($script:dragging) { $cp = [System.Windows.Forms.Cursor]::Position; $form.Location = New-Object System.Drawing.Point (($cp.X - $script:dx)), (($cp.Y - $script:dy)) } }
$onUp = { $script:dragging = $false }
foreach ($c in @($form, $hexLabel, $infoLabel, $stateLabel, $hintLabel)) {
    $c.Add_MouseDown($onDown); $c.Add_MouseMove($onMove); $c.Add_MouseUp($onUp)
}

# ---------------------------------------------------------------- 渲染
# 两张位图：$wheelBase 是逐像素算 OKLCH→sRGB 的色轮本体，只在明度变化时重画；
# $wheelBmp = 本体 + 当前色标记环，所以拖动色轮时只需重贴一次图 + 画两个圆。
$wheelBase = New-Object System.Drawing.Bitmap 260, 260
$wheelBmp = New-Object System.Drawing.Bitmap 260, 260
$stripBmp = New-Object System.Drawing.Bitmap 26, 260

function Compose-Wheel([double]$lig, [double]$hue, [double]$chroma) {
    $g = [System.Drawing.Graphics]::FromImage($wheelBmp)
    $g.Clear([System.Drawing.Color]::Transparent)
    $g.DrawImageUnscaled($wheelBase, 0, 0)
    $g.Dispose()
    [OkLab]::DrawMarker($wheelBmp, $lig, $hue, $chroma)
    $wheel.Image = $wheelBmp
    $wheel.Invalidate()
}

function Render-WheelAt([double]$lig, [double]$hue, [double]$chroma) {
    [OkLab]::RenderWheel($wheelBase, $lig)
    Compose-Wheel $lig $hue $chroma
}

function Update-Wheel {
    Render-WheelAt $script:curL $script:curH $script:curC
}

function Render-StripAt([double]$chroma, [double]$hue) {
    [OkLab]::RenderLightness($stripBmp, $chroma, $hue)
    $strip.Image = $stripBmp
    $strip.Invalidate()
}

function Update-Strip {
    Render-StripAt $script:curC $script:curH
}

function Show-Preview([System.Drawing.Color]$c) {
    $swatch.BackColor = $c
    $hexLabel.Text = [OkLab]::ToHex($c)
}

Update-Wheel
Update-Strip

# ---------------------------------------------------------------- 常驻写手
# One resident process holds the app handle, so a colour change during a drag
# costs a single WriteProcessMemory instead of a process launch.
$script:daemon = $null
$script:commit = $null
# The first commit after an app restart pays a 2.9 s pointer scan; warm the cache
# in the background at startup so even that first drag costs ~200 ms.
try {
    Start-Process cmd -WindowStyle Hidden -ArgumentList @(
        '/c', (Join-Path $scriptDir 'icall.cmd'), 'warm'
    ) | Out-Null
} catch { }
try {
    $script:daemon = Start-Process cmd -WindowStyle Hidden -PassThru -ArgumentList @(
        '/c', (Join-Path $scriptDir 'fastset.cmd'), '--loop'
    )
} catch { }

# ---------------------------------------------------------------- 交互
$script:wheelDown = $false
$script:stripDown = $false
$script:dragL = $script:curL
$script:dragC = $script:curC
$script:dragH = $script:curH

function Wheel-FromPoint([int]$x, [int]$y) {
    $cx = 130.0; $cy = 130.0; $R = 130.0
    $dx = $x - $cx; $dy = $y - $cy
    $r = [Math]::Sqrt($dx * $dx + $dy * $dy) / $R
    if ($r -gt 1.0) { $r = 1.0 }
    $hue = [Math]::Atan2(-$dy, $dx) * 180.0 / [Math]::PI
    if ($hue -lt 0) { $hue += 360.0 }
    $script:dragH = $hue
    $script:dragC = $r * [OkLab]::CMAX
}

$wheel.Add_MouseDown({
    $script:wheelDown = $true
    $script:dragL = $script:curL
    Wheel-FromPoint $_.X $_.Y
    Compose-Wheel $script:dragL $script:dragH $script:dragC
    Render-StripAt $script:dragC $script:dragH
    $c = [OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)
    Show-Preview $c
    Push-Live ([OkLab]::ToHex($c))
})
$wheel.Add_MouseMove({
    if (-not $script:wheelDown) { return }
    Wheel-FromPoint $_.X $_.Y
    Compose-Wheel $script:dragL $script:dragH $script:dragC
    $c = [OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)
    Show-Preview $c
    Push-Live ([OkLab]::ToHex($c))
})
$wheel.Add_MouseUp({
    if (-not $script:wheelDown) { return }
    $script:wheelDown = $false
    Write-Color ([OkLab]::ToHex([OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)))
})

$strip.Add_MouseDown({
    $script:stripDown = $true
    $script:dragC = $script:curC
    $script:dragH = $script:curH
    $script:dragL = [Math]::Max(0.0, [Math]::Min(1.0, 1.0 - ($_.Y / 259.0)))
    Render-WheelAt $script:dragL $script:dragH $script:dragC
    $c = [OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)
    Show-Preview $c
    Push-Live ([OkLab]::ToHex($c))
})
$strip.Add_MouseMove({
    if (-not $script:stripDown) { return }
    $script:dragL = [Math]::Max(0.0, [Math]::Min(1.0, 1.0 - ($_.Y / 259.0)))
    Render-WheelAt $script:dragL $script:dragH $script:dragC
    $c = [OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)
    Show-Preview $c
    Push-Live ([OkLab]::ToHex($c))
})
$strip.Add_MouseUp({
    if (-not $script:stripDown) { return }
    $script:stripDown = $false
    Write-Color ([OkLab]::ToHex([OkLab]::ToColor($script:dragL, $script:dragC, $script:dragH)))
})

function Push-Live([string]$hex) {
    # 22us path: the resident `fastset.py --loop` process watches this file and
    # does one 12-byte write to manager+0x20 -- the field the brush actually reads.
    # 布局没核对通过就不写：写到错的偏移上会毁掉正常状态。
    if ($script:layoutOk -eq $false) { return }
    try {
        [IO.File]::WriteAllText((Join-Path $scriptDir 'work\setcolor.txt'),
            $hex.TrimStart('#'), [Text.Encoding]::ASCII)
    } catch { }
}

function Write-Color([string]$hex) {
    $ErrorActionPreference = 'Continue'
    if ($script:layoutOk -eq $false) {
        $stateLabel.Text = "未登记的构建，不写入：$($script:layoutName)"
        return
    }
    $h = $hex.TrimStart('#')
    Push-Live $h
    # Commit step, detached so the drag never blocks:
    #   setglobal  -> colour model + broadcast, the app really adopts the colour
    #   uicall set -> widget floats + UI-thread rebuild of the SV gradient bitmap
    #   nudge      -> repeated invalidate until Qt actually repaints the panel
    $stateLabel.Text = "已写入 #$h（面板同步中…）"
    # A commit takes ~1 s; if the user releases again before it lands, the old one
    # must die or commits finish out of order and the panel shows a stale colour.
    if ($script:commit -and -not $script:commit.HasExited) { & taskkill /PID $script:commit.Id /T /F 2>&1 | Out-Null }
    $script:commit = Start-Process cmd -WindowStyle Hidden -PassThru -ArgumentList @(
        '/c', (Join-Path $scriptDir 'commit.cmd'), $h
    )
}

# ---------------------------------------------------------------- 跟随
# 抽成函数：定时器走一条路，"吸完色立刻重读"走另一条。
function Follow-Color {
    if ($script:wheelDown -or $script:stripDown -or $script:busy) { return }
    $c = Resolve-Color
    if ($null -eq $c) { $stateLabel.Text = '未连接（优动漫没开？）'; return }
    if ($script:layoutOk -eq $false) {
        # 不认识的构建：只报，不读也不写（读到的偏移是错的）
        $stateLabel.Text = "未登记的构建：$($script:layoutName)（$($script:layoutWhy)）"
        return
    }

    # 两路来源，谁变了听谁的：
    #   saver  = 颜色面板的选择模型 —— 用优动漫自己的色轮/滑块改色时只有它变
    #   manager = 画笔读的那份缓存 —— 屏幕取色(Alt+左键)走这条
    # 两个都没变就保持上次显示的结果，避免来回跳。
    $mg = @($c.R, $c.G, $c.B)
    $sv = $c.Sv
    $kMg = ('{0:X2}{1:X2}{2:X2}' -f $mg[0], $mg[1], $mg[2])
    $kSv = ''
    if ($null -ne $sv) { $kSv = ('{0:X2}{1:X2}{2:X2}' -f $sv[0], $sv[1], $sv[2]) }
    # 色轮控件那三个 float 先换算成 RGB，才好在同一个尺度上比较
    $wv = $c.Wv
    $kWi = ''
    $wi = $null
    if ($null -ne $wv) {
        $wc = HSV-to-Color ($wv[0] * 360) ($wv[1] * 100) ($wv[2] * 100)
        $wi = @($wc.R, $wc.G, $wc.B)
        $kWi = ('{0:X2}{1:X2}{2:X2}' -f $wi[0], $wi[1], $wi[2])
    }

    # 三路来源，谁变了听谁的（色轮控件 > 选择模型 > 画笔缓存）
    $rgb = $mg
    $src = '画笔'
    if ($kWi -ne '' -and $kWi -ne $script:lastWidget) { $rgb = $wi; $src = '色轮' }
    elseif ($kSv -ne '' -and $kSv -ne $script:lastSaver) { $rgb = $sv; $src = '面板' }
    elseif ($kMg -ne $script:lastMgr) { $rgb = $mg; $src = '画笔' }
    elseif ($null -ne $script:shownRGB) { $rgb = $script:shownRGB }
    $script:lastWidget = $kWi
    $script:lastSaver = $kSv
    $script:lastMgr = $kMg
    $script:shownRGB = $rgb

    $col = [System.Drawing.Color]::FromArgb(255, $rgb[0], $rgb[1], $rgb[2])
    Show-Preview $col
    if ($script:miniShown) { $miniSwatch.BackColor = $col; $miniHex.Text = [OkLab]::ToHex($col) }
    $infoLabel.Text = (HSV-Text $col)
    $stateLabel.Text = ("pid $($c.Pid)  $src  #{0:X2}{1:X2}{2:X2}" -f $rgb[0], $rgb[1], $rgb[2])
    # 让色轮跟着当前色走。注意：不能拿 HSV 的 V 当 OKLCH 的 L —— V=100 时会把
    # 色轮渲染成纯白（L=1 处处都是白），从此取什么色都是白的。必须走 sRGB→OKLCH。
    $lab = [OkLab]::FromColor($col)
    $L = [Math]::Max(0.12, [Math]::Min(0.90, $lab[0]))
    $C = [Math]::Max(0.0, [Math]::Min([OkLab]::CMAX, $lab[1]))
    $H = $lab[2]
    $dL = ([Math]::Abs($L - $script:curL) -gt 0.01)
    $dC = ([Math]::Abs($C - $script:curC) -gt 0.01)
    $dH = ([Math]::Abs($H - $script:curH) -gt 0.5)
    if (-not ($dL -or $dC -or $dH)) { return }
    $script:curL = $L; $script:curC = $C; $script:curH = $H
    # 明度变了才重算色轮本体；标记环每次都要重贴（色相/彩度可能变了）
    if ($dL) { [OkLab]::RenderWheel($wheelBase, $script:curL) }
    Compose-Wheel $script:curL $script:curH $script:curC
    if ($dC -or $dH) { Update-Strip }
}

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 200
$timer.Add_Tick({ Follow-Color })
$timer.Start()

# ---------------------------------------------------------------- 小号浮窗
# 收起后的常驻状态：一个色块 + hex，点它重新呼出大面板。
$script:miniShown = $false
$mini = New-Object System.Windows.Forms.Form
$mini.FormBorderStyle = 'None'
$mini.StartPosition = 'Manual'
$mini.ClientSize = New-Object System.Drawing.Size 122, 38
$mini.TopMost = $true
$mini.ShowInTaskbar = $false
$mini.BackColor = [System.Drawing.Color]::FromArgb(28, 28, 32)
$mini.Location = New-Object System.Drawing.Point ($wa.Right - 162), ($wa.Bottom - 66)

$miniSwatch = New-Object System.Windows.Forms.Panel
$miniSwatch.Location = New-Object System.Drawing.Point 6, 6
$miniSwatch.Size = New-Object System.Drawing.Size 26, 26
$miniSwatch.BackColor = [System.Drawing.Color]::Black
$mini.Controls.Add($miniSwatch)

$miniHex = New-Object System.Windows.Forms.Label
$miniHex.Location = New-Object System.Drawing.Point 38, 10
$miniHex.Size = New-Object System.Drawing.Size 80, 20
$miniHex.Font = New-Object System.Drawing.Font('Consolas', 9, [System.Drawing.FontStyle]::Bold)
$miniHex.ForeColor = [System.Drawing.Color]::FromArgb(215, 215, 220)
$miniHex.Text = '#------'
$mini.Controls.Add($miniHex)

# ---------------------------------------------------------------- 呼起 / 收起
$script:panelUp = $false
$script:prevL = $false

function Show-Big {
    $script:wheelDown = $false
    $script:stripDown = $false
    $script:panelUp = $true
    $script:miniShown = $false
    $mini.Hide()
    $form.Show()
    $form.Activate()
}

function Show-Mini {
    # 显示小窗时不能抢焦点：用户可能正起笔，焦点被抢会打断这一笔
    $fg = [Win]::GetForegroundWindow()
    $script:panelUp = $false
    $script:wheelDown = $false
    $script:stripDown = $false
    $form.Hide()
    $miniSwatch.BackColor = $swatch.BackColor
    $miniHex.Text = $hexLabel.Text
    $mini.Show()
    $script:miniShown = $true
    if ($fg -ne [IntPtr]::Zero) { [void][Win]::SetForegroundWindow($fg) }
}

$script:miDrag = $false
$script:miMoved = $false
$script:miDx = 0
$script:miDy = 0
$miDown = { $script:miDrag = $true; $script:miMoved = $false
            $cp = [System.Windows.Forms.Cursor]::Position
            $script:miDx = $cp.X - $mini.Left; $script:miDy = $cp.Y - $mini.Top }
$miMove = { if ($script:miDrag) { $script:miMoved = $true
            $cp = [System.Windows.Forms.Cursor]::Position
            $mini.Location = New-Object System.Drawing.Point (($cp.X - $script:miDx)), (($cp.Y - $script:miDy)) } }
$miUp = { $script:miDrag = $false }
foreach ($c in @($mini, $miniSwatch, $miniHex)) {
    $c.Add_MouseDown($miDown)
    $c.Add_MouseMove($miMove)
    $c.Add_MouseUp($miUp)
    $c.Add_Click({ if (-not $script:miMoved) { Show-Big } })
}

# ---------------------------------------------------------------- 手势轮询
# Alt+左键**松开**后 → 呼出大面板并立刻重读一次颜色。
#   在按下时呼出会抢焦点、而且那时 app 还没把吸到的色写进去，读到的还是笔刷色。
# 面板开着时在面板外按下左键（落笔）→ 收起成小窗。
$script:altDown = $false
$script:pressApp = $false
# 吸色后的重读时间表（毫秒，从松开算起）。吸完色立刻读往往还是旧色，
# 所以铺得长一些：先近后远，一共跟 4 秒，读到新色为止。
$script:rereadPlan = @(0, 100, 220, 380, 600, 900, 1300, 1800, 2400, 3200, 4000)
$script:rereadAt = @()
$poll = New-Object System.Windows.Forms.Timer
$poll.Interval = 25
$poll.Add_Tick({
    $l = (([Win]::GetAsyncKeyState(0x01)) -band 0x8000) -ne 0
    $down = ($l -and -not $script:prevL)
    $up = ((-not $l) -and $script:prevL)
    $script:prevL = $l

    if ($down) {
        $script:altDown = (([Win]::GetAsyncKeyState(0x12)) -band 0x8000) -ne 0
        $fg = [Win]::GetForegroundWindow()
        $fpid = [uint32]0
        [void][Win]::GetWindowThreadProcessId($fg, [ref]$fpid)
        $script:pressApp = ($script:appPid -ne 0 -and [int]$fpid -eq $script:appPid)
        if ($script:panelUp -and -not $script:altDown) {
            $pt = [System.Windows.Forms.Cursor]::Position
            if (-not $form.Bounds.Contains($pt)) { Show-Mini }
        }
    }

    if ($up -and $script:altDown -and $script:pressApp) {
        # 面板已经开着时同样要重读：这时多半是拿面板对着吸色
        if (-not $script:panelUp) { Show-Big }
        $t0 = Get-Date
        $script:rereadAt = @($script:rereadPlan | ForEach-Object { $t0.AddMilliseconds($_) })
    }

    if ($script:rereadAt.Count -gt 0) {
        $now = Get-Date
        $due = $false
        $rest = @()
        foreach ($t in $script:rereadAt) {
            if ($now -ge $t) { $due = $true } else { $rest += $t }
        }
        $script:rereadAt = $rest
        if ($due) { Follow-Color }
    }
})
$poll.Start()

$script:quitting = $false
function Quit-All {
    if ($script:quitting) { return }
    $script:quitting = $true
    $timer.Stop(); $poll.Stop(); Close-App
    if ($script:daemon -and -not $script:daemon.HasExited) {
        & taskkill /PID $script:daemon.Id /T /F 2>&1 | Out-Null
        $script:daemon = $null
    }
    [System.Windows.Forms.Application]::Exit()
}

$form.Add_FormClosing({ $ErrorActionPreference = 'Continue'; Quit-All })
$mini.Add_FormClosing({ $ErrorActionPreference = 'Continue'; Quit-All })

$null = Resolve-Color
Show-Mini
[System.Windows.Forms.Application]::Run()