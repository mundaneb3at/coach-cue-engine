# Register, inspect, or unregister the CoachCueEngine scheduled task.
# 0x800710E0 after a missed/asleep invocation is expected-normal: the task
# instance did not start. Freshness is still enforced by cue_engine.py.
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateSet('Register', 'Inspect', 'Unregister')]
    [string]$Action = 'Inspect',
    [string]$DataPath,
    [string]$PythonwPath,
    [string]$WebhookEnv = 'COACH_WEBHOOK_URL'
)

$ErrorActionPreference = 'Stop'
$TaskName = 'CoachCueEngine'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnginePath = Join-Path $ProjectRoot 'cue_engine.py'

function Resolve-Pythonw([string]$Requested) {
    if ($Requested) {
        $resolved = (Resolve-Path -LiteralPath $Requested).Path
    } else {
        $python = Get-Command python.exe -ErrorAction Stop
        $sibling = Join-Path (Split-Path -Parent $python.Source) 'pythonw.exe'
        if (Test-Path -LiteralPath $sibling -PathType Leaf) {
            $resolved = (Resolve-Path -LiteralPath $sibling).Path
        } else {
            $resolved = (Get-Command pythonw.exe -ErrorAction Stop).Source
        }
    }
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf) -or
        $resolved -like '*\WindowsApps\*') {
        throw "A real pythonw.exe is required; pass -PythonwPath explicitly."
    }
    return $resolved
}

function Test-PersistentSecret([string]$Name) {
    $userSet = -not [string]::IsNullOrEmpty(
        [Environment]::GetEnvironmentVariable($Name, 'User'))
    $machineSet = -not [string]::IsNullOrEmpty(
        [Environment]::GetEnvironmentVariable($Name, 'Machine'))
    return ($userSet -or $machineSet)
}

function Show-And-VerifyTask {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop
    $trigger = $task.Triggers | Select-Object -First 1
    $interval = [TimeSpan]$trigger.Repetition.Interval
    $duration = [TimeSpan]$trigger.Repetition.Duration
    $limit = [TimeSpan]$task.Settings.ExecutionTimeLimit
    $scheduledAction = $task.Actions | Select-Object -First 1
    $checks = [ordered]@{
        ExecuteIsPythonw = ([IO.Path]::GetFileName($scheduledAction.Execute) -ieq 'pythonw.exe')
        EngineArgumentPresent = ($scheduledAction.Arguments -like "*$EnginePath*")
        DataDirArgumentPresent = ($scheduledAction.Arguments -like '*--data-dir*')
        WorkingDirectoryExact = ($scheduledAction.WorkingDirectory -eq $ProjectRoot)
        IntervalPT5M = ($interval.TotalMinutes -eq 5)
        DurationP1D = ($duration.TotalDays -eq 1)
        StartWhenAvailableFalse = (-not $task.Settings.StartWhenAvailable)
        MultipleInstancesIgnoreNew = ([string]$task.Settings.MultipleInstances -eq 'IgnoreNew')
        ExecutionLimitTwoMinutes = ($limit.TotalMinutes -eq 2)
    }
    $checks.GetEnumerator() | ForEach-Object {
        [pscustomobject]@{ Property = $_.Key; Verified = $_.Value }
    } | Format-Table -AutoSize
    if ($checks.Values -contains $false) { throw 'Scheduled task verification failed.' }
    $hexResult = '0x{0:X8}' -f ([uint32]$info.LastTaskResult)
    Write-Host "LastTaskResult: $hexResult"
    Write-Host '0x800710E0 is expected-normal after a missed/asleep invocation.'
    Write-Host ("Webhook environment variable exists persistently: {0}" -f
        (Test-PersistentSecret $WebhookEnv))
}

switch ($Action) {
    'Register' {
        if (-not $DataPath) { throw '-DataPath is required for Register.' }
        if (-not (Test-PersistentSecret $WebhookEnv)) {
            throw "Webhook environment variable is not present in User or Machine scope."
        }
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            throw "Task already exists. Inspect or unregister it first."
        }
        $pythonw = Resolve-Pythonw $PythonwPath
        $data = [IO.Path]::GetFullPath($DataPath)
        $taskAction = New-ScheduledTaskAction -Execute $pythonw `
            -Argument ('"{0}" --data-dir "{1}"' -f $EnginePath, $data) `
            -WorkingDirectory $ProjectRoot
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date
        $trigger.Repetition.Interval = 'PT5M'
        $trigger.Repetition.Duration = 'P1D'
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable:$false `
            -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
        Register-ScheduledTask -TaskName $TaskName -Action $taskAction `
            -Trigger $trigger -Settings $settings `
            -Description 'Fresh cues only; no late wake catch-up'
        Show-And-VerifyTask
    }
    'Inspect' { Show-And-VerifyTask }
    'Unregister' {
        if ($PSCmdlet.ShouldProcess($TaskName, 'Unregister scheduled task')) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }
    }
}