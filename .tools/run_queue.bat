@echo off
rem Roda a fila automatica de cards do PUG em sessoes sucessivas do Claude Code.
rem O runner (queue_runner.py) nasce num console proprio e escondido, independente da
rem janela que o chamou, e este .bat fica acompanhando o log ate ele encerrar; rodado em
rem segundo plano pelo Claude Code, o acompanhamento e o "1 shell" do menu inferior que
rem diz ao dev que a fila ainda roda.
rem -NoWatch so lanca e volta; status, stop e --dry-run rodam direto. Opcoes (--limit,
rem --max-sessions, --model, --effort, --account, --resume) em .tools/queue_runner.py; o
rem lancador e .tools/launch_queue.ps1.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_queue.ps1" %*
