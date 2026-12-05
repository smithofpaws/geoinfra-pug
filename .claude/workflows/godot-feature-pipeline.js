export const meta = {
  name: 'godot-feature-pipeline',
  description: 'Entrega um card do PUG: design, TDD, portao automatizado, review em laco e smoke test com PNG.',
  whenToUse: 'Quando um card em Cards/ esta com status ready e o dev pediu para executa-lo. Passe args: { cardId: "0001-slug", root: "<caminho absoluto do checkout, ou da worktree>" }. O root e obrigatorio: o caminho do projeto muda de maquina para maquina. Na retomada de um run morto (o runner da fila), acrescente resume: "<o que ja foi feito, em uma frase>".',
  phases: [
    { title: 'Design', detail: 'le o card e escreve spec.md com contrato tipado e mapeamento AC-prova' },
    { title: 'Implement', detail: 'TDD: teste vermelho, implementacao minima, verde' },
    { title: 'Gate', detail: 'guardrails.py + suite GUT + parser do Godot; mede os markdowns contra o teto' },
    { title: 'Review', detail: 'LGPD, contratos de dados, regressao, cobertura de AC' },
    { title: 'Fix', detail: 'aplica so os findings bloqueantes' },
    { title: 'Smoke', detail: 'roda o programa e captura PNG por AC visual' },
    { title: 'Compact', detail: 'so com o card aprovado e um markdown acima do teto: reduz o arquivo sem perder regra, ou o devolve como estava' },
  ],
}

// O args as vezes chega como *string* JSON em vez de objeto, dependendo de como
// o invocador serializa (aprendido no 3d World: uma vez o cardId virou o JSON
// inteiro, outra o args.root virou undefined e a execucao de worktree gravou no
// checkout principal). Normalizar uma vez, aqui, e a unica forma de o resto do
// script poder confiar no que le.
//
// Tres formas aceitas: objeto (o caso normal), string JSON (o bug) e o id cru
// como string (forma antiga; sem root, hoje para no teste da raiz logo abaixo).
const input = (() => {
  if (args && typeof args === 'object') return args
  if (typeof args !== 'string') return {}
  try {
    const parsed = JSON.parse(args)
    return (parsed && typeof parsed === 'object') ? parsed : { cardId: args }
  } catch (_) {
    return { cardId: args }
  }
})()

// Caminhos absolutos: as skills sao passadas por caminho no prompt, nao por
// disparo automatico. Skill dispara por casamento de descricao, e num pipeline
// deterministico isso seria cara ou coroa.
//
// A raiz e obrigatoria. O projeto vive em caminhos diferentes em cada maquina
// (O:/OneDrive/... num PC, C:/Users/<usuario>/OneDrive/... em outro), e o antigo
// padrao fixo fazia os agentes procurarem as skills e gravarem num caminho que
// nao existe. Falhar aqui, antes do primeiro agente, e o mais barato. E tambem a
// raiz que permite rodar dois cards em paralelo em worktrees diferentes: ela
// decide onde o spec.md, o codigo e os PNGs de smoke sao gravados.
// Nao ha process.cwd() aqui — o script roda sem acesso a API do Node.
if (!input.root || typeof input.root !== 'string') {
  throw new Error('godot-feature-pipeline: passe args: { cardId: "NNNN-slug", root: "<caminho absoluto do checkout>" }. ' +
    'O caminho do projeto muda de maquina para maquina, por isso nao ha padrao.')
}
// Barras normais e sem barra final: a raiz vira prefixo de todos os caminhos.
let raiz = input.root.split(String.fromCharCode(92)).join('/')
while (raiz.endsWith('/')) raiz = raiz.slice(0, -1)
const ROOT = raiz
const SKILLS = ROOT + '/.claude/skills'
const SKILL_DESIGN = SKILLS + '/godot-feature-design/SKILL.md'
const SKILL_DEV = SKILLS + '/godot-gdscript-dev/SKILL.md'
const SKILL_REVIEW = SKILLS + '/godot-code-review/SKILL.md'
const SKILL_SMOKE = SKILLS + '/godot-smoke-test/SKILL.md'

const MAX_ROUNDS = 3

