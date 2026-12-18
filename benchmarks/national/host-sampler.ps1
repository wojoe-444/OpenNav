# Host load during the conforming G9 runs: every 30 s, total CPU, the WSL VM's share (vmmemWSL), the rest
# ("others", % of the host), disk bytes/s and game processes. One CSV line per sample; runs until stop file or 16 h.
$out = 'C:\Users\walte\opennav-data\logs\host-sampler.csv'
$stop = 'C:\Users\walte\opennav-data\logs\host-sampler.stop'
$ncpu = [Environment]::ProcessorCount
if (-not (Test-Path $out)) { 'time,total_pct,wsl_vm_pct,others_pct,disk_Bps,game_procs,top_other' | Out-File $out -Encoding ascii }
$end = (Get-Date).AddHours(16)
while (-not (Test-Path $stop) -and (Get-Date) -lt $end) {
  $s = (Get-Counter '\Processor(_Total)\% Processor Time','\PhysicalDisk(_Total)\Disk Bytes/sec','\Process(*)\% Processor Time' -SampleInterval 5 -MaxSamples 1 -ErrorAction SilentlyContinue).CounterSamples
  $tot = ($s | Where-Object { $_.Path -like '*\processor(_total)\*' }).CookedValue
  $disk = ($s | Where-Object { $_.Path -like '*physicaldisk*' }).CookedValue
  $procs = $s | Where-Object { $_.Path -like '*\process(*' -and $_.InstanceName -notin '_total','idle' }
  $wsl = (($procs | Where-Object { $_.InstanceName -like 'vmmemwsl*' } | Measure-Object CookedValue -Sum).Sum) / $ncpu
  $top = ($procs | Where-Object { $_.InstanceName -notlike 'vmmemwsl*' } | Sort-Object CookedValue -Descending | Select-Object -First 3 | ForEach-Object { '{0}:{1:F0}' -f $_.InstanceName, ($_.CookedValue / $ncpu) }) -join ' '
  $game = @(Get-Process javaw,Minecraft* -ErrorAction SilentlyContinue).Count
  '{0},{1:F1},{2:F1},{3:F1},{4:F0},{5},{6}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $tot, $wsl, [math]::Max(0, $tot - $wsl), $disk, $game, $top | Out-File $out -Append -Encoding ascii
  Start-Sleep -Seconds 25
}

