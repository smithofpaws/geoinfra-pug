#!/usr/bin/env python3
"""Teto de tamanho dos markdowns que entram em toda sessao do Claude Code no PUG.

    python .tools/teto_markdown.py              # mede cada arquivo contra o teto; sai 0
    python .tools/teto_markdown.py --json       # o mesmo em JSON (o que a fase Gate do pipeline le)
    python .tools/teto_markdown.py --conferir   # depois de compactar; sai 1 nomeando o que falhou

O CLAUDE.md importa o AGENTS.md, que importa o FORMATACAO.md: os dois entram no
contexto de toda sessao e de todo agente do pipeline, entao cada linha custa em todo
card. Este arquivo e a fonte unica do teto de cada um (ARQUIVOS). Acima do teto, a
fase Compact de .claude/workflows/godot-feature-pipeline.js reduz o arquivo ate o
alvo depois de um card aprovado, sem o dev pedir, e confere com --conferir; vermelho,
o arquivo volta ao que era e o card segue. Ideia trazida do 3d World (2026-11-29).

--conferir exige, para cada arquivo da tabela:
- tamanho ate o teto;
- todo titulo (#, ##, ###...) da versao de --base (padrao HEAD) ainda presente no
  proprio arquivo ou num .md de .claude/rules/: o detalhe que sai vai para la, nunca some;
- os pinos da tabela, literais, no proprio arquivo: regra que precisa estar em toda sessao;
e, para todo .claude/rules/*.md, o frontmatter com `paths:` nao vazio. Sem ele a regra
carrega em toda sessao, e a compactacao nao economiza nada.

Titulos dentro de bloco de codigo cercado (```) nao contam: o FORMATACAO.md tem
comentarios `##` de GDScript nos exemplos.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = REPO_ROOT / ".claude" / "rules"

# teto: acima dele a fase Compact roda; alvo: ate onde ela reduz.
# pinos: literais que ficam no proprio arquivo (nunca vao para .claude/rules/).
ARQUIVOS = {
	"AGENTS.md": {
		"teto": 40000,
		"alvo": 32000,
		"pinos": [
			"@FORMATACAO.md",  # o import: sem ele o FORMATACAO.md deixa de carregar
			"base_config.json",
			"snake_case",
			"<cod_curso>_<versao>",
			"DicaFlutuante",
			"Dialogos.limitar_a_tela",
			"survey_tokens.lst",
			"config_usuario.json",
			"exclude_filter",
			"Cards/README.md",
			"godot-session-setup",
			"Sempre atualize o manual",
		],
	},
	"FORMATACAO.md": {
		"teto": 20000,
		"alvo": 16000,
		"pinos": [
			# o guardrails.py cita estas secoes pelo numero nas mensagens de erro
			"## 2. Ordem das Seções",
			"## 8. Tipagem Estática",
		],
	},
}

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
FRONT_PATHS = re.compile(r"^paths:\s*(.*)$", re.M)
FRONT_ITEM = re.compile(r"^\s+-\s+\S", re.M)


def read_text(path):
	return path.read_text(encoding="utf-8")


def measure():
	"""[{arquivo, caracteres, teto, alvo, acima}] de cada arquivo da tabela; caracteres -1 se ausente."""
	rows = []
	for name, limits in ARQUIVOS.items():
		path = REPO_ROOT / name
		try:
			size = len(read_text(path))
		except OSError:
			size = -1
		rows.append({
			"arquivo": name,
			"caracteres": size,
			"teto": limits["teto"],
			"alvo": limits["alvo"],
			"acima": size > limits["teto"],
		})
	return rows


def headings(text):
	"""Os titulos markdown do texto, fora de bloco de codigo cercado e do frontmatter."""
	found = []
	fenced = False
	lines = text.splitlines()
	start = 0
	if lines and lines[0].strip() == "---":
		for index in range(1, len(lines)):
			if lines[index].strip() == "---":
				start = index + 1
				break
	for line in lines[start:]:
		if FENCE.match(line):
			fenced = not fenced
			continue
		if fenced:
			continue
		match = HEADING.match(line)
		if match:
			found.append(match.group(2).strip())
	return found


def git_show(base, name):
	"""O texto de `name` na revisao `base`; None quando o arquivo nao existe la ou o git falha."""
	try:
		result = subprocess.run(
			["git", "show", "{}:{}".format(base, name)], cwd=str(REPO_ROOT),
			capture_output=True, timeout=60)
	except (OSError, subprocess.SubprocessError):
		return None
	if result.returncode != 0:
		return None
	return result.stdout.decode("utf-8", "replace")


def rule_files():
	if not RULES_DIR.is_dir():
		return []
	return sorted(RULES_DIR.glob("*.md"))


def rule_problems(path):
	"""Os defeitos do frontmatter de uma regra: precisa existir e ter `paths:` nao vazio."""
	text = read_text(path)
	name = path.relative_to(REPO_ROOT).as_posix()
	if not text.startswith("---"):
		return ["{}: sem frontmatter com `paths:` (carregaria em toda sessao)".format(name)]
	end = text.find("\n---", 3)
	head = text[:end] if end > 0 else text
	match = FRONT_PATHS.search(head)
	if not match:
		return ["{}: frontmatter sem `paths:` (carregaria em toda sessao)".format(name)]
	inline = match.group(1).strip()
	if inline and inline not in ("[]", ""):
		return []
	if FRONT_ITEM.search(head[match.end():]):
		return []
	return ["{}: `paths:` vazio (carregaria em toda sessao)".format(name)]


def check(base):
	"""Os problemas que --conferir acusa; lista vazia e verde."""
	problems = []
	rules = rule_files()
	rule_headings = set()
	for path in rules:
		problems.extend(rule_problems(path))
		rule_headings.update(headings(read_text(path)))
	for row in measure():
		name = row["arquivo"]
		if row["caracteres"] < 0:
			problems.append("{}: arquivo ausente".format(name))
			continue
		if row["acima"]:
			problems.append("{}: {} caracteres, acima do teto de {}".format(name, row["caracteres"], row["teto"]))
		text = read_text(REPO_ROOT / name)
		for pin in ARQUIVOS[name]["pinos"]:
			if pin not in text:
				problems.append("{}: perdeu o pino {!r}, que precisa ficar no proprio arquivo".format(name, pin))
		old = git_show(base, name)
		if old is None:
			continue
		present = set(headings(text)) | rule_headings
		for title in headings(old):
			if title not in present:
				problems.append("{}: o titulo {!r} de {} sumiu (nem no arquivo nem em .claude/rules/)".format(
					name, title, base))
	return problems


def parse_args(argv):
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--json", action="store_true", help="a medida em JSON")
	parser.add_argument("--conferir", action="store_true", help="confere teto, titulos, pinos e o paths: das regras")
	parser.add_argument("--base", default="HEAD", help="revisao de onde vem os titulos exigidos (padrao HEAD)")
	return parser.parse_args(argv)


def main(argv):
	for stream in (sys.stdout, sys.stderr):
		try:
			stream.reconfigure(encoding="utf-8", errors="replace")
		except (AttributeError, ValueError, OSError):
			pass
	args = parse_args(argv)
	rows = measure()
	if args.conferir:
		problems = check(args.base)
		for row in rows:
			print("teto_markdown: {} {} de {} (alvo {})".format(
				row["arquivo"], row["caracteres"], row["teto"], row["alvo"]))
		if problems:
			print("teto_markdown: reprovado:\n- " + "\n- ".join(problems))
			return 1
		print("teto_markdown: ok")
		return 0
	if args.json:
		print(json.dumps({"arquivos": rows, "acima": [row["arquivo"] for row in rows if row["acima"]]},
		                 ensure_ascii=False))
		return 0
	for row in rows:
		state = "ACIMA DO TETO" if row["acima"] else "ok"
		print("teto_markdown: {} {} de {} (alvo {}): {}".format(
			row["arquivo"], row["caracteres"], row["teto"], row["alvo"], state))
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