const SPEC_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['layers', 'contracts', 'ac_mapping', 'spec_path'],
  properties: {
    spec_path: { type: 'string', description: 'Caminho do spec.md gravado' },
    layers: { type: 'array', items: { type: 'string' } },
    contracts: {
      type: 'array',
      description: 'Assinaturas publicas novas ou alteradas, ja tipadas',
      items: { type: 'string' },
    },
    ac_mapping: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['ac', 'method', 'where'],
        properties: {
          ac: { type: 'string' },
          method: { type: 'string', enum: ['headless', 'smoke', 'manual'] },
          where: { type: 'string' },
        },
      },
    },
    data_contract_risk: { type: 'string' },
  },
}

const GATE_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['guardrails_clean', 'tests_passed', 'parser_clean', 'markdown_acima'],
  properties: {
    guardrails_clean: { type: 'boolean' },
    tests_passed: { type: 'boolean' },
    parser_clean: { type: 'boolean' },
    markdown_acima: {
      type: 'array',
      items: { type: 'string' },
      description: 'A lista `acima` do JSON de python .tools/teto_markdown.py --json, verbatim',
    },
    output: { type: 'string', description: 'Trecho relevante da saida em caso de falha' },
  },
}

const COMPACT_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['files', 'conferir_passed', 'restored', 'files_touched', 'notes'],
  properties: {
    files: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['file', 'chars_before', 'chars_after'],
        properties: {
          file: { type: 'string' },
          chars_before: { type: 'integer' },
          chars_after: { type: 'integer', description: 'A medida final no disco, pelo teto_markdown.py' },
        },
      },
    },
    conferir_passed: { type: 'boolean' },
    restored: { type: 'boolean', description: 'true quando os arquivos voltaram ao que eram antes da fase' },
    files_touched: { type: 'array', items: { type: 'string' } },
    notes: { type: 'string' },
  },
}

const REVIEW_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['findings', 'verdict'],
  properties: {
    verdict: { type: 'string', enum: ['clean', 'changes_required'] },
    findings: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['file', 'line', 'blocking', 'summary', 'failure_scenario', 'fix'],
        properties: {
          file: { type: 'string' },
          line: { type: 'integer' },
          severity: { type: 'string', enum: ['low', 'medium', 'high'] },
          blocking: { type: 'boolean' },
          summary: { type: 'string' },
          failure_scenario: { type: 'string' },
          fix: { type: 'string' },
        },
      },
    },
  },
}

const SMOKE_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['smoke_passed', 'log_clean', 'ac_results'],
  properties: {
    smoke_passed: { type: 'boolean' },
    log_clean: { type: 'boolean' },
    ac_results: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['ac', 'method', 'verdict'],
        properties: {
          ac: { type: 'string' },
          method: { type: 'string', enum: ['headless', 'smoke', 'manual'] },
          verdict: { type: 'string', enum: ['passed', 'failed', 'not_verified'] },
          evidence: { type: 'string' },
        },
      },
    },
    notes: { type: 'string' },
  },
}

const cardId = input.cardId || null
if (!cardId) {
  throw new Error('godot-feature-pipeline: passe args: { cardId: "NNNN-slug" }')
}
const cardDir = ROOT + '/Cards/' + cardId

// Retomada (runner da fila: a sessao anterior morreu num limite de uso com o run em
// voo e a arvore ja tem o trabalho): a nota chega em args.resume e o Design e o
// Implement a leem para validar a spec.md e completar a arvore em vez de refazer.
const resumeNote = input.resume ? String(input.resume) : ''
const RESUME_DESIGN = resumeNote ? [
  '',
  'RETOMADA: ' + resumeNote,
  'A spec.md ja existe em ' + cardDir + '/spec.md: leia-a, valide-a contra o card e devolva o',
  'estruturado a partir dela; nao a reescreva, a arvore ja foi escrita sobre esse contrato.',
] : []
const RESUME_IMPLEMENT = resumeNote ? [
  '',
  'RETOMADA: ' + resumeNote,
  'A arvore ja contem a implementacao do run anterior: `git status --short` e `git diff` ANTES',
  'de escrever; complete o que falta em vez de reescrever; nunca `git checkout --`, `git restore`,',
  '`git stash` nem reverter arquivo; se os portoes ja estao verdes sobre a arvore, confirme e',
  'reporte (a fase Gate roda a suite inteira).',
] : []

