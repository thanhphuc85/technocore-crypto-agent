# Đặt lịch Windows Task Scheduler: mỗi 30 phút chạy tools/send_presigned_claim.py (xin faucet testnet bằng chữ ký
# đã ký sẵn — KHÔNG cần seed). Script tự bỏ qua khi chưa tới giờ, nên chạy dày cũng không gửi thừa yêu cầu.
#
# Chạy một lần trong PowerShell (không cần quyền admin), từ thư mục repo:
#   powershell -ExecutionPolicy Bypass -File tools\install_faucet_task.ps1
# Gỡ lịch:
#   Unregister-ScheduledTask -TaskName "FLOP testnet faucet claim" -Confirm:$false
# Nhật ký: %LOCALAPPDATA%\flop-faucet\claim.log

$ErrorActionPreference = "Stop"
$TaskName = "FLOP testnet faucet claim"
$Repo = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $Repo "tools\send_presigned_claim.py"
$Python = (Get-Command python -ErrorAction Stop).Source
$LogDir = Join-Path $env:LOCALAPPDATA "flop-faucet"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "claim.log"

if (-not (Test-Path (Join-Path $env:USERPROFILE ".flop-faucet\faucet_presigned.json"))) {
    Write-Warning "Chưa có file chữ ký ký sẵn. Chạy trước: python tools\presign_faucet.py --expect <địa chỉ ví agent>"
}

# cmd /c để ghi nhật ký (stdout + stderr) nối vào claim.log; PYTHONIOENCODING để tiếng Việt không vỡ.
$Arg = "/c set PYTHONIOENCODING=utf-8 && `"$Python`" `"$Script`" >> `"$Log`" 2>&1"
$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $Arg -WorkingDirectory $Repo
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 30)
$Settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "Gửi yêu cầu xin faucet FLOP testnet đã ký sẵn khi tới giờ (không lưu seed)." -Force | Out-Null

Write-Host "Đã đặt lịch '$TaskName': mỗi 30 phút, đánh thức máy nếu đang ngủ, chạy bù nếu lỡ giờ."
Write-Host "Nhật ký: $Log"
