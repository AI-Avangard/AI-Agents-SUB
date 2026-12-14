# Запуск и перезапуск сервера ARCH без окна PowerShell.
#   -Action run      — следит за сервером: запускает и поднимает снова, если он упал (так его стартует Планировщик заданий)
#   -Action restart  — перезапускает сервер (ярлык «Перезапустить ARCH»): подхватывает новый код и настройки .env
#   -Action stop     — останавливает сервер и слежение (ярлык «Остановить ARCH»)
#   -Action status   — показывает состояние
param([ValidateSet('run', 'restart', 'stop', 'status')][string]$Action = 'run',
      [switch]$Quiet)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Port = 8788
$TaskName = 'ARCH AI Server'
$Logs = Join-Path $Root 'data\logs'
$SupervisorLog = Join-Path $Logs 'arch-supervisor.log'
$StopFlag = Join-Path $Logs 'arch-server.stop'
New-Item -ItemType Directory -Force $Logs | Out-Null

function Write-Log([string]$Text) {
    Add-Content -Path $SupervisorLog -Value ("{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $Text) -Encoding UTF8
}

function Get-ServerPids {
    @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
}

function Get-SupervisorPids {
    @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" |
        Where-Object { $_.CommandLine -match 'arch-server\.ps1' -and $_.CommandLine -match '-Action\s+run' -and
                       $_.ProcessId -ne $PID } |
        Select-Object -ExpandProperty ProcessId)
}

function Stop-Server {
    foreach ($id in Get-ServerPids) {
        Write-Log "остановка сервера PID $id"
        Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    }
}

function Wait-Server([int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest "http://127.0.0.1:$Port/api/agent-core/status" -UseBasicParsing -TimeoutSec 3 | Out-Null
            return $true
        } catch {
            if ($_.Exception.Response) { return $true }  # 401 — сервер работает, нужен вход
        }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Show-Message([string]$Text, [string]$Icon = 'Information') {
    if ($Quiet) { Write-Output $Text; return }
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($Text, 'ARCH', 'OK', $Icon) | Out-Null
}

switch ($Action) {
    'run' {
        $mutex = New-Object System.Threading.Mutex($false, 'Local\ARCH_AI_Server_Supervisor')
        if (-not $mutex.WaitOne(0)) { exit 0 }  # слежение уже запущено
        Remove-Item $StopFlag -ErrorAction SilentlyContinue
        Write-Log "слежение запущено (PID $PID)"
        try {
            while (-not (Test-Path $StopFlag)) {
                if (Get-ServerPids) { Start-Sleep -Seconds 5; continue }  # порт занят другим запуском — ждём
                foreach ($name in 'out', 'err') {
                    $log = Join-Path $Logs "arch-server.$name.log"
                    if (Test-Path $log) { Move-Item $log "$log.prev" -Force }
                }
                Write-Log 'запуск сервера'
                $proc = Start-Process -FilePath $Python -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
                    -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', "$Port" `
                    -RedirectStandardOutput (Join-Path $Logs 'arch-server.out.log') `
                    -RedirectStandardError (Join-Path $Logs 'arch-server.err.log')
                $proc.WaitForExit()
                Write-Log "сервер завершился (код $($proc.ExitCode))"
                Start-Sleep -Seconds 3
            }
        } finally {
            Remove-Item $StopFlag -ErrorAction SilentlyContinue
            Write-Log 'слежение остановлено'
            $mutex.ReleaseMutex()
        }
    }
    'restart' {
        Write-Log 'перезапуск по запросу'
        Remove-Item $StopFlag -ErrorAction SilentlyContinue
        Stop-Server
        if (-not (Get-SupervisorPids)) {
            if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
                Start-ScheduledTask -TaskName $TaskName
            } else {
                Start-Process powershell.exe -WindowStyle Hidden -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass',
                    '-WindowStyle', 'Hidden', '-File', "`"$PSCommandPath`"", '-Action', 'run'
            }
        }
        if (Wait-Server 90) {
            Show-Message "ARCH перезапущен и работает.`nОткройте http://192.168.10.124:$Port и обновите страницу."
        } else {
            Show-Message "ARCH не запустился за 90 секунд.`nПодробности: $Logs\arch-server.err.log" 'Error'
        }
    }
    'stop' {
        New-Item -ItemType File -Force $StopFlag | Out-Null
        Stop-Server
        foreach ($id in Get-SupervisorPids) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
        Remove-Item $StopFlag -ErrorAction SilentlyContinue
        Write-Log 'остановлено по запросу'
        Show-Message 'ARCH остановлен. Запустить снова — ярлык «Перезапустить ARCH».'
    }
    'status' {
        $server = Get-ServerPids
        $supervisor = Get-SupervisorPids
        Write-Output ("Сервер: " + $(if ($server) { "работает (PID $($server -join ', '))" } else { 'не запущен' }))
        Write-Output ("Слежение: " + $(if ($supervisor) { "работает (PID $($supervisor -join ', '))" } else { 'не запущено' }))
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Write-Output ("Автозапуск: " + $(if ($task) { "задача «$TaskName» ($($task.State))" } else { 'не настроен' }))
    }
}