// Contexto comum. Os portoes sao comandos reais, ja verificados neste projeto —
// nenhum agente deve inventar uma variante.
const CONTEXT = [
  'Projeto: PUG (Pacote de Utilidades para Graduacao), Godot 4.7, GL Compatibility.',
  'Raiz: ' + ROOT + '.',
  'Convencoes: AGENTS.md (arquitetura, LGPD, multi-curso) e FORMATACAO.md (estilo).',
  'Card: ' + cardDir + '/card.md',
  '',
  'LGPD — regra absoluta: o repositorio e PUBLICO. Nenhum dado pessoal real em',
  'arquivo versionado (card, spec, teste, fixture, PNG de smoke). dados/ e leitura',
  'proibida para agentes; fixtures ficticias moram em test/fixtures/.',
  '',
  'Portoes (comandos exatos, nao improvise variantes):',
  '  python .tools/guardrails.py            # gdlint + regras do projeto (baseline/catraca)',
  '  python .tools/run_tests.py             # suite GUT headless',
  '  parser do Godot, conforme o sistema desta maquina:',
  '    Windows: "C:/Program Files/Godot/Godot_console.exe" --headless --path . --editor --quit',
  '    Linux:   godot --headless --path . --editor --quit',
  'O --check-only isolado gera falso positivo (autoloads nao resolvem). Nao use.',
].join('\n')

log('Card ' + cardId + ': iniciando pipeline')

// ---------------------------------------------------------------- Design ----
phase('Design')
const spec = await agent(
  [
    'Leia PRIMEIRO a skill de design em ' + SKILL_DESIGN + ' e siga-a.',
    '',
    CONTEXT,
    '',
    'Tarefa: transformar o card em spec executavel e grava-la em ' + cardDir + '/spec.md.',
    'Nao escreva codigo de producao nem testes nesta fase.',
    'Todo AC do card precisa aparecer no mapeamento AC -> prova. Um AC sem prova e um',
    'card que vai fechar sem estar pronto.',
  ].concat(RESUME_DESIGN).join('\n'),
  { label: 'design:' + cardId, phase: 'Design', schema: SPEC_SCHEMA },
)

if (!spec) {
  throw new Error('godot-feature-pipeline: a fase de design nao retornou spec')
}
log('Spec pronta: ' + spec.contracts.length + ' contrato(s), ' + spec.ac_mapping.length + ' AC(s) mapeado(s)')

// ------------------------------------------------------------- Implement ----
phase('Implement')
await agent(
  [
    'Leia PRIMEIRO a skill de implementacao em ' + SKILL_DEV + ' e siga-a.',
    '',
    CONTEXT,
    'Spec: ' + cardDir + '/spec.md',
    '',
    'Tarefa: implementar a spec sob TDD — teste vermelho, implementacao minima, verde,',
    'refactor. Escreva teste APENAS para a camada testavel headless descrita na skill;',
    'nao fabrique teste para modulos de cena (scenes/Modulos/, scenes/Complementares/,',
    'main.gd, barraprincipal.gd) nem para caminhos de rede/UI.',
    'Ao terminar, rode os tres portoes acima e so entao reporte.',
  ].concat(RESUME_IMPLEMENT).join('\n'),
  { label: 'implement:' + cardId, phase: 'Implement', model: 'sonnet' },
)

// -------------------------------------------------- Gate / Review / Fix ----
let round = 0
let lastReview = null
let lastGate = null

