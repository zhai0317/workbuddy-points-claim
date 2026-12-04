# WorkBuddy auto-signin - one-click setup for a NEW Windows device
# Usage: right-click > Run with PowerShell, or:
#   powershell -ExecutionPolicy Bypass -File .\setup-new-device.ps1
#
# What it does:
#   1. Find pythonw.exe (PATH / common folders / WorkBuddy bundled Python)
#   2. Verify signin.py can see the WorkBuddy credential (doctor)
#   3. Register 3 scheduled tasks: signin, poll, and the web dashboard
# All output is ASCII-only to avoid encoding issues on Windows PowerShell 5.1.

$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Signin = Join-Path $Dir "signin.py"
$Dashboard = Join-Path $Dir "dashboard_server.py"

function Write-Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "    [OK] $msg" -ForegroundColor Green }
function Write-Warn($msg) { Write-Host "    [!!] $msg" -ForegroundColor Yellow }

# ---------- 1. locate pythonw ----------
Write-Step "Locating pythonw.exe"

$pythonw = $null
$c = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if ($c -and (Test-Path -LiteralPath $c)) { $pythonw = $c }
if (-not $pythonw) {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($py) {
        $c = Join-Path (Split-Path $py) "pythonw.exe"
        if (Test-Path -LiteralPath $c) { $pythonw = $c }
    }
}
if (-not $pythonw) {
    # WorkBuddy bundles its own Python - very likely present on this machine
    foreach ($pat in @(
        "$env:USERPROFILE\.workbuddy\binaries\python\versions\*\pythonw.exe",
        "C:\Python3*\pythonw.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe",
        "C:\Program Files\Python3*\pythonw.exe"
    )) {
        $hit = Get-ChildItem $pat -ErrorAction SilentlyContinue |
               Sort-Object FullName -Descending | Select-Object -First 1
        if ($hit) { $pythonw = $hit.FullName; break }
    }
}
if (-not $pythonw) {
    $launcher = Join-Path $env:SystemRoot "py.exe"
    if (Test-Path -LiteralPath $launcher) {
        $exe = (& $launcher -3 -c "import sys;print(sys.executable)" 2>$null | Select-Object -Last 1)
        if ($exe) {
            $c = Join-Path (Split-Path $exe.Trim()) "pythonw.exe"
            if (Test-Path -LiteralPath $c) { $pythonw = $c }
        }
    }
}
if (-not $pythonw -or -not (Test-Path -LiteralPath $pythonw)) {
    Write-Warn "pythonw.exe not found."
    Write-Host "    Install Python 3 from https://www.python.org/downloads/"
    Write-Host "    (check 'Add Python to PATH'), then run this script again."
    exit 1
}
Write-Ok "pythonw = $pythonw"

if (-not (Test-Path -LiteralPath $Signin))   { Write-Warn "signin.py missing in $Dir"; exit 1 }
if (-not (Test-Path -LiteralPath $Dashboard)) { Write-Warn "dashboard_server.py missing - dashboard task will be skipped" }
Write-Ok "Folder = $Dir"

# ---------- 2. credential check ----------
Write-Step "Checking WorkBuddy credential (doctor)"
$pythonExe = Join-Path (Split-Path $pythonw) "python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) { $pythonExe = $pythonw }
Push-Location $Dir
try {
    $doctor = & $pythonExe $Signin doctor 2>&1 | Out-String
} finally { Pop-Location }
if ($doctor -match 'AUTH_READY') {
    Write-Ok "Credential readable (AUTH_READY)"
    $rt = [regex]::Match($doctor, '"runtime"\s*:\s*"([^"]+)"')
    if ($rt.Success) { Write-Ok "Runtime = $($rt.Groups[1].Value)" }
} else {
    Write-Warn "Credential check did not return AUTH_READY:"
    Write-Host $doctor
    Write-Host "    Make sure WorkBuddy desktop is installed AND logged in with the SAME account."
    Write-Host "    Continuing anyway - tasks may still work after you log in."
}

# ---------- 3. register tasks ----------
Write-Step "Registering scheduled tasks"
$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited

# Task 1: daily signin at 00:05
$act1 = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Signin`" silent"
$tri1 = New-ScheduledTaskTrigger -Daily -At "00:05"
$set1 = New-ScheduledTaskSettingsSet -StartWhenAvailable -Hidden -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "WorkBuddyAutoSignin" -TaskPath "\" -Action $act1 -Trigger $tri1 -Settings $set1 -Principal $principal -Description "WorkBuddy daily auto signin (silent, zero token)" -Force | Out-Null
Write-Ok "WorkBuddyAutoSignin (daily 00:05)"

# Task 2: poll every 4 hours (00:00 / 06:00 / 12:00 / 18:00)
$act2 = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Signin`" silent-poll"
$tri2 = @()
foreach ($hh in @("00:00","06:00","12:00","18:00")) { $tri2 += New-ScheduledTaskTrigger -Daily -At $hh }
$set2 = New-ScheduledTaskSettingsSet -StartWhenAvailable -Hidden -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "WorkBuddyGrowthPoll" -TaskPath "\" -Action $act2 -Trigger $tri2 -Settings $set2 -Principal $principal -Description "WorkBuddy poll (catch-up signin + growth center)" -Force | Out-Null
Write-Ok "WorkBuddyGrowthPoll (00/06/12/18)"

# Task 3: web dashboard at logon
if (Test-Path -LiteralPath $Dashboard) {
    $act3 = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Dashboard`""
    $tri3 = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $set3 = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName "WorkBuddySigninDashboard" -TaskPath "\" -Action $act3 -Trigger $tri3 -Settings $set3 -Principal $principal -Description "Local web dashboard for WorkBuddy signin (127.0.0.1:18765)" -Force | Out-Null
    Start-ScheduledTask -TaskName "WorkBuddySigninDashboard" -TaskPath "\"
    Write-Ok "WorkBuddySigninDashboard (at logon, started)"
}

# ---------- 4. summary ----------
Write-Step "Done - current status"
foreach ($n in @("WorkBuddyAutoSignin","WorkBuddyGrowthPoll","WorkBuddySigninDashboard")) {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($t) {
        $i = Get-ScheduledTaskInfo -TaskName $n
        Write-Host ("    {0}: {1} | Next={2}" -f $n, $t.State, $i.NextRunTime)
    }
}
Write-Host "`n    Dashboard: http://127.0.0.1:18765/"
Write-Host "    (If port 18765 is busy, edit PORT in dashboard_server.py)`n"



