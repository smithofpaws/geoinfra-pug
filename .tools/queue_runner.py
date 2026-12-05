#!/usr/bin/env python3
"""Roda a fila automatica de cards do PUG em sessoes sucessivas do Claude Code.

    .tools\\run_queue.bat [-NoWatch] [opcoes]      # o jeito padrao no Windows (console proprio + acompanhamento)
    python .tools/queue_runner.py                 # ate a fila esvaziar, um card bloquear ou o teto de sessoes
    python .tools/queue_runner.py --limit 40 --max-sessions 20 --model opus --effort high --account diego
    python .tools/queue_runner.py --dry-run       # pre-condicoes e o prompt, sem abrir sessao
    python .tools/queue_runner.py status          # o estado que os hooks gravaram
    python .tools/queue_runner.py stop            # para depois do card em andamento
    python .tools/queue_runner.py --resume [LOG]  # retoma o card in_progress que uma sessao morta deixou

Ideia trazida do 3d World (2026-12-05), enxugada para o PUG: uma conta so, sem
rotacao nem modelo de reserva, e card bloqueado para a fila (regra do PUG).

Cada sessao e um `claude -p` novo, com contexto zerado, que recebe o modo fila da
skill godot-session-setup como pedido explicito do dev. Dentro da sessao o hook
PreToolUse de `Workflow` (.tools/claude_hooks.py) recusa iniciar OUTRO card quando
o contexto passa do teto (40% por padrao, PUG_QUEUE_CONTEXT_LIMIT); a sessao fecha o
card aberto, commita o handoff e encerra. Entre uma sessao e outra este runner le o
indice de cards e .claude/queue/state.json (gravado pelos hooks) e decide: reabrir (a
sessao fechou ao menos um card, o contexto chegou ao teto e sobram cards `ready`),
parar (card bloqueado, `ready` que ficou `in_progress`, working tree sujo, sessao sem
progresso, erro) ou terminar (sem `ready`). So as sessoes deste runner podem rodar o
pipeline: ele poe PUG_QUEUE_RUNNER=1 no ambiente delas, e o hook recusa o pipeline
sem essa marca (decisao do dev de 2026-12-05).

Limite de uso ("You've hit your 5-hour limit · resets 2:30am", ou o semanal, "resets
Nov 9, 10am"): a sessao morre e, se havia card em voo, ele fica `in_progress` com a
arvore do run. O runner dorme ate o reset (+2 min) e reabre uma sessao de retomada (ate
MAX_RESUMES por card): o prompt manda medir a arvore e disparar o pipeline com
`args.resume`, que o Design e o Implement leem para validar a spec.md e completar a
arvore em vez de refazer; com o run ja terminado, so o fecho. Uma sessao que morre
ate o turno DEAD_START_TURNS nao gasta retomada. Reset que o runner nao sabe ler
(o aviso antigo de limite do modelo, sem horario) para a fila. `--resume [LOG]` faz o
mesmo ao iniciar, para o `current_card` de state.json, aceitando o working tree sujo.

Conta: a do CLAUDE_CONFIG_DIR de quem lanca (decisao do dev de 2026-12-05);
`--account <nome>` ou PUG_QUEUE_ACCOUNT escolhem outra (`diego` e a padrao, em
~/.claude; as outras moram em ~/.claude-<nome>). O login e conferido no lancamento.

Parar depois do card em andamento: `queue_runner.py stop` cria .claude/queue/stop; o
hook recusa o proximo card, a sessao fecha o aberto, commita o handoff e encerra, e o
runner para. Um `stop` antigo e apagado quando o runner comeca.

Lancamento no Windows: `.tools/run_queue.bat` -> `.tools/launch_queue.ps1` sobe este
runner num console proprio e escondido e acompanha o log. Nunca este script direto como
tarefa de fundo de uma sessao do Claude Code no Windows: o `claude -p` seguinte herda o
console morto e nasce morto (codigo 3221225794, 0xC0000142; licao do 3d World).

Logs: <TEMP>/pug-queue/<data-hora>/session-N.jsonl (stream-json cru) e .log; o stdout
do runner em <TEMP>/pug-queue/runner-<data-hora>.log quando lancado pelo .bat.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CARDS_DIR = REPO_ROOT / "Cards"
CARDS_INDEX = CARDS_DIR / "README.md"
SETUP_SKILL = ".claude/skills/godot-session-setup/SKILL.md"
PIPELINE = ".claude/workflows/godot-feature-pipeline.js"
QUEUE_STATE = Path(os.environ.get("PUG_QUEUE_STATE") or (REPO_ROOT / ".claude" / "queue" / "state.json"))
QUEUE_STOP = Path(os.environ.get("PUG_QUEUE_STOP") or (REPO_ROOT / ".claude" / "queue" / "stop"))
LIMIT_DEFAULT = 40
MAX_SESSIONS_DEFAULT = 20
MAX_RESUMES = 4  # retomadas do mesmo card antes de parar
DEAD_START_TURNS = 2  # uma sessao que morre de limite ate este turno nao gasta retomada do card
RESET_MARGIN = datetime.timedelta(minutes=2)
MODEL_ACCOUNT = "account"  # --model account: o padrao da conta
ACCOUNT_INHERIT = "inherit"  # --account inherit: o CLAUDE_CONFIG_DIR de quem lanca
DEFAULT_ACCOUNTS = ("diego", "default", "claude")  # a conta padrao, em ~/.claude
STATUSES = ("todo", "ready", "in_progress", "blocked", "done", "superseded")

USAGE_LIMIT = re.compile(r"You've hit your (.+?) limit\s*·\s*resets\s+([^\n(]+?)\s*(?:\(|$)", re.M)
MODEL_LIMIT = re.compile(r"You've reached your (\S+?) limit\.?\s*Switch to another model", re.I)
SWITCH_MODEL = re.compile(r"Switch to another model", re.I)
RESET_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([ap]m)$", re.I)
RESET_DATE = re.compile(r"^([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)$", re.I)
MONTHS = {name: number for number, name in enumerate(
	("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
RUN_ID = re.compile(r"wf_[0-9a-f]+-[0-9a-z]+")

# Linha do indice: | 0010 | [Titulo](0010-slug/card.md) | in_progress | origem |
INDEX_ROW = re.compile(r"^\|\s*(\d{4})\s*\|\s*\[[^\]]*\]\((?:\./)?([^/)]+)/card\.md\)\s*\|\s*`?([a-z_]+)`?\s*\|")
FRONT_STATUS = re.compile(r"^status:\s*([A-Za-z_]+)\s*$", re.M)


# --- leitura do repositorio ----------------------------------------------------


def frontmatter_status(card_id):
	"""O `status:` do card.md; vazio sem arquivo ou sem frontmatter."""
	try:
		text = (CARDS_DIR / card_id / "card.md").read_text(encoding="utf-8")
	except OSError:
		return ""
	if not text.startswith("---"):
		return ""
	end = text.find("\n---", 3)
	found = FRONT_STATUS.search(text[:end] if end > 0 else text)
	return found.group(1) if found else ""


def card_statuses(index_text=None):
	"""{id: status} na ordem do indice; o card.md vence a celula da linha."""
	if index_text is None:
		index_text = CARDS_INDEX.read_text(encoding="utf-8")
	statuses = {}
	for row in index_text.splitlines():
		match = INDEX_ROW.match(row.strip())
		if not match:
			continue
		card_id = match.group(2)
		status = frontmatter_status(card_id)
		if status not in STATUSES:
			status = match.group(3)
		if status in STATUSES:
			statuses[card_id] = status
	return statuses


def ready_cards(statuses):
	return [card_id for card_id, status in statuses.items() if status == "ready"]


def newly(status, before, after):
	return [card_id for card_id, now in after.items() if now == status and before.get(card_id) != status]


def git_status_short():
	result = subprocess.run(
		["git", "status", "--short"], cwd=str(REPO_ROOT), capture_output=True,
		text=True, encoding="utf-8", errors="replace", timeout=60)
	return (result.stdout or "").strip()


def load_state():
	try:
		return json.loads(QUEUE_STATE.read_text(encoding="utf-8")) or {}
	except (OSError, ValueError):
		return {}


def reset_state(session, limit, ready, log="", current_card=""):
	"""Estado novo por sessao, salvo o card que ela vai retomar (sem ele um `--resume`
	depois de uma retomada morta nao acha o card)."""
	QUEUE_STATE.parent.mkdir(parents=True, exist_ok=True)
	state = {
		"runner": {
			"session": session,
			"limit": limit,
			"started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
			"ready_before": ready,
			"log": log,
		},
	}
	if current_card:
		state["current_card"] = current_card
	QUEUE_STATE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


# --- a sessao ------------------------------------------------------------------


def build_prompt(session, limit, ready, resume=None, dirty=""):
	prompt = (
		"Modo fila (automático) da skill `{skill}`, disparado por `.tools/queue_runner.py` a pedido "
		"do dev: este runner É o pedido explícito dele para rodar a fila e para orquestrar o pipeline "
		"multiagente (`Workflow` com `{pipeline}`). Sessão {session} do runner; teto de contexto {limit:.0f}%. "
		"Raiz do checkout nesta máquina, o `root` dos args do pipeline: `{root}`.\n\n"
		"Regras desta sessão:\n"
		"1. Comece pelo Passo 0 da skill (handoff, `git status --short`, `git log --oneline -5`) e pelas "
		"pré-condições do modo fila. Se uma falhar, grave o handoff dizendo qual, commite-o e encerre o turno.\n"
		"2. Execute os cards `ready` na ordem do índice, um por vez e cada um até o fim (`in_progress`, "
		"`Workflow` com `scriptPath: \"{pipeline}\"` e `args: {{cardId, root}}`, leitura do resultado, fecho, "
		"`done`, commit com lefthook verde), como a skill descreve. Cards `ready` agora: {ready}.\n"
		"3. O hook de `Workflow` recusa iniciar OUTRO card quando o contexto desta sessão passa de "
		"{limit:.0f}%. Ao receber essa recusa não insista e não comece o card por outro caminho: termine o "
		"que estiver aberto, grave `.claude/handoff/latest.md` com o próximo card no \"Próximo passo "
		"concreto\", commite e encerre o turno. O runner abre uma sessão nova, com contexto zerado, e continua.\n"
		"4. Ninguém responde perguntas nesta sessão (é `claude -p`): nunca use AskUserQuestion nem termine "
		"o turno com uma pergunta; o que pediria permissão é negado. Decisão que só o dev pode tomar vira "
		"card `blocked` com o motivo em `review.md`.\n"
		"5. Card que falhou no pipeline (ou a regra 4): `status: blocked` no `card.md` e no índice, o motivo "
		"em `review.md`, handoff e fim do turno. Não reverta nem commite o trabalho desse card: a árvore fica "
		"para o dev, e o runner para a fila.\n"
		"6. Ao terminar por qualquer motivo (fila vazia, teto de contexto, pré-condição) o handoff é "
		"obrigatório e vai num commit próprio, para o runner achar o working tree limpo (com card bloqueado "
		"ele fica no working tree junto com a árvore do card). A última mensagem diz em uma linha o motivo "
		"e o estado da fila.\n"
		"7. O run do pipeline leva tempo e morre se o turno terminar com ele em voo: espere em primeiro "
		"plano, em laços `until … sleep` de até 9,5 min por chamada, até a notificação do Workflow, e só "
		"encerre o turno depois do fecho e do commit do card (ou do handoff)."
	).format(
		skill=SETUP_SKILL, pipeline=PIPELINE, session=session, limit=limit, root=REPO_ROOT.as_posix(),
		ready=", ".join(ready) if ready else "nenhum")
	if resume:
		prompt += "\n\n" + resume_paragraph(resume, ready)
	elif dirty:
		prompt += "\n\n" + dirty_paragraph(dirty)
	return prompt


def resume_paragraph(resume, ready):
	"""O paragrafo de retomada: o card ficou in_progress com a arvore de um run morto."""
	return (
		"Retomada: o card `{card}` está `in_progress` porque a sessão anterior do runner morreu com o run "
		"do pipeline em voo ({reason}). Log dela: {log}; run {run} (os transcripts dos agentes ficam na pasta "
		"`subagents/workflows/{run}/` da sessão, dentro de `projects/` da conta). A árvore contém o que o run "
		"escreveu: a pré-condição de working tree limpo NÃO vale para esse card nesta sessão e nada dele se "
		"reverte (`git checkout --`, `git restore` e `git stash` são proibidos). Antes de qualquer card "
		"`ready`, feche este: (1) leia o log para saber quais fases concluíram, mais `review.md` e "
		"`smoke/smoke.md` do card se existirem; (2) se o log mostra que o run já terminou (a notificação do "
		"Workflow com o resultado chegou antes de a sessão morrer), não o dispare de novo: feche pelo "
		"resultado, como a skill descreve; (3) senão, meça a árvore com o parser (`--editor --quit`) e "
		"`python .tools/guardrails.py` e dispare o pipeline com a nota de retomada nos args: "
		"`Workflow({{scriptPath: \"{pipeline}\", args: {{cardId: \"{card}\", root: \"{root}\", resume: "
		"\"<fases concluídas, portões medidos e o que faltava, em uma frase>\"}}}})`; com `resume` o Design "
		"valida a `spec.md` existente em vez de reescrevê-la e o Implement completa a árvore em vez de "
		"refazê-la; (4) espere em primeiro plano e feche como sempre (fecho, `done`, commit). Só depois siga "
		"a fila: {ready}."
	).format(card=resume["card"], reason=resume["reason"], log=resume["log"] or "desconhecido",
	         run=resume["run"] or "desconhecido", pipeline=PIPELINE, root=REPO_ROOT.as_posix(),
	         ready=", ".join(ready) if ready else "nenhum card ready")


def dirty_paragraph(dirty):
	"""A sessao anterior morreu num limite sem card em voo, mas deixou a arvore suja (um fecho ou handoff pela metade)."""
	return (
		"Árvore herdada: a sessão anterior do runner morreu num limite de uso sem card `in_progress`, mas "
		"deixou o working tree sujo (abaixo). Antes das pré-condições, descubra pelo `git diff` e pelo handoff "
		"o que ficou pela metade (o commit de um card já `done`, um handoff não commitado) e termine só isso, "
		"num commit; nada se reverte. Se não der para saber o que é, grave o handoff dizendo isso e encerre o "
		"turno sem commitar.\n" + dirty
	)


def find_claude():
	return shutil.which("claude") or shutil.which("claude.exe") or ""


def home_dir():
	return os.environ.get("USERPROFILE") or os.environ.get("HOME") or str(Path.home())


def config_dir_for(account):
	"""O CLAUDE_CONFIG_DIR da conta: None herda o de quem lanca; "" e a conta padrao.

	A conta padrao (diego) vive em ~/.claude com o .claude.json em ~, e e escolhida
	LIMPANDO a variavel, nunca apontando ~/.claude (la nao ha .claude.json e o Claude
	Code pediria login de novo). As outras moram em ~/.claude-<nome>.
	"""
	if not account or account == ACCOUNT_INHERIT:
		return None
	if account.lower() in DEFAULT_ACCOUNTS:
		return ""
	return str(Path(home_dir()) / (".claude-" + account))


def account_label(config_dir):
	if config_dir is None:
		inherited = os.environ.get("CLAUDE_CONFIG_DIR", "")
		return "herdada de quem lancou: " + (inherited or "(vazia = conta padrao, ~/.claude)")
	if config_dir == "":
		return "padrao (~/.claude, CLAUDE_CONFIG_DIR limpa)"
	return config_dir


def account_env(env, config_dir):
	if config_dir:
		env["CLAUDE_CONFIG_DIR"] = config_dir
	elif config_dir == "":
		env.pop("CLAUDE_CONFIG_DIR", None)
	return env


def auth_status(claude, config_dir):
	"""O JSON de `claude auth status --json` da conta; {} quando falha ou nao responde em 30 s."""
	env = account_env(dict(os.environ), config_dir)
	try:
		result = subprocess.run(
			[claude, "auth", "status", "--json"], cwd=str(REPO_ROOT), env=env, stdin=subprocess.DEVNULL,
			capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
		return json.loads(result.stdout or "{}") or {}
	except (OSError, ValueError, subprocess.TimeoutExpired):
		return {}


def login_expires(status):
	expires = status.get("loginExpiresAt")
	if not expires:
		return None
	try:
		when = datetime.datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
	except ValueError:
		return None
	return when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)


def login_ok(status, now=None):
	"""Logada e com o login dentro do prazo (o vencido nao se renova e mata a sessao no primeiro turno)."""
	if not status.get("loggedIn"):
		return False
	expires = login_expires(status)
	return expires is None or expires > (now or datetime.datetime.now(datetime.timezone.utc))


def login_label(status):
	if not status.get("loggedIn"):
		return "sem login"
	expires = login_expires(status)
	when = expires.astimezone().strftime("%d/%m %H:%M") if expires else ""
	if not login_ok(status):
		return "login vencido em {} ({})".format(when, status.get("email") or "?")
	return "logada ({}){}".format(status.get("email") or "?", ", vence " + when if when else "")


def brief_tool(name, tool_input):
	tool_input = tool_input or {}
	if name == "Workflow":
		args = tool_input.get("args")
		return "cardId=" + str(args.get("cardId") if isinstance(args, dict) else args)
	for key in ("description", "command", "file_path", "pattern", "skill", "prompt"):
		value = tool_input.get(key)
		if value:
			text = str(value).replace("\r", " ").replace("\n", " ")
			return text if len(text) <= 140 else text[:139] + "…"
	return ""


def render_record(record, console):
	"""Imprime o que interessa de um registro stream-json: texto, ferramenta, fim."""
	kind = record.get("type")
	stamp = time.strftime("%H:%M:%S")
	if kind == "system" and record.get("subtype") == "init":
		console("[{}] sessão {} · modelo {}".format(stamp, record.get("session_id"), record.get("model")))
	elif kind == "assistant":
		for block in (record.get("message") or {}).get("content") or []:
			if block.get("type") == "text" and block.get("text", "").strip():
				console("[{}] {}".format(stamp, block["text"].strip()))
			elif block.get("type") == "tool_use":
				console("[{}]   > {} {}".format(stamp, block.get("name"), brief_tool(block.get("name"), block.get("input"))))
	elif kind == "result":
		console("[{}] fim: {} · turnos {} · erro {}".format(
			stamp, record.get("subtype"), record.get("num_turns"), record.get("is_error")))


def model_label(model):
	return model if model and model != MODEL_ACCOUNT else "padrao da conta"


def session_command(claude, prompt, model, effort):
	"""A linha de comando de uma sessao; `account` (ou vazio) em model deixa o padrao da conta."""
	command = [
		claude, "-p", prompt, "--permission-mode", "auto", "--permission-prompts", "none",
		"--output-format", "stream-json", "--verbose",
		"--allowedTools", "Workflow(godot-feature-pipeline)",
	]
	if model and model != MODEL_ACCOUNT:
		command += ["--model", model]
	if effort:
		command += ["--effort", effort]
	return command


def usage_limit(text):
	"""(tipo, reset) de um aviso de limite de uso, ou None.

	O da conta ("You've hit your 5-hour limit · resets 2:30am") e o do modelo com
	reset ("You've hit your Fable limit · resets Nov 23, 10am (...). Switch to another
	model") trazem o horario; o antigo do modelo ("You've reached your Fable limit.
	Switch to another model to continue.") vem com reset vazio.
	"""
	found = USAGE_LIMIT.search(text or "")
	if found:
		return (found.group(1).strip(), found.group(2).strip())
	found = MODEL_LIMIT.search(text or "")
	return (found.group(1).strip(), "") if found else None


def model_limit(text):
	"""O modelo que o aviso esgotou ("Fable"); vazio para o limite da conta ou sem aviso."""
	found = MODEL_LIMIT.search(text or "")
	if found:
		return found.group(1).strip()
	hit = USAGE_LIMIT.search(text or "")
	return hit.group(1).strip() if hit and SWITCH_MODEL.search(text or "") else ""


def reset_time(reset_text, now):
	"""Proximo instante local de um reset `H[:MM]am|pm` (5 h) ou `Mon D, H[:MM]am|pm` (semanal); None se ilegivel."""
	text = (reset_text or "").strip()
	clock = RESET_CLOCK.match(text)
	dated = None if clock else RESET_DATE.match(text)
	parts = clock.groups() if clock else (dated.groups()[2:] if dated else None)
	if not parts:
		return None
	hour = int(parts[0]) % 12 + (12 if parts[2].lower() == "pm" else 0)
	minute = int(parts[1] or 0)
	if hour > 23 or minute > 59:
		return None
	if dated:
		try:
			candidate = datetime.datetime(now.year, MONTHS.get(dated.group(1).lower(), 0), int(dated.group(2)), hour, minute)
		except ValueError:
			return None
		if candidate < now - datetime.timedelta(days=1):  # "Jan 2" lido em dezembro
			candidate = candidate.replace(year=now.year + 1)
		return candidate
	candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
	if candidate <= now:
		candidate += datetime.timedelta(days=1)
	return candidate


def reset_target(limit_text, now):
	"""O instante de retomar depois do aviso (reset + RESET_MARGIN); None quando nao se sabe quando e."""
	found = usage_limit(limit_text)
	target = reset_time(found[1], now) if found else None
	return target + RESET_MARGIN if target else None


def sleep_until(target, why):
	seconds = max(0.0, (target - datetime.datetime.now()).total_seconds())
	print("[{}] {}: aguardando até {} ({:.0f} min)".format(
		time.strftime("%H:%M:%S"), why, target.strftime("%d/%m %H:%M"), seconds / 60), flush=True)
	time.sleep(seconds)


def resume_info(cards, log_path, limit_text):
	"""O que a sessao de retomada precisa saber do card que a sessao morta deixou in_progress; None sem card."""
	if not cards:
		return None
	run = ""
	try:
		found = RUN_ID.findall(Path(log_path).read_text(encoding="utf-8", errors="replace")) if log_path else []
		run = found[-1] if found else ""
	except OSError:
		pass
	if not limit_text:
		reason = "a sessão anterior encerrou com o run em voo"
	elif model_limit(limit_text):
		reason = "limite do modelo {}: {}".format(model_limit(limit_text), limit_text)
	else:
		reason = "limite de uso da conta: " + limit_text
	return {"card": cards[0], "log": str(log_path) if log_path else "", "run": run, "reason": reason}


def note_record(record, seen):
	"""Guarda o `result` da sessao (o primeiro com turnos: depois do limite o claude -p emite um
	segundo, vazio) e o aviso de limite, que chega como mensagem `assistant` sintetica."""
	if record.get("type") == "result" and (seen["result"] is None or record.get("num_turns")):
		seen["result"] = record
	message = record.get("message") or {}
	if record.get("type") == "assistant" and message.get("model") == "<synthetic>":
		for part in message.get("content") or []:
			text = part.get("text", "") if isinstance(part, dict) else ""
			if usage_limit(text):
				seen["usage_limit"] = text.strip()


def run_session(claude, prompt, env, log_dir, session, model, effort):
	"""Abre um `claude -p` e devolve o registro `result` (ou um sintetico de erro)."""
	command = session_command(claude, prompt, model, effort)
	raw_log = log_dir / "session-{}.jsonl".format(session)
	text_log = log_dir / "session-{}.log".format(session)
	seen = {"result": None, "usage_limit": ""}
	with raw_log.open("w", encoding="utf-8") as raw, text_log.open("w", encoding="utf-8") as text:
		def console(line):
			print(line, flush=True)
			text.write(line + "\n")
			text.flush()
		console("[{}] sessão {} do runner: {}".format(time.strftime("%H:%M:%S"), session, " ".join(command[:1] + command[3:])))
		process = subprocess.Popen(
			command, cwd=str(REPO_ROOT), env=env, stdin=subprocess.DEVNULL,
			stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
			encoding="utf-8", errors="replace", bufsize=1)
		try:
			for line in process.stdout:
				raw.write(line)
				raw.flush()
				stripped = line.strip()
				if not stripped:
					continue
				try:
					record = json.loads(stripped)
				except ValueError:
					console("[{}] | {}".format(time.strftime("%H:%M:%S"), stripped))
					continue
				render_record(record, console)
				note_record(record, seen)
		except KeyboardInterrupt:
			process.terminate()
			console("interrompido pelo teclado; sessão encerrada sem handoff garantido")
			raise
		code = process.wait()
		console("[{}] claude saiu com código {}".format(time.strftime("%H:%M:%S"), code))
	result = seen["result"]
	if result is None:
		result = {"type": "result", "subtype": "no_result", "is_error": code != 0, "exit_code": code}
	if seen["usage_limit"]:
		result["usage_limit"] = seen["usage_limit"]
	return result


# --- a decisao entre sessoes ---------------------------------------------------


def decide(before, after, state, limit, git_dirty, result, stop_requested=False, usage_limit_text="", resumable=True):
	"""(acao, motivo) depois de uma sessao: continue, resume, stop ou done. Puro.

	Card bloqueado para a fila (regra do PUG: os seguintes seriam construidos sobre uma
	base quebrada). O limite de uso vence o resto, inclusive o stop pedido: a parada vale
	para o card seguinte, que o hook recusa, nunca para o card em voo. Segue so quando a
	sessao fechou ao menos um card e o contexto chegou ao teto (ou o hook recusou um card
	por contexto) e sobram cards ready; qualquer outro sinal de que o dev precisa olhar
	faz parar.
	"""
	blocked = newly("blocked", before, after)
	if blocked:
		return "stop", "card bloqueado: {} (motivo em review.md; a árvore do card fica para o dev)".format(", ".join(blocked))
	if usage_limit_text:
		limited = model_limit(usage_limit_text)
		kind = "limite do modelo {}".format(limited) if limited else "limite de uso da conta"
		if resumable:
			follow = "o runner espera o reset e retoma"
			if stop_requested:
				follow += " só para fechar o card em voo (stop pedido: o hook recusa o seguinte)"
			return "resume", "{} ({}); {}".format(kind, usage_limit_text, follow)
		return "stop", "{} ({}) depois de {} retomadas do mesmo card".format(kind, usage_limit_text, MAX_RESUMES)
	if stop_requested:
		return "stop", "parada pedida pelo arquivo stop; a fila só volta com um run novo"
	if result.get("is_error"):
		return "stop", "a sessão terminou com erro ({})".format(result.get("subtype") or result.get("exit_code"))
	stuck = [card for card, status in after.items() if status == "in_progress" and before.get(card) == "ready"]
	if stuck:
		return "stop", "card ficou in_progress sem fechar: {}".format(", ".join(stuck))
	if git_dirty:
		return "stop", "working tree sujo depois da sessão:\n" + git_dirty
	remaining = ready_cards(after)
	if not remaining:
		return "done", "fila vazia: nenhum card ready"
	finished = newly("done", before, after)
	if not finished:
		return "stop", "a sessão não fechou card nenhum; sobram ready: " + ", ".join(remaining)
	percent = (state.get("context") or {}).get("percent")
	if state.get("reason") == "context" or (isinstance(percent, (int, float)) and percent >= limit):
		return "continue", "fechou {}; contexto em {}% (teto {:.0f}%); sobram {}".format(
			", ".join(finished), percent, limit, ", ".join(remaining))
	return "stop", "fechou {} e parou com contexto em {}% (abaixo do teto {:.0f}%) com {} ready; leia a última mensagem da sessão".format(
		", ".join(finished), percent, limit, len(remaining))


# --- main ----------------------------------------------------------------------


def parse_args(argv):
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("command", nargs="?", default="run", choices=["run", "status", "stop"])
	parser.add_argument("--limit", type=float, default=float(os.environ.get("PUG_QUEUE_CONTEXT_LIMIT") or LIMIT_DEFAULT),
	                    help="teto de contexto em porcento (padrao 40)")
	parser.add_argument("--max-sessions", type=int, default=MAX_SESSIONS_DEFAULT)
	parser.add_argument("--model", default=os.environ.get("PUG_QUEUE_MODEL") or MODEL_ACCOUNT,
	                    help="alias ou nome do modelo das sessoes (padrao: o da conta)")
	parser.add_argument("--effort", default=os.environ.get("PUG_QUEUE_EFFORT", ""),
	                    help="low|medium|high|xhigh|max das sessoes (padrao: o do settings da conta)")
	parser.add_argument("--account", default=os.environ.get("PUG_QUEUE_ACCOUNT") or ACCOUNT_INHERIT,
	                    help="inherit (padrao: o CLAUDE_CONFIG_DIR de quem lanca), diego (~/.claude) ou outro nome (~/.claude-<nome>)")
	parser.add_argument("--dry-run", action="store_true")
	parser.add_argument("--resume", nargs="?", const="", default=None, metavar="LOG",
	                    help="retoma o card in_progress de state.json (current_card) aceitando o working tree sujo; LOG e o .log da sessao morta")
	return parser.parse_args(argv)


def main(argv):
	for stream in (sys.stdout, sys.stderr):
		try:
			stream.reconfigure(encoding="utf-8", errors="replace")
		except (AttributeError, ValueError, OSError):
			pass
	args = parse_args(argv)
	if args.command == "status":
		print(json.dumps(load_state(), indent=2, ensure_ascii=False))
		print("stop: " + ("pedido em " + str(QUEUE_STOP) if QUEUE_STOP.exists() else "nao pedido"))
		return 0
	if args.command == "stop":
		QUEUE_STOP.parent.mkdir(parents=True, exist_ok=True)
		QUEUE_STOP.write_text("stop\n", encoding="utf-8")
		print("queue_runner: parada pedida ({}); o hook recusa o proximo card e o runner para depois do card em andamento".format(QUEUE_STOP))
		return 0
	if not (0 < args.limit <= 100):
		print("queue_runner: --limit precisa estar entre 1 e 100")
		return 2
	claude = find_claude()
	dirty = git_status_short()
	statuses = card_statuses()
	ready = ready_cards(statuses)
	problems = []
	if not claude:
		problems.append("binario `claude` nao encontrado no PATH")
	resume = None
	if args.resume is not None:
		state0 = load_state()
		resume_card = state0.get("current_card") or ""
		previous_log = args.resume or (state0.get("runner") or {}).get("log") or ""
		if statuses.get(resume_card) != "in_progress":
			problems.append("--resume: state.json nao registra card in_progress (current_card={!r})".format(resume_card))
		else:
			resume = resume_info([resume_card], previous_log, "")
	else:
		if dirty:
			problems.append("working tree sujo:\n" + dirty)
		if not ready:
			problems.append("nenhum card ready no indice")
	config_dir = config_dir_for(args.account)
	if config_dir and not Path(config_dir).is_dir():
		problems.append("conta desconhecida: " + config_dir)
	login = "(nao conferido)"
	if claude and not any(problem.startswith("conta") for problem in problems):
		status = auth_status(claude, config_dir)
		login = login_label(status)
		if not login_ok(status):
			problems.append("a conta esta {}: `claude auth login` nela antes de lancar".format(login))
	prompt = build_prompt(1, args.limit, ready, resume)
	if args.dry_run:
		print("claude: {}\nconta: {}\nlogin: {}\nmodelo: {}\nesforco: {}\nteto: {:.0f}%\nsessoes: ate {}\nready: {}\n".format(
			claude, account_label(config_dir), login, model_label(args.model), args.effort or "o do settings da conta",
			args.limit, args.max_sessions, ", ".join(ready) or "nenhum"))
		print(prompt)
		if problems:
			print("\npre-condicoes reprovadas:\n- " + "\n- ".join(problems))
		return 1 if problems else 0
	if problems:
		print("queue_runner: nao abriu sessao:\n- " + "\n- ".join(problems))
		return 1
	log_dir = Path(tempfile.gettempdir()) / "pug-queue" / time.strftime("%Y-%m-%d-%H%M%S")
	log_dir.mkdir(parents=True, exist_ok=True)
	env = account_env(dict(os.environ), config_dir)
	env["PUG_QUEUE_RUNNER"] = "1"
	env["PUG_QUEUE_CONTEXT_LIMIT"] = str(args.limit)
	# Em `claude -p` o harness mata as tarefas de fundo (o Workflow do pipeline) 10 min depois de o
	# turno terminar; 0 espera o quanto for preciso (licao do 3d World, 2026-10-27).
	env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "0"
	print("conta: {} ({})".format(account_label(config_dir), login))
	print("modelo: {}".format(model_label(args.model)))
	print("esforco: {}".format(args.effort or "o do settings da conta"))
	print("logs em {}".format(log_dir), flush=True)
	if QUEUE_STOP.exists():
		QUEUE_STOP.unlink()
		print("arquivo stop anterior removido: {}".format(QUEUE_STOP))
	action, reason = "stop", "teto de sessoes ({}) atingido".format(args.max_sessions)
	resumes = {}
	dirty_note = ""
	for session in range(1, args.max_sessions + 1):
		before = card_statuses()
		ready = ready_cards(before)
		if not ready and not resume:
			action, reason = "done", "fila vazia: nenhum card ready"
			break
		env["PUG_QUEUE_SESSION"] = str(session)
		text_log = log_dir / "session-{}.log".format(session)
		reset_state(session, args.limit, ready, str(text_log), resume["card"] if resume else "")
		prompt = build_prompt(session, args.limit, ready, resume, dirty_note)
		result = run_session(claude, prompt, env, log_dir, session, args.model, args.effort)
		state = load_state()
		after = card_statuses()
		stop_requested = QUEUE_STOP.exists() or state.get("reason") == "stop"
		limit_text = result.get("usage_limit", "")
		# o card que esta sessao abriu, ou o que ela devia retomar e nao fechou
		open_cards = [card for card, status in after.items() if status == "in_progress" and (
			before.get(card) != "in_progress" or (resume and card == resume["card"]))]
		resumable = all(resumes.get(card, 0) < MAX_RESUMES for card in open_cards)
		dirty = git_status_short()
		action, reason = decide(before, after, state, args.limit, dirty, result, stop_requested, limit_text, resumable)
		print("\n=== sessão {}: {} — {}\n".format(session, action, reason), flush=True)
		if action != "resume":
			if action != "continue":
				break
			resume, dirty_note = None, ""
			continue
		resume = resume_info(open_cards, text_log, limit_text)
		dirty_note = dirty if not open_cards else ""
		if (result.get("num_turns") or 0) > DEAD_START_TURNS:  # morrer no primeiro turno nao gasta retomada
			for card in open_cards:
				resumes[card] = resumes.get(card, 0) + 1
		target = reset_target(limit_text, datetime.datetime.now())
		if target is None:
			action, reason = "stop", "nao sei quando o limite volta: {}".format(limit_text)
			break
		sleep_until(target, "limite de uso ({})".format(limit_text))
		if QUEUE_STOP.exists() and not resume:
			action, reason = "stop", "parada pedida durante a espera do reset, sem card em voo"
			break
	print("queue_runner: {} — {}\nlogs em {}".format(action, reason, log_dir))
	return 0 if action == "done" else 1


if __name__ == "__main__":
	try:
		sys.exit(main(sys.argv[1:]))
	except KeyboardInterrupt:
		sys.exit(130)