while (round < MAX_ROUNDS) {
  round += 1

  lastGate = await agent(
    [
      CONTEXT,
      '',
      'Tarefa: rodar os tres portoes, nesta ordem, e reportar o resultado literal.',
      '  1. python .tools/guardrails.py',
      '  2. python .tools/run_tests.py',
      '  3. parser do Godot (Windows: "C:/Program Files/Godot/Godot_console.exe";',
      '     Linux: godot) com --headless --path . --editor --quit',
      'Depois, a medida (nunca reprova o portao): python .tools/teto_markdown.py --json;',
      'devolva em `markdown_acima` a lista `acima` desse JSON, verbatim (vazia se nada passou do teto).',
      'Nao conserte nada. Voce e o medidor, nao o consertador.',
      'Em caso de falha, inclua em `output` o trecho da saida que mostra a causa.',
    ].join('\n'),
    { label: 'gate:r' + round, phase: 'Gate', model: 'sonnet', effort: 'low', schema: GATE_SCHEMA },
  )

  const gateOk = lastGate
    && lastGate.guardrails_clean && lastGate.tests_passed && lastGate.parser_clean

  lastReview = await agent(
    [
      'Leia PRIMEIRO a skill de review em ' + SKILL_REVIEW + ' e siga-a.',
      '',
      CONTEXT,
      'Spec: ' + cardDir + '/spec.md',
      'Rodada de review: ' + round + ' de ' + MAX_ROUNDS + '.',
      '',
      'Revise a mudanca inteira. Rode `git add -N .` ANTES de `git diff HEAD`: os',
      'testes novos sao arquivos nao rastreados e ficariam invisiveis no diff — e sao',
      'exatamente o que o criterio de cobertura de AC precisa ler. Confira tambem',
      '`git status --short` para nao perder arquivo nenhum.',
      'NAO reporte estilo, tipagem, tabs nem violacao de camada: o guardrails.py ja',
      'cobre isso deterministicamente e reportar de novo queima a rodada em ruido.',
      'Anexe os findings desta rodada a ' + cardDir + '/review.md.',
    ].join('\n'),
    { label: 'review:r' + round, phase: 'Review', model: 'sonnet', schema: REVIEW_SCHEMA },
  )

  const blockers = lastReview ? lastReview.findings.filter(f => f.blocking) : []
  log('Rodada ' + round + ': gate=' + (gateOk ? 'ok' : 'falhou') + ', bloqueantes=' + blockers.length)

  if (gateOk && blockers.length === 0) {
    break
  }
  if (round === MAX_ROUNDS) {
    log('Limite de ' + MAX_ROUNDS + ' rodadas atingido sem veredito limpo')
    break
  }

  const gateReport = gateOk
    ? 'Os portoes passaram.'
    : 'PORTAO FALHOU:\n' + ((lastGate && lastGate.output) || '(sem saida)')

  await agent(
    [
      'Leia PRIMEIRO a skill de implementacao em ' + SKILL_DEV + ' e siga-a.',
      '',
      CONTEXT,
      '',
      gateReport,
      '',
      'Findings bloqueantes a corrigir:',
      JSON.stringify(blockers, null, 2),
      '',
      'Tarefa: corrigir EXATAMENTE isto. Nao reabra o design, nao refatore o que nao',
      'foi apontado, nao mude a spec. Se um finding parecer errado, corrija o que da e',
      'explique o que discorda em vez de ignorar em silencio.',
      'Cada correcao com comportamento testavel headless ganha teste.',
    ].join('\n'),
    { label: 'fix:r' + round, phase: 'Fix', model: 'sonnet' },
  )
}

// ----------------------------------------------------------------- Smoke ----
phase('Smoke')
const smoke = await agent(
  [
    'Leia PRIMEIRO a skill de smoke test em ' + SKILL_SMOKE + ' e siga-a.',
    '',
    CONTEXT,
    'Spec: ' + cardDir + '/spec.md',
    'Pasta de evidencias: ' + cardDir + '/smoke/',
    '',
    'Tarefa: provar os ACs visuais do card com o programa rodando.',
    'ANTES de capturar, garanta que nenhum dado pessoal real pode aparecer na tela:',
    'dados/ vazio ou fixtures ficticias. PNG com nome real de aluno/docente e falha',
    'automatica do smoke, mesmo que o AC tenha passado.',
    'Capture com --write-movie SEMPRE limitado por --quit-after, renomeie os frames',
    'que provam cada AC pelo nome do AC, e apague o resto.',
    'Compare o log com um baseline; PNG bonito com push_error novo e falha.',
    'AC que exige interacao de mouse NAO pode ser automatizado neste projeto: marque',
    'como manual com roteiro, nunca declare sucesso no lugar do dev.',
    'Grave ' + cardDir + '/smoke/smoke.md.',
  ].join('\n'),
  { label: 'smoke:' + cardId, phase: 'Smoke', model: 'sonnet', schema: SMOKE_SCHEMA },
)

// O status do card, o indice e o commit ficam com o orquestrador, fora daqui:
// quem decide parar a fila precisa estar no circuito.
const blockers = lastReview ? lastReview.findings.filter(f => f.blocking) : []
const gateOk = lastGate
  && lastGate.guardrails_clean && lastGate.tests_passed && lastGate.parser_clean
const passed = Boolean(gateOk) && blockers.length === 0 && Boolean(smoke && smoke.smoke_passed)

