#!/usr/bin/env python3
"""Handlers dos hooks do Claude Code para o PUG.

Um script so, despachado pelo primeiro argumento, em vez de comandos inline no
settings.json: assim da para testar cada hook piping um JSON de exemplo, e a
logica fica sob o mesmo lint do resto do projeto.

    echo '{"tool_input":{"file_path":"dados/hist.csv"}}' \
        | python .tools/claude_hooks.py pre-tool-use

Contrato: le o JSON do evento no stdin e escreve um JSON de resposta no stdout.
Sempre sai com 0 — bloqueio se comunica pelo corpo da resposta, nao pelo exit
code, e um hook que estoura nao pode travar a sessao.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARDRAILS = REPO_ROOT / ".tools" / "guardrails.py"
CARDS_INDEX = REPO_ROOT / "Cards" / "README.md"
SETUP_SKILL = ".claude/skills/godot-session-setup/SKILL.md"
# Linha do indice do PUG: | 0010 | [Titulo](0010-slug/card.md) | in_progress | origem |
INDEX_ROW = re.compile(r"^\|\s*(\d{4})\s*\|.*\|\s*`?([a-z_]+)`?\s*\|[^|]*\|\s*$")
OPEN_STATUSES = ("ready", "in_progress")

# Caminhos que nenhum agente deve escrever direto.
PROTECTED = [
	(re.compile(r"(^|/)dados/", re.I),
	 "dados/ contem dados pessoais importados pelo usuario (hist.csv, email.csv...). "
	 "Nao sao codigo, nao sao editaveis pelo assistente e NUNCA entram no git (LGPD). "
	 "Fixtures ficticias de teste moram em test/fixtures/."),
	(re.compile(r"(^|/)arquivos/oferta/", re.I),
	 "arquivos/oferta/ contem dados nominais de docentes e vem inteira do repositorio "
	 "privado do curso via ferramentas/sincronizar_dados_curso.ps1. Edicao local e "
	 "sobrescrita na proxima sincronizacao — edite no repositorio canonico."),
	(re.compile(r"(^|/)arquivos/limesurvey/survey_tokens\.lst$", re.I),
	 "survey_tokens.lst contem tokens vinculados a alunos. Gerado, gitignorado, "
	 "intocavel."),
	(re.compile(r"(^|/)exportacoes/", re.I),
	 "exportacoes/ e saida gerada pelo programa, regeneravel. Nao editar a mao."),
	(re.compile(r"(^|/)\.godot/", re.I),
	 ".godot/ e cache do editor, regenerado a cada import."),
	(re.compile(r"(^|/)\.claude/worktrees/", re.I),
	 ".claude/worktrees/ sao checkouts paralelos de agentes, nao o codigo do "
	 "projeto. Edite o arquivo correspondente na raiz do repo."),
	(re.compile(r"(^|/)addons/gut/", re.I),
	 "addons/gut/ e dependencia de terceiros (GUT). Mudanca local sumiria "
	 "no proximo update; escreva o teste em test/ em vez disso."),
]

# A pasta .claude/ e "caminho protegido" para o Claude Code: a escrita ali vai ao
# classificador ou vira pergunta ao dev. Na sessao da fila (`claude -p`, sem ninguem
# para responder) isso negaria o handoff e a fase Compact. O hook aprova so as duas
# pastas que a fila escreve; skills, workflows e os settings seguem guardados, para
# o agente nunca alargar o proprio acesso.
CLAUDE_ROUTINE = re.compile(r"^\.claude/(handoff|rules)/.+")
CLAUDE_ROUTINE_REASON = (
	".claude/handoff/ e .claude/rules/ sao escrita rotineira da fila (handoff e fase "
	"Compact); o resto de .claude/ segue guardado.")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# Fila automatica: teto de contexto da sessao (ideia do 3d World, 2026-10-27). Cada
# card deixa na sessao o resultado do pipeline, o fecho e o commit; compactar no meio
# de um fecho perde trabalho, recomecar com handoff nao. Os hooks nao recebem o uso
# de contexto (so o statusLine recebe), mas recebem o transcript_path: a medida e a
# do `context_window.used_percentage` do statusLine, tokens de entrada da ultima
# chamada a API (input + cache_creation + cache_read). Acima do teto o PreToolUse de
# `Workflow` recusa iniciar OUTRO card; retomar o mesmo segue liberado. Quem reabre
# a sessao e .tools/queue_runner.py, que le QUEUE_STATE (gitignored) entre sessoes.
# QUEUE_STOP (`queue_runner.py stop`) pede parada: o proximo card e recusado.
QUEUE_DIR = REPO_ROOT / ".claude" / "queue"
QUEUE_STATE = Path(os.environ.get("PUG_QUEUE_STATE") or (QUEUE_DIR / "state.json"))
QUEUE_STOP = Path(os.environ.get("PUG_QUEUE_STOP") or (QUEUE_DIR / "stop"))
CONTEXT_LIMIT_DEFAULT = 40
CONTEXT_LIMIT_ENV = "PUG_QUEUE_CONTEXT_LIMIT"
CONTEXT_WINDOW_ENV = "PUG_QUEUE_CONTEXT_WINDOW"
# Janela por modelo (o 3d World mediu por `claude -p --output-format json`,
# modelUsage.<modelo>.contextWindow). Fora da tabela vale 200k: errar para baixo
# fecha a sessao cedo demais, errar para cima nunca a fecha.
CONTEXT_WINDOWS = {
	"claude-fable-5-2": 1_000_000,
	"claude-fable-5-1": 1_000_000,
	"claude-opus-5-5": 1_000_000,
	"claude-opus-5": 1_000_000,
	"claude-sonnet-5-5": 1_000_000,
	"claude-haiku-5-5": 1_000_000,
}
CONTEXT_WINDOW_UNKNOWN = 200_000
TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
WORKFLOW_TOOL = "Workflow"
# Decisao do dev de 2026-12-05 (como no 3d World desde 2026-11-29): o pipeline dos
# cards so roda nas sessoes que o runner abre (ele poe PUG_QUEUE_RUNNER=1 em cada
# uma). A sessao interativa so lanca e acompanha o runner. Pela mesma razao, so a
# sessao do runner grava a medida de contexto que o runner le.
RUNNER_ENV = "PUG_QUEUE_RUNNER"
PIPELINE_NAME = "godot-feature-pipeline"


def read_event():
	try:
		return json.loads(sys.stdin.read() or "{}")
	except (ValueError, OSError):
		return {}


def emit(payload):
	sys.stdout.write(json.dumps(payload))
	sys.stdout.flush()


def event_file_path(event):
	tool_input = event.get("tool_input") or {}
	response = event.get("tool_response") or {}
	return tool_input.get("file_path") or response.get("filePath") or ""


def normalize(path):
	return str(path).replace("\\", "/")


def run_guardrails(paths):
	"""Retorna (ok, saida) do guardrails para os caminhos dados."""
	if not paths:
		return True, ""
	command = [sys.executable, str(GUARDRAILS)] + [str(p) for p in paths]
	try:
		result = subprocess.run(
			command, cwd=str(REPO_ROOT), capture_output=True, text=True,
			encoding="utf-8", errors="replace", timeout=120)
	except (OSError, subprocess.SubprocessError):
		return True, ""  # ferramenta indisponivel nao pode travar a edicao
	return result.returncode == 0, (result.stdout or "") + (result.stderr or "")


def changed_gd_files():
	try:
		result = subprocess.run(
			["git", "diff", "--name-only", "HEAD"], cwd=str(REPO_ROOT),
			capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
	except (OSError, subprocess.SubprocessError):
		return []
	names = [n.strip() for n in (result.stdout or "").splitlines() if n.strip().endswith(".gd")]
	return [n for n in names if (REPO_ROOT / n).exists()]


def relative_to_repo(path):
	"""Caminho relativo a REPO_ROOT quando esta dentro dela; senao, inalterado.

	As regras de PROTECTED sao escritas em caminho de projeto. Quando a sessao
	roda dentro de uma worktree, REPO_ROOT e a propria worktree e todo caminho
	absoluto carrega o prefixo .claude/worktrees/<nome>/ — o que faria a regra
	de worktree barrar o proprio trabalho da sessao. Relativizando antes, a
	regra volta a significar: nao mexa na worktree ALHEIA.
	"""
	if not path:
		return path
	try:
		return normalize(Path(path).resolve().relative_to(REPO_ROOT))
	except (ValueError, OSError):
		return path


def claude_routine_write(path):
	"""Verdadeiro para um caminho em .claude/handoff/ ou .claude/rules/ deste repo.

	`path` ja vem relativo a REPO_ROOT (relative_to_repo): um caminho de fora do
	repo continua absoluto e nunca casa, entao a aprovacao nunca vale para a pasta
	de configuracao da conta.
	"""
	return bool(path) and bool(CLAUDE_ROUTINE.match(path))


def deny(event_name, reason):
	return emit({
		"hookSpecificOutput": {
			"hookEventName": event_name,
			"permissionDecision": "deny",
			"permissionDecisionReason": reason,
		}
	})


# --- fila automatica: medida de contexto e estado -----------------------------


def context_limit():
	"""Teto em porcento: PUG_QUEUE_CONTEXT_LIMIT, senao 40. Valor invalido e 40."""
	try:
		value = float(os.environ.get(CONTEXT_LIMIT_ENV, ""))
	except ValueError:
		return CONTEXT_LIMIT_DEFAULT
	if value <= 0 or value > 100:
		return CONTEXT_LIMIT_DEFAULT
	return value


def context_window_for(model):
	"""Janela em tokens: PUG_QUEUE_CONTEXT_WINDOW, senao a tabela, senao 200k.

	O nome pode vir com sufixo (`claude-opus-5-5[1m]`, data): vale o prefixo da tabela.
	"""
	raw = os.environ.get(CONTEXT_WINDOW_ENV, "")
	if raw.isdigit() and int(raw) > 0:
		return int(raw)
	name = str(model or "")
	if name in CONTEXT_WINDOWS:
		return CONTEXT_WINDOWS[name]
	for known in sorted(CONTEXT_WINDOWS, key=len, reverse=True):
		if name.startswith(known):
			return CONTEXT_WINDOWS[known]
	return CONTEXT_WINDOW_UNKNOWN


def usage_tokens(usage):
	"""input + cache_creation + cache_read, a formula do used_percentage do statusLine."""
	total = 0
	for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
		value = usage.get(key)
		if isinstance(value, (int, float)):
			total += int(value)
	return total


def last_assistant_usage(lines):
	"""Da ultima linha para a primeira: (model, usage) da ultima mensagem da sessao principal."""
	for raw in reversed(lines):
		raw = raw.strip()
		if not raw or b'"assistant"' not in raw:
			continue
		try:
			record = json.loads(raw.decode("utf-8", errors="replace"))
		except ValueError:
			continue
		if record.get("type") != "assistant" or record.get("isSidechain"):
			continue
		message = record.get("message") or {}
		usage = message.get("usage") if isinstance(message, dict) else None
		if isinstance(usage, dict) and usage_tokens(usage) > 0:
			return message.get("model") or "", usage
	return "", None


def transcript_lines(path):
	"""Linhas do fim do transcript (TRANSCRIPT_TAIL_BYTES), inteiro se o fim nao basta."""
	size = path.stat().st_size
	with path.open("rb") as handle:
		if size > TRANSCRIPT_TAIL_BYTES:
			handle.seek(size - TRANSCRIPT_TAIL_BYTES)
			tail = handle.read().split(b"\n")[1:]
			if last_assistant_usage(tail)[1] is not None:
				return tail
			handle.seek(0)
		return handle.read().split(b"\n")


def context_usage(transcript_path):
	"""Contexto da sessao principal, como o statusLine o mede; None sem medida.

	Devolve {"tokens", "window", "percent", "model", "transcript"}; None se o
	transcript nao existe ou ainda nao tem resposta.
	"""
	if not transcript_path:
		return None
	path = Path(str(transcript_path))
	try:
		if not path.is_file():
			return None
		model, usage = last_assistant_usage(transcript_lines(path))
	except (OSError, ValueError):
		return None
	if usage is None:
		return None
	tokens = usage_tokens(usage)
	window = context_window_for(model)
	return {
		"tokens": tokens,
		"window": window,
		"percent": round(100.0 * tokens / window, 1),
		"model": model,
		"transcript": normalize(path),
	}


def load_queue_state():
	try:
		return json.loads(QUEUE_STATE.read_text(encoding="utf-8")) or {}
	except (OSError, ValueError):
		return {}


def save_queue_state(**fields):
	"""Funde `fields` no estado gravado; falha de disco nunca derruba o hook."""
	state = load_queue_state()
	state.update(fields)
	state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
	try:
		QUEUE_STATE.parent.mkdir(parents=True, exist_ok=True)
		QUEUE_STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
	except OSError:
		pass
	return state


def workflow_card_id(tool_input):
	"""O cardId de uma chamada ao Workflow: args objeto, string JSON ou o id cru."""
	args = (tool_input or {}).get("args")
	if isinstance(args, str):
		try:
			parsed = json.loads(args)
		except ValueError:
			return args.strip()
		args = parsed if isinstance(parsed, dict) else {"cardId": args}
	if isinstance(args, dict):
		return str(args.get("cardId") or "").strip()
	return ""


def is_runner_session():
	"""Verdadeiro numa sessao aberta pelo runner da fila (PUG_QUEUE_RUNNER=1)."""
	return os.environ.get(RUNNER_ENV) == "1"


def is_pipeline_launch(tool_input):
	"""Se a chamada ao Workflow dispara o pipeline dos cards: pelo nome salvo, pelo caminho,
	pelo texto do script ou por um cardId de card (NNNN-slug) nos args."""
	tool_input = tool_input or {}
	for key in ("name", "scriptPath", "script"):
		value = tool_input.get(key)
		if isinstance(value, str) and PIPELINE_NAME in value:
			return True
	return re.match(r"^\d{4}-", workflow_card_id(tool_input)) is not None


def interactive_refusal():
	return (
		"Pipeline recusado: o godot-feature-pipeline so roda nas sessoes que o runner da fila abre "
		"(PUG_QUEUE_RUNNER=1), nunca numa sessao interativa (decisao do dev de 2026-12-05). Para rodar "
		"a fila: confira que nenhum runner esta vivo e lance `.tools\\run_queue.bat` como tarefa de "
		"fundo (run_in_background); no Linux, o comando da skill. Para retomar um card in_progress de "
		"um run morto, acrescente `--resume`. Detalhe na skill godot-session-setup, secao Modo fila."
	)


def context_refusal(percent, limit, card, current):
	resume = " Retomar o card em andamento ({}) continua liberado.".format(current) if current else ""
	return (
		"Fila: contexto desta sessao em {:.0f}% (teto {:g}%). Nao inicie outro card aqui. Termine o "
		"que estiver aberto, grave .claude/handoff/latest.md com o proximo card ({}) no 'Proximo passo "
		"concreto', commite e encerre o turno sem perguntar nada; .tools/queue_runner.py abre uma "
		"sessao nova e segue a fila.{}"
	).format(percent, limit, card or "o primeiro ready", resume)


def stop_refusal(card, current):
	resume = " Retomar o card em andamento ({}) continua liberado.".format(current) if current else ""
	return (
		"Fila: parada pedida pelo dev (arquivo {}). Nao inicie outro card aqui. Termine o que estiver "
		"aberto, grave .claude/handoff/latest.md com o proximo card ({}) no 'Proximo passo concreto', "
		"commite e encerre o turno sem perguntar nada; a fila so volta com um run novo de "
		".tools/queue_runner.py.{}"
	).format(normalize(QUEUE_STOP), card or "o primeiro ready", resume)


def handle_workflow_launch(event):
	"""Recusa o pipeline fora do runner, com parada pedida ou acima do teto (outro card);
	registra o card em andamento."""
	tool_input = event.get("tool_input")
	if not is_pipeline_launch(tool_input):
		return emit({})
	if not is_runner_session():
		return deny("PreToolUse", interactive_refusal())
	limit = context_limit()
	usage = context_usage(event.get("transcript_path"))
	card = workflow_card_id(tool_input)
	current = str(load_queue_state().get("current_card") or "")
	percent = usage["percent"] if usage else None
	over = percent is not None and percent >= limit
	stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
	if QUEUE_STOP.exists() and card != current:
		save_queue_state(context=usage, context_limit=limit, reason="stop", refused_card=card, refused_at=stamp)
		return deny("PreToolUse", stop_refusal(card, current))
	if over and card != current:
		save_queue_state(context=usage, context_limit=limit, reason="context", refused_card=card, refused_at=stamp)
		return deny("PreToolUse", context_refusal(percent, limit, card, current))
	save_queue_state(context=usage, context_limit=limit, current_card=card or current, launched_at=stamp)
	if over:
		return emit({
			"systemMessage": "Fila: contexto em {:.0f}% (teto {:g}%); retomada do card {} liberada, "
			                 "nenhum outro card nesta sessao.".format(percent, limit, card),
		})
	emit({})


def handle_pre_tool_use(event):
	if event.get("tool_name") == WORKFLOW_TOOL and not event.get("agent_id"):
		return handle_workflow_launch(event)
	path = relative_to_repo(normalize(event_file_path(event)))
	if not path:
		return emit({})
	for pattern, reason in PROTECTED:
		if pattern.search(path):
			return deny("PreToolUse", reason)
	if event.get("tool_name") in WRITE_TOOLS and claude_routine_write(path):
		return emit({
			"hookSpecificOutput": {
				"hookEventName": "PreToolUse",
				"permissionDecision": "allow",
				"permissionDecisionReason": CLAUDE_ROUTINE_REASON,
			}
		})
	emit({})


def handle_permission_request(event):
	"""Responde a pergunta de permissao de uma escrita em .claude/handoff/ ou .claude/rules/.

	Roda so quando o Claude Code ja decidiu perguntar, e tambem nas sessoes que nao
	conseguem perguntar (a da fila, subagentes em segundo plano), onde sem decisao a
	chamada e negada. As regras deny do settings continuam valendo por cima.
	"""
	if event.get("tool_name") not in WRITE_TOOLS:
		return emit({})
	tool_input = event.get("tool_input") or {}
	raw = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
	path = relative_to_repo(normalize(raw))
	if not path or any(pattern.search(path) for pattern, _ in PROTECTED):
		return emit({})
	if not claude_routine_write(path):
		return emit({})
	emit({
		"hookSpecificOutput": {
			"hookEventName": "PermissionRequest",
			"decision": {"behavior": "allow"},
		}
	})


def handle_post_tool_use(event):
	path = normalize(event_file_path(event))
	if not path.endswith(".gd"):
		return emit({})
	target = Path(path)
	if not target.is_absolute():
		target = REPO_ROOT / target
	if not target.exists():
		return emit({})
	ok, output = run_guardrails([target])
	if ok:
		return emit({"suppressOutput": True})
	emit({
		"decision": "block",
		"reason": (
			"guardrails do projeto reprovaram esta edicao. Corrija antes de seguir; "
			"as regras vem de FORMATACAO.md e AGENTS.md:\n\n" + output.strip()),
	})


def open_index_row(row):
	"""Verdadeiro para a linha de um card ready ou in_progress no indice (nao a legenda de status)."""
	match = INDEX_ROW.match(row)
	return bool(match) and match.group(2) in OPEN_STATUSES


def markdown_over_ceiling():
	"""Os markdowns acima do teto de .tools/teto_markdown.py; vazio se a medida falha."""
	try:
		sys.path.insert(0, str(REPO_ROOT / ".tools"))
		import teto_markdown  # noqa: E402  (so definicoes; o main dele roda sob __main__)
		return ["{} ({} de {})".format(row["arquivo"], row["caracteres"], row["teto"])
		        for row in teto_markdown.measure() if row["acima"]]
	except Exception:  # a medida nunca derruba o inicio da sessao
		return []


def handle_session_start(_event):
	lines = [
		"Projeto PUG (Godot 4.7). O trabalho e organizado por cards.",
		"Para descrever uma feature nova ou retomar um card, leia " + SETUP_SKILL + ".",
		"Portoes: `python .tools/guardrails.py` (lint + regras do projeto), "
		"`python .tools/run_tests.py` (suite GUT headless) e o parser do Godot.",
	]
	if CARDS_INDEX.exists():
		try:
			index = CARDS_INDEX.read_text(encoding="utf-8")
		except OSError:
			index = ""
		open_rows = [row.strip() for row in index.splitlines() if open_index_row(row.strip())]
		if open_rows:
			lines.append("")
			lines.append("Cards abertos:")
			lines.extend(open_rows[:15])
	over = markdown_over_ceiling()
	if over:
		lines.append("")
		lines.append(
			"Acima do teto (python .tools/teto_markdown.py): " + ", ".join(over) + ". A fase Compact "
			"do pipeline os reduz depois do proximo card aprovado; nao os faca crescer mais.")
	emit({
		"hookSpecificOutput": {
			"hookEventName": "SessionStart",
			"additionalContext": "\n".join(lines),
		}
	})


def handle_subagent_stop(_event):
	"""Avisa, nunca bloqueia.

	Bloquear aqui quebraria o agente de Gate do pipeline, cujo trabalho e
	justamente terminar com a arvore reprovada e reportar guardrails_clean=false —
	e esse relatorio e o sinal que faz o laco do workflow parar. O bloqueio real
	ja acontece no PostToolUse, no instante da edicao, e no pre-commit.
	"""
	files = changed_gd_files()
	if not files:
		return emit({"suppressOutput": True})
	ok, output = run_guardrails(files)
	if ok:
		return emit({"suppressOutput": True})
	first = (output.strip().splitlines() or [""])[0]
	emit({
		"systemMessage": "Subagente terminou com violacao de guardrail em .gd alterado: "
		                 + first,
		"suppressOutput": True,
	})


def handle_stop(event):
	"""Lembrete barato de rodar a suite e, na sessao do runner, a medida de contexto.

	Nao re-roda o guardrails: o PostToolUse ja garantiu que cada .gd editado passou
	no momento da edicao. A medida vai para QUEUE_STATE so na sessao do runner: a de
	uma sessao interativa por cima faria o runner decidir pela sessao errada.
	"""
	messages = []
	files = changed_gd_files()
	if files:
		messages.append(
			"{} arquivo(s) .gd modificado(s). Rode `python .tools/run_tests.py` "
			"antes de commitar — o pre-commit vai exigir.".format(len(files)))
	usage = context_usage(event.get("transcript_path")) if is_runner_session() else None
	if usage:
		limit = context_limit()
		save_queue_state(
			context=usage, context_limit=limit, session_id=event.get("session_id") or "",
			stopped_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
		if usage["percent"] >= limit:
			messages.append(
				"Fila: contexto em {:.0f}% (teto {:g}%). Nenhum outro card nesta sessao; "
				"handoff commitado e turno encerrado deixam o runner reabrir.".format(usage["percent"], limit))
	if not messages:
		return emit({"suppressOutput": True})
	emit({"systemMessage": " ".join(messages), "suppressOutput": True})


def handle_context(event):
	"""Uso de contexto de um transcript, para diagnostico.

	    echo '{"transcript_path": "<jsonl>"}' | python .tools/claude_hooks.py context

	Sem transcript_path no evento usa o do ultimo estado gravado.
	"""
	transcript = event.get("transcript_path") or (load_queue_state().get("context") or {}).get("transcript")
	emit({"usage": context_usage(transcript), "limit": context_limit(), "state": normalize(QUEUE_STATE)})


HANDLERS = {
	"pre-tool-use": handle_pre_tool_use,
	"permission-request": handle_permission_request,
	"post-tool-use": handle_post_tool_use,
	"session-start": handle_session_start,
	"subagent-stop": handle_subagent_stop,
	"stop": handle_stop,
	"context": handle_context,
}


def main(argv):
	if not argv or argv[0] not in HANDLERS:
		sys.stderr.write("uso: claude_hooks.py {}\n".format("|".join(sorted(HANDLERS))))
		return 0
	event = read_event()
	try:
		HANDLERS[argv[0]](event)
	except Exception as error:  # um hook quebrado nao pode derrubar a sessao
		sys.stderr.write("claude_hooks: {}: {}\n".format(type(error).__name__, error))
		emit({})
	return 0


if __name__ == "__main__":
	os.chdir(str(REPO_ROOT))
	sys.exit(main(sys.argv[1:]))
