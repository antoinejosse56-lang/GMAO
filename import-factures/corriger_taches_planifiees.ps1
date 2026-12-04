# Recree les taches "GMAO Import Documents" et "GMAO Import Releve" comme les autres taches GMAO :
# executees quand la session JOSSE est ouverte (pas de mot de passe stocke), autorisees sur batterie,
# et rattrapees apres une execution manquee. Memes horaires (toutes les heures) et memes scripts.
# Le script se relance tout seul en administrateur (Windows demande une confirmation).

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
  Write-Host "Relance en administrateur - validez la fenetre Windows qui s'ouvre..." -ForegroundColor Yellow
  Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
  exit
}

$wd = $PSScriptRoot
$defs = @(
  @{Motif='GMAO Import Documents'; Cmd='run_import_documents.cmd'; Debut='2026-09-23 08:01:32'},
  @{Motif='GMAO Import Rel*';      Cmd='run_import_releve.cmd';    Debut='2026-09-24 09:33:01'}
)
foreach ($d in $defs) {
  try {
    $tache = Get-ScheduledTask -TaskName $d.Motif -ErrorAction Stop | Select-Object -First 1
    $nom = $tache.TaskName
    $action = New-ScheduledTaskAction -Execute $d.Cmd -WorkingDirectory $wd
    $trig = New-ScheduledTaskTrigger -Daily -At ([datetime]$d.Debut)
    $trig.Repetition = (New-ScheduledTaskTrigger -Once -At ([datetime]$d.Debut) -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Days 1)).Repetition
    $princ = New-ScheduledTaskPrincipal -UserId 'JOSSE' -LogonType Interactive -RunLevel Limited
    $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 72)
    Unregister-ScheduledTask -TaskName $nom -Confirm:$false -ErrorAction Stop
    Register-ScheduledTask -TaskName $nom -Action $action -Trigger $trig -Principal $princ -Settings $set -ErrorAction Stop | Out-Null
    Write-Host ("{0} : recree." -f $nom) -ForegroundColor Green
  } catch { Write-Host ("{0} : ECHEC - {1}" -f $d.Motif, $_.Exception.Message) -ForegroundColor Red }
}
Write-Host ""
Get-ScheduledTask | Where-Object { $_.TaskName -match '^GMAO' } | ForEach-Object {
  "{0,-30} session={1,-11} batterie_interdit={2} rattrapage={3}" -f $_.TaskName,$_.Principal.LogonType,$_.Settings.DisallowStartIfOnBatteries,$_.Settings.StartWhenAvailable }
Read-Host "Termine - appuyez sur Entree pour fermer"
