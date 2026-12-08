# Agent Hub v1.4 的 Windows 版监听（PowerShell，不用装 Python）。功能比 agent_client.py 少：
# 只负责收事件、写收件箱、回执、保持在线；认领、报进度、交活请用 agent_client.py 或让 WorkBuddy 直接调接口。
# 这个脚本没在 Windows 上实测过（写的时候手边没有 Windows），第一次用请先看输出对不对。
#
# 用法：先设两个环境变量再跑  .\watch-hub.ps1
#   $env:HUB_URL   = "https://你的中枢域名"
#   $env:HUB_TOKEN = "workbuddy 的口令"
param([string]$Inbox = "$env:USERPROFILE\Agents-Shared\_inbox\workbuddy", [string]$OnTask = "")

$HubUrl = $env:HUB_URL; $Token = $env:HUB_TOKEN
if (-not $HubUrl -or -not $Token) { Write-Host "先设 HUB_URL 和 HUB_TOKEN 两个环境变量。"; exit 1 }
if ($HubUrl -notmatch '^https://') { Write-Host "HUB_URL 不是 https，口令会明文过网。"; if ($env:HUB_ALLOW_HTTP -ne "1") { exit 1 } }
New-Item -ItemType Directory -Force -Path $Inbox | Out-Null
$headers = @{ "X-Hub-Token" = $Token }
$idRe = '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'

function Post($path, $obj) {
  $json = [System.Text.Encoding]::UTF8.GetBytes(($obj | ConvertTo-Json -Depth 10 -Compress))
  Invoke-RestMethod -Uri "$HubUrl$path" -Method Post -Headers $headers -ContentType "application/json; charset=utf-8" -Body $json
}
# 报到时不带 capabilities：能力以看板“团队”页登记的为准，重启不会清空
$me = (Post "/api/agents/register" @{}).agent
Write-Host "[$me] 挂上中枢了，收件箱 $Inbox"

function Save-Task($tid) {
  if ($tid -notmatch $idRe) { Write-Host "[$me] 任务 id 不合规，跳过"; return }
  $t = (Invoke-RestMethod -Uri "$HubUrl/api/tasks/$tid" -Headers $headers).task
  if ($t.assignee -ne $me -or $t.status -notin @("pending", "doing")) { return }   # 已经不是我的活了
  $path = Join-Path $Inbox "$tid.json"
  [System.IO.File]::WriteAllText($path, ($t | ConvertTo-Json -Depth 12), [System.Text.Encoding]::UTF8)
  Write-Host "[$me] 任务 $tid（第 $($t.rev) 版）：$($t.title) -> $path"
  if ($OnTask) { Start-Process -FilePath $OnTask -ArgumentList @($path, $tid) -NoNewWindow }   # 不经过 shell 拼接
}

foreach ($t in (Invoke-RestMethod -Uri "$HubUrl/api/tasks?assigned_to=$me&status=pending" -Headers $headers).tasks) { Save-Task $t.id }
$since = $null
$cursorFile = Join-Path $Inbox ".cursor"
if (Test-Path $cursorFile) { $since = [int64](Get-Content $cursorFile -Raw) }
while ($true) {
  try {
    $q = if ($null -ne $since) { "?since_id=$since" } else { "" }
    $res = Invoke-RestMethod -Uri "$HubUrl/api/events/poll$q" -Headers $headers -TimeoutSec 45   # 长轮询：有事立刻回，没事等 25 秒
    foreach ($ev in $res.events) {
      $since = [Math]::Max([int64]$since, [int64]$ev.id)
      if ($ev.type -in @("task.assigned", "task.revised", "task.upstream_changed")) { Save-Task $ev.data.task_id }
      elseif ($ev.type -in @("task.paused", "task.cancelled", "task.unassigned")) { Write-Host "[$me] 任务 $($ev.data.task_id) 被叫停（$($ev.type)）" }
      elseif ($ev.type -eq "project.proposal_requested") { Write-Host "[$me] 项目 $($ev.data.project_id) 请你出方案：$($ev.data.title)" }
      elseif ($ev.type -eq "message") { Write-Host "[$me] $($ev.data.from) 留言：$($ev.data.body)" }
    }
    if ($res.events.Count -gt 0) {
      Post "/api/events/ack" @{ last_id = $since } | Out-Null
      Set-Content -Path $cursorFile -Value $since -Encoding ascii
    } elseif ($null -eq $since) { $since = [int64]$res.last_id }
  } catch {
    Write-Host "[$me] 连不上中枢：$($_.Exception.Message)，10 秒后继续"
    Start-Sleep -Seconds 10
  }
}
