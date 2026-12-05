<#
Sobe o runner da fila (queue_runner.py) num console proprio e escondido, independente da
sessao do Claude Code que o lanca, e fica acompanhando o log ate o runner encerrar.

Rodado em segundo plano pelo Claude Code (run_in_background), o acompanhamento e o "1 shell"
do menu inferior: diz ao dev que a fila ainda roda e some quando ela termina. Fechar a sessao
mata so o acompanhamento, nunca a fila. Licao do 3d World (2026-11-02): o runner lancado como
tarefa de fundo da propria sessao sobrevivia ao fechamento da janela, mas o `claude -p`
seguinte herdava o console morto e nascia morto (codigo 3221225794, 0xC0000142).

  .tools\run_queue.bat [-NoWatch] [opcoes do queue_runner.py]
  powershell -NoProfile -ExecutionPolicy Bypass -File .tools\launch_queue.ps1 [-NoWatch] [opcoes]

-NoWatch so lanca e volta. `status`, `stop` e `--dry-run` rodam direto, no console de quem
chamou. Parar a fila e `python .tools/queue_runner.py stop`, nunca fechar janela. Log do
runner: %TEMP%\pug-queue\runner-<data-hora>.log; os logs por sessao ficam na pasta
<data-hora>\ ao lado.
#>
param(
	[switch]$NoWatch,
	[Parameter(ValueFromRemainingArguments = $true)]
	[string[]]$RunnerArgs
)
$ErrorActionPreference = 'Stop'
if (-not $RunnerArgs) { $RunnerArgs = @() }
$repo = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot 'queue_runner.py'

if ($RunnerArgs -contains 'status' -or $RunnerArgs -contains 'stop' -or $RunnerArgs -contains '--dry-run') {
	& python $runner @RunnerArgs
	exit $LASTEXITCODE
}

# As variaveis de identidade da sessao do Claude Code nao descem ao runner, para o `claude -p`
# dele nascer isolado. CLAUDE_CONFIG_DIR fica: a fila usa a conta de quem a lanca (decisao do
# dev de 2026-12-05), salvo `--account` do runner.
foreach ($name in 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_CHILD_SESSION', 'CLAUDE_PID',
		'CLAUDE_CODE_MESSAGING_SOCKET', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_BRIDGE_SESSION_ID',
		'CLAUDE_CODE_SESSION_ATTENDED', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_EXECPATH') {
	Remove-Item "Env:\$name" -ErrorAction SilentlyContinue
}

$logDir = Join-Path $env:TEMP 'pug-queue'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ('runner-' + (Get-Date -Format 'yyyy-MM-dd-HHmm') + '.log')
$quoted = ($RunnerArgs | ForEach-Object { '"' + $_ + '"' }) -join ' '
$cmdArgs = '/c python "' + $runner + '" ' + $quoted + ' > "' + $log + '" 2>&1'
$proc = Start-Process -FilePath 'cmd.exe' -ArgumentList $cmdArgs -WorkingDirectory $repo -WindowStyle Hidden -PassThru
Write-Output ('[launch] runner da fila num console proprio (cmd pid ' + $proc.Id + '); log: ' + $log)
Write-Output '[launch] parar: python .tools/queue_runner.py stop (nunca fechar janela)'
if ($NoWatch) { exit 0 }

# Acompanha o log ate o runner encerrar: o processo cmd morre junto com o python.
function Write-NewLog([ref]$Position) {
	if (-not (Test-Path $log)) { return }
	$stream = [IO.File]::Open($log, 'Open', 'Read', 'ReadWrite')
	try {
		if ($stream.Length -gt $Position.Value) {
			$stream.Seek($Position.Value, 'Begin') | Out-Null
			$buffer = New-Object byte[] ($stream.Length - $Position.Value)
			$read = $stream.Read($buffer, 0, $buffer.Length)
			$Position.Value += $read
			[Console]::Out.Write([Text.Encoding]::UTF8.GetString($buffer, 0, $read))
		}
	} finally {
		$stream.Close()
	}
}
$pos = 0
while (-not $proc.HasExited) {
	Start-Sleep -Seconds 5
	Write-NewLog ([ref]$pos)
}
Write-NewLog ([ref]$pos)
Write-Output ('[launch] o runner da fila encerrou (codigo ' + $proc.ExitCode + ')')
exit $proc.ExitCode