// --------------------------------------------------------------- Compact ----
// Teto dos markdowns de toda sessao (ideia do 3d World, 2026-11-29): o CLAUDE.md
// importa o AGENTS.md, que importa o FORMATACAO.md, e os dois entram em toda sessao
// e em todo agente deste pipeline. O teto de cada um mora em .tools/teto_markdown.py
// (fonte unica); o Gate o mede. Acima dele, esta fase reduz o arquivo sozinha, sem o
// dev pedir. So com o card aprovado: o card que falha fica com a arvore para o dev, e
// o proximo card aprovado mede de novo. Ela nunca muda o veredito nem para a fila: se
// o --conferir nao passa, os arquivos voltam ao que eram.
const acima = (lastGate && Array.isArray(lastGate.markdown_acima)) ? lastGate.markdown_acima : []
let compact = null
if (passed && acima.length > 0) {
  phase('Compact')
  compact = await agent(
    [
      'Voce e a fase Compact do pipeline. Sem skill propria: siga esta instrucao inline.',
      '',
      'Acima do teto (python .tools/teto_markdown.py): ' + acima.join(', ') + '.',
      'Esses arquivos entram no contexto de toda sessao e de todo agente do pipeline (o CLAUDE.md',
      'importa o AGENTS.md, que importa o FORMATACAO.md), entao cada linha custa em todo card.',
      'Reduza cada um ate o alvo que o teto_markdown.py mostra, sem perder regra. O dev nunca',
      'precisa pedir isto: e automatico, e esta fase nunca derruba o card nem para a fila.',
      '',
      'LIMITE: so pode editar os arquivos acima e .claude/rules/*.md. NAO rode `git add`/`git commit`/',
      '`git stash`/`git checkout`/`git reset`. NAO toque em codigo, teste, card, indice, spec,',
      'review.md nem smoke.md.',
      '',
      CONTEXT,
      '',
      'Passos, nesta ordem:',
      '1. Copie cada arquivo para fora do repositorio (seu diretorio de rascunho) antes de editar.',
      '2. Fica: regra transversal (vale para qualquer card: arquitetura, LGPD, convencoes',
      '   multi-curso, interface, git) e os pinos que o --conferir exige (a tabela ARQUIVOS de',
      '   .tools/teto_markdown.py, entre eles a linha `@FORMATACAO.md` do AGENTS.md). Sai: historico',
      '   ("antes", "foi assim que", "desde a versao X"), exemplo repetido, a mesma regra dita duas',
      '   vezes e o detalhe que so importa a quem mexe numa area especifica. `git log -p -- <arquivo>`',
      '   mostra o que cresceu desde a ultima compactacao.',
      '3. Detalhe de area vai para .claude/rules/<tema>.md, com frontmatter `paths:` listando so os',
      '   arquivos e pastas daquela area (ex.: o detalhe de release em .claude/rules/release.md, com',
      '   paths ferramentas/publicar_release.ps1, export_presets.cfg e standalone_scripts/io/atualizador.gd):',
      '   o Claude Code so o carrega quando um desses arquivos e lido. Leve o titulo da secao junto e',
      '   deixe no arquivo de origem uma linha apontando o .md da regra. Historico sai sem destino: o',
      '   git guarda a versao longa; cite no cabecalho do arquivo o commit dela (`git rev-parse --short HEAD`).',
      '4. Escreva no idioma, no tom e na quebra de linha do arquivo; LF.',
      '5. Rode `python .tools/teto_markdown.py --conferir`: teto, os titulos da versao do HEAD (no',
      '   arquivo ou em .claude/rules/), os pinos e o `paths:` de cada regra. Acima do alvo, volte ao',
      '   passo 2. Vermelho: conserte e rode de novo, uma vez. Ainda vermelho: copie as copias do',
      '   passo 1 de volta, apague o que criou em .claude/rules/ e devolva `restored: true`.',
      '',
      'Devolva files (chars_before e chars_after de cada arquivo, a medida final no disco),',
      'conferir_passed, restored, files_touched e notes (o que saiu e para onde foi, em uma ou duas frases).',
    ].join('\n'),
    { label: 'compact:' + cardId, phase: 'Compact', model: 'sonnet', schema: COMPACT_SCHEMA },
  )
  if (compact) {
    log('Compact: ' + compact.files.map(f => f.file + ' de ' + f.chars_before + ' para ' + f.chars_after).join(', ') +
      (compact.restored ? ' (restaurado: o --conferir nao passou)' : ''))
  } else {
    log('Compact: o agente nao devolveu resultado; os markdowns ficam como estavam')
  }
}

log('Card ' + cardId + ': ' + (passed ? 'PASSOU' : 'FALHOU') + ' apos ' + round + ' rodada(s)')

return {
  cardId: cardId,
  passed: passed,
  rounds: round,
  spec: spec,
  gate: lastGate,
  remainingFindings: lastReview ? lastReview.findings : [],
  blockingFindings: blockers,
  smoke: smoke,
  compact: compact,
}
