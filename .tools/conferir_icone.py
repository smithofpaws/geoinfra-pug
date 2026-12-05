#!/usr/bin/env python3
"""Confere se o icone do PUG esta na versao mais atual da iconografia do GeoInfra.

A fonte do icone e a pasta pug/ do repositorio de iconografia do grupo
(https://github.com/smithofpaws/geoinfra-iconografia, privado). Aqui so existem
copias, em icone/. Nunca edite, redesenhe ou regere o icone neste repositorio:
mudanca de icone se faz la e depois se copia com este script.

    python .tools/conferir_icone.py              so confere; sai com 1 se algo diferir
    python .tools/conferir_icone.py --atualizar  copia de novo os arquivos da iconografia
    python .tools/conferir_icone.py --hook       modo do hook SessionStart (.claude/settings.json)
    python .tools/conferir_icone.py [--atualizar] <pasta>
                                                 usa um clone da iconografia que ja exista
                                                 (atualize-o com `git pull` antes)

Clona o main atual (raso, sem blobs, so os arquivos usados) numa pasta temporaria,
apagada no fim. Precisa do git no PATH e de acesso ao repositorio, que e privado.
Saida: 0 igual (ou atualizado), 1 diferente, 2 erro. O modo --hook sempre sai com 0.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = "https://github.com/smithofpaws/geoinfra-iconografia.git"
NOME = "pug"  # pasta na iconografia e nome do icone
RAIZ = Path(__file__).resolve().parent.parent

# Destino neste repositorio -> origem na pasta pug/ da iconografia.
# O project.godot aponta config/icon para o SVG (janela fora do Windows, editor) e
# config/windows_native_icon para o ICO (barra de tarefas e titulo no Windows). Os
# presets Windows deixam application/icon vazio: o Godot cai no windows_native_icon
# para o icone do .exe, entao o caminho do ICO mora so no project.godot.
ARQUIVOS = {
	"icone/" + NOME + ".svg": NOME + ".svg",
	"icone/" + NOME + ".ico": "windows/" + NOME + ".ico",
}

AMBIENTE_GIT = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")


class Falha(Exception):
	pass


def git(*args, cwd=None, timeout=25):
	"""Cada chamada tem teto proprio: o hook do SessionStart tem 60 s no total."""
	return subprocess.run(
		["git", *args], cwd=cwd, env=AMBIENTE_GIT, stdin=subprocess.DEVNULL,
		capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def apagar(pasta):
	# No Windows os objetos do .git sao somente leitura e o rmtree falha neles.
	def tornar_gravavel(funcao, caminho, _erro):
		os.chmod(caminho, stat.S_IWRITE)
		funcao(caminho)
	if not Path(pasta).exists():
		return
	if sys.version_info >= (3, 12):
		shutil.rmtree(pasta, onexc=tornar_gravavel)
	else:
		shutil.rmtree(pasta, onerror=tornar_gravavel)


def clonar(destino):
	"""Clone raso do main atual, baixando so os blobs dos arquivos de ARQUIVOS."""
	padroes = ["/" + NOME + "/" + origem for origem in ARQUIVOS.values()]
	try:
		r = git("clone", "--depth", "1", "--quiet", "--filter=blob:none", "--sparse", REPO, str(destino))
		if r.returncode == 0:
			r = git("sparse-checkout", "set", "--no-cone", *padroes, cwd=destino)
			if r.returncode == 0:
				return
		# So tenta o clone raso inteiro se o git for antigo e nao conhecer as opcoes;
		# erro de rede ou de login se repetiria e so gastaria tempo.
		if "unknown option" in r.stderr or "usage:" in r.stderr:
			apagar(destino)
			r = git("clone", "--depth", "1", "--quiet", REPO, str(destino))
			if r.returncode == 0:
				return
		motivo = (r.stderr or "").strip().splitlines()
	except subprocess.TimeoutExpired:
		motivo = ["tempo esgotado"]
	except OSError as erro:
		motivo = [str(erro)]
	raise Falha("nao foi possivel clonar " + REPO + (": " + motivo[-1] if motivo else "") +
	            " (git no PATH? login no GitHub? rede?). Alternativa: atualize um clone da "
	            "iconografia com `git pull` e passe a pasta dele ao script.")


def iguais(a, b):
	x, y = Path(a).read_bytes(), Path(b).read_bytes()
	if str(a).endswith(".svg"):
		# SVG e texto: o git pode trocar a quebra de linha na copia de trabalho.
		return x.replace(b"\r\n", b"\n") == y.replace(b"\r\n", b"\n")
	return x == y


def diferencas(origem):
	difs = []
	for destino, arquivo in ARQUIVOS.items():
		alvo = RAIZ / destino
		if not alvo.is_file():
			difs.append("falta    " + destino)
		elif not iguais(origem / arquivo, alvo):
			difs.append("difere   " + destino + "  (iconografia: " + NOME + "/" + arquivo + ")")
	return difs


def conferir(clone, mudar):
	"""Devolve (versao da iconografia, lista de diferencas)."""
	tmp = None if clone else Path(tempfile.mkdtemp(prefix="iconografia-"))
	base = Path(clone).resolve() if clone else tmp / "repo"
	try:
		if clone:
			if git("-C", str(base), "status", "--porcelain", "--", NOME).stdout.strip():
				raise Falha("o clone tem alteracoes nao registradas em " + NOME +
				            "/: o icone tem de vir de um commit do main")
		else:
			clonar(base)
		r = git("-C", str(base), "log", "-1", "--format=%h (%cs) %s")
		if r.returncode != 0:
			raise Falha(str(base) + " nao e um clone git da iconografia")
		versao = r.stdout.strip()
		origem = base / NOME
		for arquivo in ARQUIVOS.values():
			if not (origem / arquivo).is_file():
				raise Falha("a iconografia nao tem " + NOME + "/" + arquivo)
		difs = diferencas(origem)
		if difs and mudar:
			for destino, arquivo in ARQUIVOS.items():
				conteudo = (origem / arquivo).read_bytes()
				if destino.endswith(".svg"):
					# O .gitattributes do projeto pede LF; o clone pode ter vindo em CRLF.
					conteudo = conteudo.replace(b"\r\n", b"\n")
				(RAIZ / destino).parent.mkdir(parents=True, exist_ok=True)
				(RAIZ / destino).write_bytes(conteudo)
		return versao, difs
	finally:
		if tmp:
			apagar(tmp)


def modo_hook():
	try:
		versao, difs = conferir(None, False)
	except Exception as erro:  # o hook nunca derruba a sessao
		curto = str(erro).split(" (git no PATH")[0]
		return {
			"systemMessage": "Icone: nao deu para conferir com a iconografia ({}).".format(curto),
			"hookSpecificOutput": {
				"hookEventName": "SessionStart",
				"additionalContext": "Icone: nao deu para conferir com a iconografia ("
				+ str(erro) + "). Avise o dev no primeiro resumo e siga: o icone nao "
				"bloqueia a sessao. Antes de usar ou mexer no icone, rode "
				"`python .tools/conferir_icone.py` de novo (AGENTS.md, secao Icone).",
			},
		}
	if not difs:
		return {
			"systemMessage": "Icone em dia com a iconografia ({}).".format(versao.split(" ")[0]),
			"hookSpecificOutput": {
				"hookEventName": "SessionStart",
				"additionalContext": "Icone conferido no inicio da sessao: icone/ esta igual a "
				"versao atual de smithofpaws/geoinfra-iconografia (" + versao + ").",
			},
		}
	return {
		"systemMessage": "Icone desatualizado em relacao a iconografia (main em {}): {} "
		                 "arquivo(s) a copiar.".format(versao.split(" ")[0], len(difs)),
		"hookSpecificOutput": {
			"hookEventName": "SessionStart",
			"additionalContext": "O icone do PUG esta DESATUALIZADO em relacao ao main de "
			"smithofpaws/geoinfra-iconografia (" + versao + "):\n" + "\n".join(difs) +
			"\n\nNo primeiro resumo da sessao, antes de qualquer outra tarefa, avise o dev "
			"e proponha atualizar: `python .tools/conferir_icone.py --atualizar`, conferir "
			"`git status` e fazer um commit so disso, citando o commit da iconografia acima "
			"(AGENTS.md, secao Icone). O icone novo so chega aos usuarios na proxima release.",
		},
	}


def main(argv):
	if "--hook" in argv:
		if not sys.stdin.isatty():
			sys.stdin.read()  # o JSON do evento; nao e usado
		sys.stdout.write(json.dumps(modo_hook()))
		return 0
	mudar = "--atualizar" in argv
	soltos = [a for a in argv if not a.startswith("--")]
	clone = soltos[0] if soltos else None
	try:
		versao, difs = conferir(clone, mudar)
	except Falha as erro:
		print("Erro: " + str(erro), file=sys.stderr)
		return 2
	if clone:
		print("Clone local: " + str(Path(clone).resolve()) + " (o script nao busca no GitHub nesse modo)")
	print("Iconografia: " + versao)
	if not difs:
		print("icone/ igual a versao atual da iconografia ({} arquivos).".format(len(ARQUIVOS)))
		return 0
	print("\n".join(difs))
	if mudar:
		print("\nAtualizado ({} arquivos). Faca um commit so disso, citando a versao da "
		      "iconografia acima.".format(len(ARQUIVOS)))
		return 0
	print("\nO icone esta desatualizado. Rode  python .tools/conferir_icone.py --atualizar  "
	      "e faca um commit so disso, citando o commit da iconografia acima.")
	return 1


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
