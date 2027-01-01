export const meta = {
  name: 'card-loop',
  description: 'Forge card loop: ready cards through build, check, review, a batch gate and merge',
  phases: [
    { title: 'Plan', detail: 'repo check, board sync, one queue --start per batch' },
    { title: 'Build', detail: 'builder in a worktree, close.py check, review by tier, at most one fix round' },
    { title: 'Gate', detail: 'gate.py start, wait, close.py merge' },
  ],
}

// Section 4 of the brief. Scripts count, check and merge; agents build and judge. Every agent() call pins its model and effort. A null agent is an infrastructure failure: its card goes back to ready, and two in a row stop the run. A parked card
// goes to needs_you with a one-line reason and stops only the cards that wait on it (K9: board.py queue withholds them). The loop
// never stops to ask. Nothing an agent copies decides a merge: close.py check and review write records, and close.py merge reads them itself.
const REPO = String((args || {}).repo || '')
const K = Math.min(Math.max(Number((args || {}).k) || 4, 1), 4)  // v0.6.4: 4 builder slots (3 before)
const MAX = Math.max(Number((args || {}).maxCards) || 3, 0)
const KEEP_SCORE = 80   // review findings scored under this are counted, not acted on
const KIT = 'py -3.12 .claude/kit'
const T = type => ({ type })
const RUN = { type: 'object', required: ['output'], properties: { output: T('object'), exit: T('integer') } }
const BUILD = { type: 'object', required: ['slug', 'base_sha', 'head_sha', 'blocked'], properties: {
  slug: T('string'), base_sha: T('string'), head_sha: T('string'), worktree: T('string'),
  blocked: T(['string', 'null']), red_on_main: { type: 'array', items: T('string') },  // v0.6.12 (R5): ids the landing's selection fails that fail on the base too
  outside_edits: { type: 'array', items: { type: 'object', required: ['file', 'sentence'], properties: { file: T('string'), sentence: T('string') } } },  // changed outside risk_paths, with the property's sentence that requires it
  outside_needed: { type: 'array', items: { type: 'object', required: ['file', 'reason'], properties: { file: T('string'), reason: T('string') } } } } }  // needed, but not the builder's to change
// The second builder's reply: BUILD's fields and what it repaired; BUILD itself stays as every other builder call has it
const SECOND = { ...BUILD, properties: { ...BUILD.properties, repairs: { type: 'array', items: { type: 'object', required: ['what', 'input'], properties: { what: T('string'), input: T('string') } } } } }
const REVIEW = { type: 'object', required: ['verdict', 'findings', 'noticed'], properties: {
  verdict: { type: 'string', enum: ['accept', 'fix', 'park'] }, noticed: T('string'),
  findings: { type: 'array', items: { type: 'object', required: ['severity', 'what'], properties: {
    severity: { type: 'string', enum: ['blocker', 'medium', 'low'] }, score: T('integer'), where: T('string'),
    what: T('string'), probe: T('string'), confirms: { type: 'array', items: T('string') } } } } } }  // probe: the text of the failing test that proves a blocker; confirms: labels of the readers' findings it reproduces
const READ = { type: 'object', required: ['findings'], properties: { findings: { type: 'array', items: { type: 'object', required: ['where', 'what', 'evidence'],
  properties: { where: T('string'), what: T('string'), evidence: T('string') } } } } }
// What the readers before a first review are asked, one question each, in this order (forge.toml review_readers: how many)
const QUESTIONS = [
  'EVERY WAY IN. List each command, option, function, route and import path that reaches the changed behaviour, and say whether the card\'s promise holds there. The ways the change did not touch are the main interest.',
  'THE NEIGHBOUR. What did the changed code do before for inputs the card does not mention? Run such inputs on base and on head, and name every difference the property does not ask for.',
  'THE OUTSIDER. Without opening the diff first, take the three things a user would plainly try and run them against head.']

const summary = { repo: REPO, waits: {}, done: [], parked: {}, returned: {}, gates: [], later: [], effort: {}, stopped: null }
// Two flows run at once since v0.6.1 (the gate chain and the next batch), so each keeps its own count of null agents
// in a row: a gate wait that failed and a builder that failed are not "two in a row". The gate chain's own check and
// review of a rebased card count with the batches.
const streak = { main: 0, gate: 0 }
const stamp = {}, retaken = new Set(), moving = new Set()  // v0.6.9: slug -> `moved` after this run's last move of it; cards taken a second time
let needsYou = 0
function counted(label, phase, failedNow) {
  if (failedNow && (label === 'queue' || label.startsWith('gate text '))) return  // `ask` sends it once more, and a second failure halts new starts: a stop here would send the cards in flight back; a gate text has its own tries, and its gate starts without it
  const k = phase === 'Gate' ? 'gate' : 'main'
  streak[k] = failedNow ? streak[k] + 1 : 0
  if (failedNow) log(`infrastructure failure: ${label} (${streak[k]} in a row)`)
  if (streak[k] >= 2) summary.stopped = summary.stopped || 'two infrastructure failures in a row'
}
// Text for a command line keeps only plain characters, so no quoting can break the runner's shell.
const q = (s, max = 240) => '"' + String(s ?? '').replace(/[^\p{L}\p{N} .,:;_\/()=+@#%-]/gu, ' ').trim().slice(0, max) + '"'
const short = sha => String(sha || '').slice(0, 9), norm = p =>String(p || '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
// A commit named by a builder or a runner goes into the next command line only if it is one plain word.
const tok = v => /^[\w.\/-]{1,64}$/.test(String(v ?? ''))

// The runner relays a card's text and can cross two cards' or cut one (accession 12-24: a builder got its neighbour's goal and property), so board.py sends a digest of it; board.py's `digest` states the steps, which these are.
const fnv = text => {
  let h = 0x811C9DC5
  for (const ch of text) h = Math.imul(h ^ ch.codePointAt(0), 0x01000193) >>> 0
  return h.toString(16).padStart(8, '0')
}
const digest = c => fnv([c.slug, c.goal, c.property, c.done_when, (c.risk_paths || []).join('\x1e')].map(v => v ?? '').join('\x1f'))
const texted = c => ['goal', 'property', 'done_when'].every(k => typeof c[k] === 'string' && c[k].trim())
const whole = c => texted(c) && (!c.risk_paths || Array.isArray(c.risk_paths)) && c.digest === digest(c)  // the text the board holds for this slug, and nothing else

async function call(prompt, opts) {
  const out = await agent(prompt, opts)
  counted(opts.label, opts.phase, out === null)
  return out
}
// Every kit script runs through the runner agent (a workflow cannot run commands itself). Its reply is validated against RUN, and the script's own JSON comes back as `output`; what it reports steers the loop, never a merge.
async function run(cmd, label, phase = 'Build') {
  // Word for word: a `cd ... &&` prefix misses the allow list (Sprint 1, 2026-10-13; Glenn approved this wording)
  const s = await call(`Run this command exactly as written; the shell already starts in ${REPO}, so add no cd:\n\n${cmd}`,
    { agentType: 'runner', model: 'haiku', effort: 'low', schema: RUN, label, phase })
  if (s === null) return null
  let o = s.output  // v0.6.7 (K14d): a runner nested the answer once more ({output: {output: plan, exit}} 10-27, {output: {output: queue}, exit} 10-21); the plan read no toplevel: "wrong repo"
  while (o && typeof o === 'object' && Object.keys(o).every(k => k === 'output' || k === 'exit') && o.output && typeof o.output === 'object') o = o.output
  return o && typeof o === 'object' ? o : { runner_error: JSON.stringify(s).slice(0, 300) }
}

// `logged`: a park's reason and findings for parks.jsonl. Tries: 0 the note, 1 a plain note, 2 (a park only) the plain note without `logged`, so a text the runner cannot carry never keeps a card out of needs_you.
function move(slug, column, note, sets = {}, phase = 'Build', logged = '', tries = 0, flag = '') {
  const extra = Object.entries(sets).filter(([, v]) => v !== undefined && v !== null && v !== '')
    .map(([k, v]) => ` --set ${q(`${k}=${String(v).replace(/\\/g, '/')}`)}`).join('')
  moving.add(slug)  // until the answer is back and stamped, a queue answer that shows the card is this run's own move, not the driver's
  return run(`${KIT}/board.py move ${slug} ${column} --note ${q(note)}${extra}${logged}${flag}`, `${column} ${slug}`, phase).then(r => {
    if (r && /^[\w:.-]+$/.test(String(r.moved))) stamp[slug] = r.moved  // the board's stamp after this run's own move of the card
    if (r && !r.runner_error && !r.error || tries && !logged) return r
    return move(slug, column, tries ? note : `${note.split(':')[0]} (its full note failed in the runner)`, sets, phase, tries ? '' : logged, tries + 1, flag)  // v0.6.22: once more with a plain note (11-26 pf-lib2-picker-names: the runner dropped the closing quote, the card sat in building with no agent)
  }).finally(() => moving.delete(slug))
}
// The loop's own return of a card never overrides a hold: board.py leaves a card in needs_you or backlog where it is, and its answer's status says so.
const moveFree = (slug, column, note, sets, phase, flag = '') => move(slug, column, note, sets, phase, '', 0, ` --unless-held${flag}`)
const UNBUILT = ' --unbuilt'  // to ready, no builder started: the board gives the card back the resume offer its start kept
const onHold = r => ['needs_you', 'backlog'].includes((r || {}).status)
const given = new Map()  // slug -> every finding the reviewer gave in the card's present launch, for its park
const REASON_MAX = 4000  // characters of a park's reason that reach parks.jsonl (the board's note keeps 240)
// The summary records a park or a return only once its move came back: a move that throws leaves the card unrecorded, so the gate chain's catch still moves it out of gate.
async function park(slug, reason, phase, sets = {}) {
  await move(slug, 'needs_you', `parked: ${reason}`, sets, phase, ` --reason=${q(reason, REASON_MAX)}${(given.get(slug) || []).slice(-12).map(f => ` --finding=${q(f)}`).join('')}`)
  needsYou += 1, summary.parked[slug] = reason
  return null
}

async function backToReady(slug, reason, phase, sets = {}, flag = '') {
  await moveFree(slug, 'ready', reason, sets, phase, flag)
  summary.returned[slug] = reason
  return null
}
// v0.6.43: a line fault (main moved, merge refused, a gate error, a check with no result) names nothing to change: back to checking, not to a builder. The next run's board sync
// gates it again when its check passed at its head, once per head (board.py _gated); a second fault at that head parks (sync); no passing check rebuilds.
async function toCheck(slug, reason, phase = 'Gate') {
  await moveFree(slug, 'checking', reason, {}, phase)
  summary.returned[slug] = reason
  return null
}

// The gate's outcome is in its files but no answer came through: the card stays in gate, and the next run's board sync reads them.
const stay = async (slug, reason) => void (summary.returned[slug] = reason)

const cardText = c => `slug: ${c.slug}\ngoal (DONE line): ${c.goal}\nproperty: ${c.property}\n` +
  `done_when: ${c.done_when}\n${(c.claims || []).length ? 'claims (must hold on main, else report blocked): ' + c.claims.join(' | ') + '\n' : ''}risk_paths: ${(c.risk_paths || []).join(', ') || 'none given'}`
// A workflow script runs in a deterministic sandbox (no Date, no randomness, no I/O), so it keeps no clock: the ledger's `minutes` (agent work) and `waited_minutes` (the rest) come from board.py move and close.py land.
// A builder-type agent's prompt and options, the same for every such call
const onScratch = prompt => sync.scratch ? `${prompt}\nOn this machine the scratch folder is ${sync.scratch}: use it wherever your instructions say C:/pt.` : prompt
const asBuilder = (label, phase, effort, schema) => ({ agentType: 'builder', isolation: 'worktree', model: 'opus', effort, schema, label, phase })
// The builder-type call itself (shared with the resolver round): [reply, threw]. A call that throws never started an agent.
async function attempt(label, phase, prompt, effort = 'medium') {  // each builder call's effort goes into the summary
  try { summary.effort[label] = effort; return [await call(onScratch(prompt), asBuilder(label, phase, effort, BUILD)), false] }
  catch (e) { log(`infrastructure failure: ${label} threw: ${String(e).slice(0, 160)}`); counted(label, phase, true); return [null, true] }
}
// `before` is the card's launch count before this launch. A builder call that threw started no agent (K4b-2: 2026-10-16 every
// card threw before any work and was parked at 3 launches), so the launch is given back; one that returned nothing may have worked, and counts.
async function builder(lines, slug, label, before, phase = 'Build') {  // phase 'Gate' for the gate chain's own rounds
  const [b, threw] = await attempt(label, phase, lines.join('\n'))
  if (threw) return backToReady(slug, 'builder did not start (infrastructure failure)', phase, { launches: before })
  if (b === null) return backToReady(slug, 'builder did not return (infrastructure failure)', phase)
  return b.blocked ? park(slug, `builder: ${whyBlocked(b)}`, phase) : b
}
// The files come first: the board's note is cut at 240 characters, and the driver adds them to the card's risk_paths.
const whyBlocked = b => {
  const need = (b.outside_needed || []).map(n => ({ ...n, file: String(n.file).replace(/\\/g, '/') }))
  return need.length ? `needs outside its list ${need.map(n => n.file).join(', ')}; ${b.blocked}; ${need.map(n => `${n.file}: ${n.reason}`).join('; ')}` : b.blocked
}
// The outside edits of every builder reply of this run stay with the card: a later round's diff still holds the earlier ones.
const keepEdits = (st, b) => { st.edits = [...new Set([...(st.edits || []), ...(b.outside_edits || []).map(e => JSON.stringify(e))])] }
// A round on the card branch starts in a fresh worktree of main, which may have moved past the card's base (a landing or a driver
// commit: 2026-10-22 two fix rounds were parked on `git merge --ff-only`): the worktree detaches at the card's head; main is never touched (v0.6.5: not `git reset --hard`, which settings.json and guard.py deny to agents).
const onBranch = (slug, head) => [`The card's last commit is ${head} (card/${slug} can lag it: the loop moves the branch only on a passing check). Continue from it: first run`,  // v0.6.12 review: the commit, never the branch name
  `\`git switch --detach ${head}\` (your worktree leaves its own branch; main is untouched); if that fails, stop and report it as blocked.`]
const KIT_MOVES = slug => `Begin each commit subject with \`${slug}: \`. Commit your work; do not move card/${slug} (no git branch -f, no git update-ref): the loop checks your HEAD and moves the branch to it.`  // v0.6.12 (R2): a builder's sandbox cannot write the main repo's .git; close.py advance checks the builder's HEAD (when it descends from card/<slug>) and moves the branch to it.
const TRIPWIRES = 'Last, after your other tests and right before you commit, run `py -3.12 -X utf8 scripts/bt.py --tripwires`: the test files that most often turned this repo\'s gates red (scripts/tripwires.txt, rebuilt each week). Fix what it turns red; a test that is red at your base too goes in "red_on_main".'  // v0.6.44 (Fable review action 2): 96% of builders ran raw pytest and a slip cost a whole gate
const landingRun = base => [landingSel(base), sync.tripwires ? TRIPWIRES : ''].filter(Boolean).join('\n')
const landingSel = base => sync.lane && sync.lane.select ? ['Before you reply, run the tests a landing runs for your change:',  // v0.6.12 (R5): before it replies, a builder runs the selection a landing runs for its diff (the gate's select_cmd and full_cmd: board.py plan's `lane`).
  `\`${sync.lane.select.replace('{base}', base).replace('{head}', 'HEAD')}\` prints test files (FULL: run done_when and the test files you touched instead); run \`${sync.lane.run.replace(/(\s(?:-n|--numprocesses)[=\s]*)(\d+)/, (m, a, n) => a + Math.min(+n, 1))} <those files>\` in quiet foreground calls of at most 5 test files each (the guard refuses more).`,  // v0.6.37 (11-30): at most 1 xdist worker in a builder's own run (v0.6.29: 2) (a -n 3 one over 131 files held 6 GB at 90% RAM used)
  `Run each test that fails there alone at your base (\`git switch --detach ${base}\`, the test, then \`git switch --detach <your head>\`): one that fails there too is red on main,`,
  'not yours: list it in "red_on_main" and leave it; fix every other failure before you reply.'].join('\n') : ''
const noteReds = (slug, b) => b && (b.red_on_main || []).length && log(`${slug}: red on main, not this card's: ${b.red_on_main.slice(0, 5).join(', ')}`)
// close.py advance of st.head, waited out: { c: its answer }, or { why } when it gave none to wait for (`loose`: a check that may still be running)
async function measure(st, phase) {
  const slug = st.card.slug
  const wt = st.worktree ? ` --worktree ${q(String(st.worktree).replace(/\\/g, '/'))}` : ''
  // A big card's check outlasts the runner's 10-minute tool limit, so it runs detached (as the gate does) and is polled.
  const head = tok(st.head) ? ` --head ${st.head}` : ''  // v0.6.12 (R2): the builder's HEAD; close.py moves card/<slug> to it once it checks green
  let c
  for (let retry = false; ; retry = true) {  // kit-check-gone-is-retried: a check still running after its last wait is run once more on the same head
    c = await run(`${KIT}/close.py advance-start --slug ${slug} --base ${st.base || 'main'}${head}${wt} ` +
      `--launches ${st.launches} --rounds ${st.rounds} --wait`, `${retry ? 'check again' : 'check'} ${slug}`, phase)
    const id = c && tok(c.advance) ? c.advance : undefined
    if (c && c.ok === undefined && !id) return { why: `close.py advance-start gave no id: ${JSON.stringify(c).slice(0, 160)}`, loose: true }
    let polls = 1
    for (; id && polls < WAITS && c && c.running && !(retry && await nearKill(slug)); polls++)
      c = await run(`${KIT}/close.py advance-wait ${id} --max 540`, `check wait ${polls + 1} ${slug}`, phase)
    if (!c || !c.running) return { c }
    // stop it first: the park cleans up the worktree the check is still using, and a retry checks in the same folder
    const s = await run(`${KIT}/close.py advance-stop ${id}`, `stop check ${slug}`, phase)
    const loose = !s || s.stopped !== true
    if (retry || loose || await nearKill(slug)) return { why: `close.py check still running after ${polls - 1} waits; see .claude/forge/advances/${id}.log`, loose }
  }
}
function took(st, c) {  // the head a check measured, and the tier it gave the card
  st.head = c.head_sha
  st.tier = c.tier === 'high' || st.card.tier === 'high' || st.card.resume_head ? 'high' : 'low'  // a resumed card's builder died before it said done: always reviewed
}
// close.py advance measures the card branch itself (red on base, green on head), picks the tier and, when it passes, records the card as checking; null means the card is off this run.
async function check(st, phase = 'Build') {  // phase 'Gate' when the gate chain checks a rebased card
  const slug = st.card.slug, { c, why } = await measure(st, phase)
  if (why) return park(slug, why)
  if (c === null) return (st.pinned ? backToReady : toCheck)(slug, 'check runner did not return (infrastructure failure)', phase)  // v0.6.43: in a gate's fix round the checked head is the one that gate named red: not gated again
  if (c.ok === undefined) return (st.pinned ? backToReady : toCheck)(slug, `close.py check gave no result: ${JSON.stringify(c).slice(0, 160)}`, phase)
  if (!tok(c.head_sha)) return park(slug, `close.py check named no commit: ${JSON.stringify(c.head_sha).slice(0, 80)}`)
  took(st, c)
  if (c.ok) return (st.check = c)
  if (c.reasons.length && c.reasons.every(r => /^(timed out|killed under memory)/.test(r))) return park(slug, `${/^timed/.test(c.reasons[0]) ? 'timeout: ' : ''}${c.reasons.join('; ')}`.slice(0, 600), phase)  // v0.6.25 (R4): no fix round makes a slow command fast; the drafter bounds done_when to the card's own tests. v0.6.43: nor a head the RAM guard killed twice
  // the property passes on base: the card tests no change, and a fix round cannot make it test one
  if (c.property_exit && c.property_exit.base === 0) return park(slug, c.reasons.join('; '))
  if (st.rounds >= 1) return park(slug, `check fails after the fix round: ${c.reasons.join('; ')}`)
  return (await fix(st, c.reasons.join('; '))) && check(st, phase)
}
// The one fix round: on the card branch; close.py advance moves card/<slug> to the fix's head, only from the head that was checked (v0.6.12).
// v0.6.23 (11-26 pf-play2-top: a late fix round outran the grace): no fix, pin or gate fix round starts that would not end before the run's kill; the card parks (board.py move keeps its head).
// kit-deadline-fix-round (12-22: five pf cards parked 0-60 min past the deadline): inside the grace the round still runs while run_loop's brake does not say `a fix round needs`
const behind = slug => run(`${KIT}/run_loop.py --brake .`, `deadline ${slug}`, 'Plan')
const noTime = b => /a fix round needs/.test(String((b || {}).note))
const nearKill = async slug => noTime(await behind(slug))
const late = async (slug, why, phase) => (await nearKill(slug)) && (await park(slug, `past the run deadline, so no fix round: ${why}`.slice(0, 600), phase), true)
// The failing tests of a review's kept blockers, as prompt text only (never through q(), which is for command lines); cut by code point, so no character is split.
const PROBE_MAX = 2000
const probeText = probes => probes.map((p, i) => `--- failing test ${i + 1}${[...p].length > PROBE_MAX ? ` (cut at ${PROBE_MAX} characters)` : ''} ---\n${[...p].slice(0, PROBE_MAX).join('')}\n--- end of failing test ${i + 1} ---`).join('\n')
async function fix(st, problems, probes = []) {
  const slug = st.card.slug
  if (st.rounds >= 1) return park(slug, `still failing after the fix round: ${problems}`)
  if (await late(slug, problems, 'Build')) return null
  Object.assign(st, { rounds: st.rounds + 1, launches: st.launches + 1 })
  if (!(await move(slug, 'building', `fix round: ${problems}`, { launches: st.launches }))) return null
  const b = await builder([`Fix round for card ${slug} in the repo ${REPO}. Your folder is a fresh worktree of main.`,
    cardText(st.card), ...onBranch(slug, st.head), `The card was built on base ${st.base}.`,
    `Fix only these problems, then make done_when pass again:\n${problems}`,
    ...(probes.length ? [`Add each failing test below, which the reviewer wrote to prove a blocker, to a test file in the card's risk_paths as a real test that fails before your repair and passes after it.\n${probeText(probes)}`] : []),
    KIT_MOVES(slug), 'Then run done_when and the test files you touched.', landingRun(st.base),
    `Reply with base_sha ${st.base} (the card's base), head_sha: your HEAD, and "worktree": the output of \`git rev-parse --show-toplevel\`.`], slug, `fix ${slug}`, st.launches - 1)
  if (b && (!tok(b.head_sha) || String(st.head).startsWith(b.head_sha))) return park(slug, tok(b.head_sha) ? `the fix round made no commit (head still ${b.head_sha.slice(0, 9)}); open: ${problems}`.slice(0, 600) : 'the fix round named no commit')  // v0.6.21 (11-26 pf-sb-use-tags)
  if (b) noteReds(slug, b), keepEdits(st, b), st.head = b.head_sha  // the fix's commit: checked next, and the branch moved to it
  // the fix commit lives here; st.worktree stays the build's folder, which the board keeps for the cleanup at merge
  if (b && b.worktree) st.reviewDir = b.worktree
  return b && st  // close.py advance records the card as checking, with these rounds and launches
}

async function stageBuild(card) {
  // the gate chain can stop the run while board.py queue --start moves this batch to building: no builder ran, so the card goes back to ready with its launch given back, not left in building (where it would hold back its overlaps)
  if (summary.stopped) return backToReady(card.slug, 'run stopped before the build', 'Build', { launches: card.launches || 0 }, UNBUILT)
  // crash plan row 5: board sync found a dead run's builder commits for this card (resume_head on its worktree-wf_* branch): check them, no builder; a failing check takes the usual fix round from that head
  if (tok(card.resume_head) && tok(card.resume_base)) return { card, base: card.resume_base, head: card.resume_head, rounds: 0, launches: (card.launches || 0) + 1 }
  // board.py queue --start already moved the batch to building and counted the launch, so a builder that never returns
  // (or a run killed mid-build) still counts
  const b = await builder([`Build card ${card.slug} in the repo ${REPO}. Your folder is your own worktree of it.`,
    `First run \`git merge --ff-only ${sync.main}\` to start from local main; if that fails, report it as blocked.`,
    card.conflicts ? `It conflicted with main and could not be rebased: its earlier diff is in ${REPO}/.claude/forge/conflicts/${card.slug}.diff; read it and redo the card on the new main.` : '',
    cardText(card), card.steer ? `notes (the drafter's and the driver's steering, newest last; lines such as "builder started" are history):
${card.steer}` : '',
    KIT_MOVES(card.slug), landingRun(sync.main), 'Reply in the JSON form your instructions give, plus "worktree": the output of',
    '`git rev-parse --show-toplevel`.'], card.slug, `build ${card.slug}`, card.launches || 0)
  if (b && !(tok(b.base_sha) && tok(b.head_sha))) return park(card.slug, 'the builder named no base or head commit')
  noteReds(card.slug, b)
  const st = b && { card, base: b.base_sha, head: b.head_sha, worktree: b.worktree, rounds: 0,
    launches: (card.launches || 0) + 1 }  // a rebuild after a gate conflict counts as another launch
  if (st) keepEdits(st, b)
  return st
}
// forge.toml second_pass: before the gate, a second builder reads a green low-tier card on its first launch and repairs it, once. The card stays in checking with its checked head on the board (a run killed here
// leaves a checked card), no launch is counted, and the agent is called with agent(), not attempt(): a pass that fails counts as no failure of the run and the card goes on with the head already checked.
async function stageSecond(st) {
  if (!st || st.tier === 'high' || st.check.tests_only === true || st.rounds !== 0 || st.launches !== 1 || summary.stopped) return st
  const slug = st.card.slug, label = `second ${slug}`, went = second => Object.assign(st, { second })
  const brake = await behind(slug).catch(() => null)
  if (summary.stopped) return st
  if (!brake || brake.go !== true || noTime(brake)) return went(`skipped: ${(brake || {}).note || 'the brake gave no answer'}`)
  let b = null, lost = 'did not return'
  try {
    summary.effort[label] = 'medium'
    b = await agent(onScratch([`Second builder for card ${slug} in the repo ${REPO}. Your folder is a fresh worktree of main.`,
      cardText(st.card), ...onBranch(slug, st.head), 'In this round a switch that fails is not a block: reply with an empty head_sha and stop.',
      `The card was built on base ${st.base}. Another builder built this card, and its check is green.`,
      `Run \`git diff ${st.base} HEAD\` and read it against the card's goal and property as if you had to stand behind it; try it the way a user and a neighbouring caller would.`,
      'In all of this, run only the code of your worktree: never run an installed program of the project and never read or write its live data.',
      'Repair what is wrong or missing for the goal and the property by committing on top. Keep to the card\'s risk_paths and do not widen behaviour past what the property asks. When nothing needs repair, commit nothing.',
      'Write no verdict. Reply `blocked` only for a fault you reproduced by a run, that breaks the card\'s goal or property and whose repair needs a file outside risk_paths: name the input and the file, and list the file in "outside_needed".',
      KIT_MOVES(slug), 'After a repair, run done_when and the test files you touched.', landingRun(st.base),
      `Reply with base_sha ${st.base} (the card's base), head_sha: your HEAD, "worktree": the output of \`git rev-parse --show-toplevel\`, and "repairs": one item per repair, \`what\` you repaired and the \`input\` that showed the need; an empty list when nothing.`].join('\n')),
    asBuilder(label, 'Build', 'medium', SECOND))
  } catch (e) { lost = `did not start or return: ${String(e).slice(0, 160)}` }
  if (b && b.blocked) return park(slug, `second builder: ${whyBlocked(b)}`, 'Build')
  if (!b || !tok(b.head_sha)) return went(`failed: the second builder ${b ? 'named no head' : lost}`)
  noteReds(slug, b)
  const listed = (Array.isArray(b.repairs) ? b.repairs : []).filter(Boolean).map(r => `${oneLine(r.what, 1500)} (input: ${oneLine(r.input, 1500)})`.replace(/\\/g, '/')).join(' ; ')
  if (String(st.head).startsWith(b.head_sha)) return went(listed ? `failed: nothing was committed; listed: ${listed}` : 'none')
  const { c, why, loose } = await measure({ ...st, head: b.head_sha }, 'Build').catch(() => ({}))
  if (loose) return park(slug, why)  // its check may still run and write the record: neither head can be trusted to it
  if (c && c.ok === true && tok(c.head_sha)) {
    took(st, c), keepEdits(st, b)
    return Object.assign(st, { check: c, reviewDir: b.worktree || '', repaired: true, second: listed ? `repaired: ${listed}` : `none listed, but its commit ${short(c.head_sha)} was kept` })
  }
  went(`failed: re-check red: ${((c || {}).reasons || []).join('; ') || why || 'the check gave no result'}`)
  // the gate reads the head from the check's record: unless the check refused the new head unmeasured (it then names the old one), the old head is checked again
  return c && c.ok === false && c.head_sha === st.head ? st : (await check(st)) && st
}
// Readers before a card's first review: each entry is a reader's findings, or null for one with no usable answer in time. They only feed the reviewer: called with agent(), not call(), so a bad one counts as no failure.
const reviewed = new Set()  // cards this run has had a review of
const oneLine = (s, max) => [...String(s ?? '').replace(/[\s\p{C}]+/gu, ' ').replace(/close\.py check result/gi, 'the check result').trim()].slice(0, max).join('')
// One scratch folder for each reader and the reviewer, none inside another: with no folder named they guess one the guard refuses.
const tempDir = (slug, who) => {
  const dir = `${sync.scratch || 'C:/pt'}/${slug}-${who}`
  return `Your temp directory is ${dir}: make it with \`mkdir -p\`, write that path out in full in every command (the guard refuses /tmp and any path held in a variable), and delete it with \`rm -rf ${dir}\` before you reply.`
}
async function readFirst(st) {
  const slug = st.card.slug, dir = String(st.reviewDir ?? st.worktree ?? '').replace(/\\/g, '/')
  if (!(sync.readers > 0) || st.check.tests_only === true || st.rounds || st.review || st.findings || st.rebased || st.resolved || st.pinned || reviewed.has(slug)) return []
  const b = await run(`${KIT}/run_loop.py --brake .`, `readers brake ${slug}`).catch(() => null)
  if (!b || b.go !== true || /a fix round needs/.test(b.note) || summary.stopped) return []  // no readable go: no readers either
  const back = QUESTIONS.slice(0, sync.readers).map(() => null)
  const asked = back.map(async (_, i) => {
    try {
      const r = await agent([`You are reader ${i + 1} for card ${slug} in the repo ${REPO}.`, cardText(st.card), `base: ${st.base}\nhead: ${st.head}`,
        dir ? `head folder (its HEAD is the head commit; read and run here): ${dir}` : 'head folder: none; export head into a new folder under your temp directory, as your instructions say for base',
        tempDir(slug, `reader-${i + 1}`),
        `Your one question: ${QUESTIONS[i]}`,
        'Reply with at most five findings, each in one line form `file:line | one sentence | the evidence of its run` (the fields where, what and evidence).'].join('\n'),
      { agentType: 'reader', model: 'haiku', effort: 'medium', schema: READ, label: `reader ${i + 1} ${slug}`, phase: 'Build' })
      if (r.findings.every(f => ['where', 'what', 'evidence'].every(k => typeof f[k] === 'string')))
        back[i] = r.findings.slice(0, 5).map(f => ({ where: oneLine(f.where, 200) || '-', what: oneLine(f.what, 200), evidence: oneLine(f.evidence, 200) }))
    } catch { /* dropped: the ledger says no answer */ }
  })
  await Promise.race([Promise.all(asked), run(`${KIT}/board.py queue --max 0 --wait ${WAIT}`, `readers wait ${slug}`).catch(() => null)])
  return [...back]  // a later answer changes nothing
}
const readerLabel = (i, j) => `reader ${i + 1}.${j + 1}`  // reader, then place in that reader's list
const readersBlock = read => `What cheap readers found before you: these are inputs to run, not verdicts. Do your own review first. Then reproduce each with a probe and rate it by your own rating rule; a finding you do not reproduce is not a finding. When a finding of yours reproduces one or more of these, list their labels in its \`confirms\` field, for example ["reader 1.2"].
${read.flatMap((fs, i) => (fs || []).map((f, j) => `${readerLabel(i, j)}: ${f.where} | ${f.what} | ${f.evidence}`)).join('\n')}`
// The ledger's `readers`: the counts, then readers with no answer, so the cut at 1500 characters never hides them; named: the kept blockers a reader had found
const readersLine = (read, kept) => {
  const all = read.flatMap((fs, i) => (fs || []).map((f, j) => ({ ...f, by: i + 1, label: readerLabel(i, j) })))
  const names = (k, f) => {  // the reviewer's finding k names the reader's finding f: by its label, or by its file:line
    const at = norm(oneLine(k.where, 200))
    return (Array.isArray(k.confirms) && k.confirms.includes(f.label)) || (/:\d/.test(at) && at === norm(f.where))
  }
  const hit = all.filter(f => kept.some(k => names(k, f))), blockers = kept.filter(k => k.severity === 'blocker')
  return [...(all.length ? [`count found=${all.length} kept=${hit.length} blockers=${blockers.length} named=${blockers.filter(k => all.some(f => names(k, f))).length}`] : []),
    ...read.flatMap((fs, i) => fs ? [] : [`${i + 1} no answer`]),
    ...all.map(f => `${f.by} ${f.where.replace(/\\/g, '/')} ${hit.includes(f) ? 'kept' : 'open'} ${oneLine(f.what, 100)}`)].join(' ; ')
}
// High tier: opus review that can send the card back once; every verdict is recorded, an accept for close.py merge, which refuses a high-tier card without one. Low tier: no review (v0.6.10, J-6: the sonnet shadow review blocked 0 of 134); its
// check and the gate are its proof. Findings under KEEP_SCORE are counted and dropped; an accept that lists a kept blocker is a fix; kept lows go to the summary's later list.
async function stageReview(st) {
  if (!st || summary.stopped) return st && backToReady(st.card.slug, 'run stopped before the review')
  if (st.tier !== 'high') return st
  for (;;) {
    const read = await readFirst(st)
    const rv = await call([`Review card ${st.card.slug} in the repo ${REPO}.`,
      `When you wrote a failing test that proves a blocker, copy its text into that finding's \`probe\` field (at most ${PROBE_MAX} characters) before you delete your own probe file.`,
      st.findings ? `Prior findings (a fix round answered them; check each one is fixed): ${st.findings}` : '',
      (st.probes || []).length ? `The fix round was told to add each failing test below to the suite; check that it is now in the suite as a real test:\n${probeText(st.probes)}` : '', cardText(st.card), `base: ${st.base}\nhead: ${st.head}`,
      (st.reviewDir ?? st.worktree) ? `head folder (its HEAD is the head commit; read and run tests here): ${String(st.reviewDir ?? st.worktree).replace(/\\/g, '/')}` : '',
      tempDir(st.card.slug, 'review'),
      (st.check.outside_risk_paths || []).length ? `Files the diff changes outside its risk_paths; judge each one, keep or send back: ${st.check.outside_risk_paths.join(', ')}` : '',
      (st.check.tests_weakened || []).length ? `Existing tests the diff switches off or leaves with fewer assertions; judge each entry against the card's property: ${st.check.tests_weakened.join('; ')}` : '',
      (st.edits || []).length ? `Outside edits the builder names, each with the sentence of the property it says requires it (a claim to check in PART E): ${st.edits.join(', ')}` : '',
      `close.py check result: ${JSON.stringify(st.check)}`, ...(read.some(fs => fs && fs.length) ? [readersBlock(read)] : [])].join('\n'), { agentType: 'reviewer', model: 'opus', effort: 'medium', schema: REVIEW,
      label: `review ${st.card.slug}`, phase: 'Build' })
    if (rv === null) return backToReady(st.card.slug, 'reviewer did not return (infrastructure failure)')
    const kept = rv.findings.filter(f => !Number.isInteger(f.score) || f.score >= KEEP_SCORE)
    reviewed.add(st.card.slug)
    if (read.length) st.readers = readersLine(read, kept)
    const blockers = kept.filter(f => f.severity === 'blocker'), mediums = kept.filter(f => f.severity === 'medium')
    st.probes = blockers.map(f => String(f.probe || '')).filter(p => p.trim())  // for the fix round and the review after it; an accept leaves none
    const verdict = rv.verdict === 'accept' && blockers.length ? 'fix' : rv.verdict  // otherwise as the reviewer gave it
    summary.later.push(...kept.filter(f => f.severity === 'low').map(f => `${st.card.slug}: ${f.what}`))
    // every finding goes to the ledger row, scored or not: score, severity, file:line, one line
    const lines = rv.findings.map(f => `${f.score ?? '?'} ${f.severity} ${f.where || '-'}: ${f.what}`)
    st.findings = [...(st.findings ? [st.findings] : []), ...lines].join(' ; ')
    given.set(st.card.slug, [...(given.get(st.card.slug) || []), ...lines])
    const text = fs => fs.map(f => `${f.severity}: ${f.where ? f.where + ' ' : ''}${f.what}`).join('; ')
    const found = text([...blockers, ...mediums]) || (verdict === 'fix' ? text(rv.findings) || rv.noticed : '')
    const line = `${verdict}, ${blockers.length} blocker, ${mediums.length} medium, ${rv.findings.length - kept.length} under ${KEEP_SCORE}; ${rv.noticed}`
    const recorded = label => run(`${KIT}/close.py review --slug ${st.card.slug} --head ${st.head} --verdict ${verdict} ` +
      `--blockers ${blockers.length} --mediums ${mediums.length} --model opus --tier ${st.tier} --round ${st.rounds}`, `${label} ${st.card.slug}`)
    // kit-review-verdicts-recorded: a fix or park is written down too (close.py verdicts counts them); one that is lost is logged and holds nothing up
    if (verdict !== 'accept') {
      const rec = await recorded('record verdict').catch(e => ({ error: String(e) }))
      if (!rec || rec.runner_error || rec.error) log(`review verdict not recorded: ${st.card.slug} ${verdict}`)
    }
    if (verdict === 'park') return park(st.card.slug, `reviewer: ${found || rv.noticed}`)
    if (verdict === 'accept') {
      const rec = await recorded('record review')
      if (!rec || rec.runner_error || rec.error) return backToReady(st.card.slug, 'the review record was not written')
      return { ...st, review: line }
    }
    if (!(await fix(st, found, st.probes)) || !(await check(st))) return null
  }
}
// A card that conflicts in a gate is not rebuilt: after the gate, close.py rebase replays it onto main once, it is checked again
// (and re-reviewed if high tier) and gated again in the same run. A rebase that fails is a real conflict (main changed the lines the
// card changed): since v0.6.4 (K14) it gets one resolver round first, and only when that fails too goes the old way: back to ready to rebuild on new main, or to needs_you the second time.
const conflictOut = (st, gate, why = '') => st.card.conflicts
  ? park(st.card.slug, `conflicts again in gate ${gate}${why}`, 'Gate')
  : backToReady(st.card.slug, `conflicts in gate ${gate}${why}; rebuild on new main`, 'Gate', { conflicts: 1 })

async function recover(st) {
  const slug = st.card.slug
  const r = summary.stopped ? null : await run(`${KIT}/close.py rebase --slug ${slug}`, `rebase ${slug}`, 'Gate')
  if (!r) return conflictOut(st, st.conflictGate).then(() => null)
  if (!r.ok || !tok(r.base_sha) || !tok(r.head_sha)) return resolve(st)
  Object.assign(st, { base: r.base_sha, head: r.head_sha, rebased: 1, reviewDir: '' })  // the pre-rebase folder is stale: claim none
  if (!(await move(slug, 'checking', `rebased onto main ${short(r.base_sha)} after a conflict in gate ${st.conflictGate}`,
    { base_sha: r.base_sha, rebased: true }, 'Gate')) || !(await check(st, 'Gate'))) return null
  return st.tier === 'high' && !st.check.review_kept ? stageReview(st) : st  // a kept review stands
}
// The resolver round (K14): a builder merges main into card/<slug> in its own worktree, settles each conflict so the card's change
// and main's both hold, runs done_when and moves the branch from the checked head; the merge commit is checked again (reviewed again
// if high tier) and gated again. One round per card and run; a resolver that is blocked, returns nothing or names no commit sends the card the old way, with the reason in the note.
async function resolve(st) {
  const slug = st.card.slug
  if (summary.stopped || st.resolved) return conflictOut(st, st.conflictGate).then(() => null)
  Object.assign(st, { resolved: 1, launches: st.launches + 1 })  // an agent launched: not a first pass any more
  if (!(await move(slug, 'building', `resolver round: card/${slug} does not rebase onto main after a conflict in gate ${st.conflictGate}`, { launches: st.launches }, 'Gate'))) return null
  const [b, threw] = await attempt(`resolve ${slug}`, 'Gate', [`Resolve a conflict for card ${slug} in the repo ${REPO}. Your folder is a fresh worktree of main.`,
    cardText(st.card), `The card's branch card/${slug} is at ${st.head} and no longer rebases onto main: main changed lines the card changed.`,
    `Run \`git merge --no-edit card/${slug}\` and settle every conflict so that the card's change and main's change both hold`,
    '(read `git log -p -3 -- <file>` on main for each file in conflict to see what main meant); then commit the merge.',
    'If the two changes cannot both hold, stop and report it as blocked, saying which lines.',
    'Then run done_when and the test files of every file you touched; fix the card\'s own change where main\'s change calls for it.',
    KIT_MOVES(slug), 'Reply with base_sha: the main commit you',
    'merged into, head_sha: the merge commit, and "worktree": the output of `git rev-parse --show-toplevel`.'].join('\n'))
  // an infrastructure failure is not a conflict: the card keeps its one rebuild; a launch that never started is given back
  if (!b) return backToReady(slug, `resolver did not ${threw ? 'start' : 'return'} (infrastructure failure); rebuild on new main`, 'Gate', threw ? { launches: st.launches - 1 } : {})
  const why = b.blocked ? `resolver: ${whyBlocked(b)}` : !(tok(b.base_sha) && tok(b.head_sha)) ? 'the resolver named no base or head commit' : ''
  if (why) return conflictOut(st, st.conflictGate, `; ${why}`).then(() => null)
  Object.assign(st, { base: b.base_sha, head: b.head_sha, reviewDir: b.worktree || '' })
  keepEdits(st, b)
  if (!(await move(slug, 'checking', `main ${short(b.base_sha)} merged into card/${slug} by the resolver after a conflict in gate ${st.conflictGate}`,
    { base_sha: b.base_sha, resolved: true }, 'Gate')) || !(await check(st, 'Gate'))) return null
  return st.tier === 'high' ? stageReview(st) : st  // a merge commit is new work: a high-tier card is reviewed again
}

// The pin round (K14): a red gate whose every failing test is one of forge.toml's pin_tests (tests that pin counts, manifests or
// allow-lists the card's data changed; gate.py says so with pin_only) gets one builder round on the card branch that brings the pins to
// the card's values and names each in the commit body; product code stays. The new head is checked and gated again. A second pin red, a high-tier card and anything else red park as before.
async function repin(st) {
  const slug = st.card.slug
  const pin = st.pinOnly !== false, kind = pin ? 'pin' : 'gate fix'  // v0.6.25 (R1a): a gate red on tests the card broke gets one gate fix round, as pins get a pin round
  if (summary.stopped) return backToReady(slug, `run stopped before the ${kind} round`, 'Gate')
  if (await late(slug, st.pinIds.join(', '), 'Gate')) return null
  Object.assign(st, { pinned: 1, rounds: st.rounds + 1, launches: st.launches + 1 })
  if (!(await move(slug, 'building', `${kind} round: gate ${st.pinGate} red ${pin ? 'only on pins' : 'on tests the card broke'}: ${st.pinIds.slice(0, 3).join(', ')}`,
    { launches: st.launches, pinned: true }, 'Gate'))) return null
  const b = await builder([`${pin ? 'Pin' : 'Gate fix'} round for card ${slug} in the repo ${REPO}. Your folder is a fresh worktree of main.`,
    cardText(st.card), ...onBranch(slug, st.head), `The card was built on base ${st.base}.`,
    ...(pin ? [`Gate ${st.pinGate} is red only on tests that pin data the card changed (counts, manifests, allow-lists):\n${st.pinIds.join('\n')}`,
      'Bring each pin to the value the card produces and change nothing else: no product code. If a failing test is not a pin of',
      'data the card changed, stop and report it as blocked, naming the test. The commit body names every pin: `pin: <file>: <old> -> <new>`.']
    : [`Gate ${st.pinGate} is red on tests that pass on main without this card:\n${st.pinIds.join('\n')}`, 'Fix the card so they pass and change nothing else. Do not loosen, skip or delete a test; if one pins what the card changes on purpose, change that line and say so in the commit body.']),
    KIT_MOVES(slug), 'Then run the tests above and done_when.', pin || !sync.tripwires ? '' : TRIPWIRES,  // v0.6.44 review: a gate fix round too, never a pin round
    `Reply with base_sha ${st.base} (the card's base), and "worktree": the output of \`git rev-parse --show-toplevel\`.`],
  slug, `${pin ? 'pin' : 'gate fix'} ${slug}`, st.launches - 1, 'Gate')
  if (!b || !tok(b.head_sha)) return b ? park(slug, `the ${kind} round named no commit`, 'Gate') : null
  Object.assign(st, { head: b.head_sha, reviewDir: b.worktree || st.reviewDir })
  keepEdits(st, b)
  return (await check(st, 'Gate')) ? st.tier === 'high' ? stageReview(st) : st : null
}

// The one barrier: the accepted cards gate together; close.py merge moves main to the tested commit. A gate
// that outlives the polls parks its cards; one that errors, a refused merge and main moving twice send them back to checking (v0.6.43, toCheck).
// Cards that conflicted or failed only pins come back through recover/repin and gate again, once (`again`). v0.6.10 (row 9): the
// round runs off the gate chain and its card rejoins the chain through gateLater, so no later gate waits for a round's builder.
const rounds = new Set()  // rebase, resolver and pin rounds in progress
let roundTail = Promise.resolve()  // one round at a time, as on the chain: at most one round builder beside the K slots
function offChain(st, round) {
  Object.assign(st, { again: true, round: true })
  const mine = roundTail.then(() => round(st))
  roundTail = mine.catch(() => {})
  const p = mine.then(r => r && gateLater(r), () => settled(st.card.slug) || backToReady(st.card.slug, 'a gate round threw; rebuild', 'Gate', st.conflictGate ? { conflicts: 1 } : {}))
    .catch(() => { /* the next run's board sync recovers it */ }).finally(() => { st.round = false; rounds.delete(p) })
  rounds.add(p)
}
async function gateBatch(cards, adopted) {  // adopted: a gate an earlier run started for these cards; its outcome is applied as if this run had
  const conflicted = [], pinnable = []
  await gateOnce(cards, conflicted, pinnable, adopted)
  const round = async (st, fn) => await hasText(st.card) ? offChain(st, fn) : stay(st.card.slug, `gate ${st.conflictGate || st.pinGate} named it, but its text did not come through`)
  for (const st of conflicted) if (st.again) await conflictOut(st, st.conflictGate); else await round(st, recover)
  for (const st of pinnable) await round(st, repin)
}
// v0.6.46: board sync sends an adopted card, and a regate past the answer's budget, without its text: asked for here, before a round that may start a builder or a reviewer.
async function hasText(card) {
  for (let i = 0; i < 3 && !whole(card); i++) {
    const r = await run(`${KIT}/board.py show ${card.slug}`, `text ${card.slug}`, 'Gate').catch(() => null)
    if (r && r.slug === card.slug && whole(r)) Object.assign(card, r)
  }
  return whole(card)
}

// kit-gate-start-no-prose-argv (12-27: findings that quoted `rm -rf .git` made a hook refuse their own card's gate): prose never stands on the start's command line. A script here writes no file, so gate.py text keeps each
// one under .claude/forge, sent as the hex of its UTF-8 bytes, in which no hook finds a word; its name carries the line's fnv, so a copy the runner changed is refused and sent again. The start names the files.
const TEXTS = { review: 240, findings: 3000, readers: 1500, second_pass: 1500 }  // the caps, `slug.key=` included
const hex = s => encodeURIComponent(s).replace(/%(..)|(.)/g, (_, h, c) => h || c.charCodeAt(0).toString(16)).toLowerCase()
async function gateField(slug, key, value) {  // the start's argument for one run field; '' when its text could not be kept
  const line = q(`${slug}.${key}=${value}`, TEXTS[key] || 240).slice(1, -1).replace(/\p{Cs}/gu, '')
  if (!TEXTS[key] && /^[\p{L}\p{N}_.:\/@+=-]+$/u.test(line)) return ` --set "${line}"`  // a number, true or false, a path with no space in it
  const name = `${slug}.${key}.${fnv(line)}`
  for (let i = 0; i < 3; i++) {
    const r = await run(`${KIT}/gate.py text ${name} ${hex(line)}`, `gate text ${slug}.${key}`, 'Gate').catch(() => null)
    if (r && r.text === name) return ` --text ${name}`
  }
  log(`${slug}: its ${key} could not be kept for the ledger; its gate starts without it`)
  return ''
}

const ENDED = ['green', 'red', 'empty', 'error', 'lost']  // gate.py's own words for a gate that is over; lost: its process died without a result
async function gateOnce(cards, conflicted, pinnable, adopted) {
  let slugs = cards.map(st => st.card.slug)
  // gate.py start moves each card to gate with the run fields its ledger line needs (first try; a regate keeps them)
  const fields = adopted ? [] : await Promise.all(cards.flatMap(st => Object.entries({ rounds: st.rounds, launches: st.launches,
    first_pass: st.rounds === 0 && st.launches === 1 && !st.repaired, review: st.review, findings: st.findings, readers: st.readers, second_pass: st.second,
    worktree: st.worktree && String(st.worktree).replace(/\\/g, '/') })
    .filter(([, v]) => v !== undefined && v !== null && v !== '').map(([k, v]) => gateField(st.card.slug, k, v))))
  const each = async (list, fn, why) => { for (const s of list) await fn(s, why, 'Gate') }
  let last  // the gate of the first try
  for (let tries = 0; slugs.length && tries < 2; tries++) {
    // start --wait is the first poll: the gate id and, when it finishes in time, its result in one call
    let g = adopted && !tries ? { gate: adopted, status: 'running' } : await run(`${KIT}/gate.py start --slugs ${slugs.join(' ')}${tries ? '' : fields.join('')} --wait`, 'gate', 'Gate').catch(() => null)
    if (!g || g.runner_error) {  // the start's answer was lost, the gate may run: its card names it
      const w = await run(`${KIT}/gate.py wait ${slugs[0]} --max 540`, 'gate wait 1', 'Gate').catch(() => null)
      if (!w || w.runner_error) return each(slugs, stay, `gate start and wait gave no answer: ${JSON.stringify(w || g).slice(0, 160)}`)
      if (w.gate !== last) g = w  // the first try's gate is never read again as the second's
    }
    const busy = /still running|took the lock/.test(String((g || {}).error))  // v0.6.46: another gate runs, which says nothing about these cards: they stay checked for the next sync, never a rebuild
    if (!g || !g.gate) return each(slugs, busy ? toCheck : backToReady, `gate did not start: ${JSON.stringify(g).slice(0, 120)}`)
    let res = g, polls = 1
    last = g.gate
    // only gate.py's word ends the wait: an answer an agent lost (12-17: g20261217-044014-118d was green, its card went back) is asked for again
    for (; polls < WAITS && !ENDED.includes(res.status); polls++)
      res = await run(`${KIT}/gate.py wait ${g.gate} --max 540`, `gate wait ${polls + 1}`, 'Gate')  // v0.6.18: wait only reads, so an agent that threw (11-26) is one more poll
        .catch(() => null) || { status: 'unanswered' }  // v0.6.46: an agent that returned nothing decides nothing either
    if (!['green', 'red', 'empty'].includes(res.status)) return res.status === 'running'
      ? each(slugs, park, `gate ${g.gate} still running after ${polls} waits; see .claude/forge/gates/${g.gate}`)
      : each(slugs, ENDED.includes(res.status) ? toCheck : stay, `gate ${g.gate} ${res.status || 'unreadable'}: ${String(res.error || res.runner_error || '').slice(0, 160)}`)
    const ours = s => slugs.includes(s)  // an adopted gate may hold cards that are settled already
    const included = (res.included || []).map(c => c.slug).filter(ours), culprits = (res.culprits || []).filter(ours), failed = (res.failed_ids || []).slice(0, 3).join(', ')
    summary.gates.push({ gate: g.gate, status: res.status, included, conflicts: res.conflicts, failed_ids: res.failed_ids, culprits,
      flaky: res.flaky || [], quarantined: res.quarantined || [], pre_existing: res.named_pre_existing, duration_s: res.duration_s })
    await each((res.unchecked || []).filter(ours), park, `gate ${g.gate} found no passing close.py check for its head`)
    for (const st of cards.filter(x => (res.conflicts || []).includes(x.card.slug))) conflicted.push(Object.assign(st, { conflictGate: g.gate }))  // handled after this gate
    if (res.status === 'green' && included.length) {
      const m = await run(`${KIT}/close.py land --slug ${included[0]} --gate ${g.gate}`, `land ${included[0]}`, 'Gate')
      if (m && m.merged) return void summary.done.push(...included)
      if (!(m && m.regate)) return each(included, toCheck, `merge refused: ${m ? m.reason || m.runner_error : 'no reply'}`)
      slugs = included  // main moved during the gate: gate again
      continue
    }
    // a culprit's first red gets one round after this gate (v0.6.25, R1a): a pin round when red only on pins (low tier), else a gate fix round; the rest park
    const toPin = cards.filter(st => culprits.includes(st.card.slug) && !st.pinned && (res.pin_only !== true || st.tier !== 'high'))
    for (const st of toPin) pinnable.push(Object.assign(st, { pinGate: g.gate, pinOnly: res.pin_only === true, pinIds: ((res.culprit_failed || {})[st.card.slug] || res.failed_ids || []).slice(0, 12) }))
    await each(culprits.filter(s => !toPin.some(st => st.card.slug === s)), park, `breaks ${failed} in gate ${g.gate}`)
    slugs = included.filter(s => !culprits.includes(s))
    if (tries === 1 || !(res.culprits || []).length) return each(slugs, park, `gate ${g.gate} ${res.status}: ${failed}`)  // a culprit the driver pulled still clears the others
  }
  await each(slugs, toCheck, 'main kept moving during the gate')
}

phase('Plan')
// board.py plan = sync + the brake that gates the work an earlier run left (regate, adopt); it is asked for no card: `ask` below picks and starts every batch
const sync = await run(`${KIT}/board.py plan --max 0`, 'plan', 'Plan')
if (!sync || sync.runner_error || sync.error) return { ...summary, stopped: 'board plan failed', detail: sync }
if (!REPO || norm(sync.toplevel) !== norm(REPO)) {
  return { ...summary, stopped: `wrong repo: this session is in ${sync.toplevel}, args.repo is ${REPO || 'missing'}` }
}
needsYou = sync.needs_you || 0
const WAITS = Number.isInteger(sync.suite_waits) && sync.suite_waits > 15 ? sync.suite_waits : 15  // waits of 540 s for one check or gate: board.py plan counts them from suite_timeout_min
const taken = [], accepted = new Set()  // taken: every launch; accepted: this run's cards accepted (then merged or not)
// kit-ram-hold-new-starts (decision 5, 12-22): MAX counts accepted cards and those in flight, not parks; launches stop at 2 x MAX so a run whose every card parks still ends
const room = () => Math.min(K - flight.size, MAX - new Set([...flight.keys(), ...accepted]).size, 2 * MAX - taken.length)
// v0.6.3 (K13): a rolling builder pool. At most K cards are between their start on the board and accepted, parked or returned; the moment
// one ends, the free slot starts the next eligible card, so no card waits for another card's build, check or review. Since v0.6.1
// the gates are a chain, one at a time: a gate takes up to three cards accepted since the previous gate started (v0.6.15). gateWatch holds the gate
// batches that have not ended: the loop wakes on one. board.py queue withholds a card whose risk_paths overlap a card in building, checking or gate.
const flight = new Map()   // slug -> promise that settles when the card has ended (accepted, parked or returned)
const gateWatch = new Set(), toGate = []  // gate batches that have not ended; accepted cards whose gate has not started
let gates = Promise.resolve()
const GATE_MAX = 3  // gate.py MAX_CARDS: a batch holds 1 to 3 cards (v0.6.15, M-14: a batch of 4 threw at 11-25)
const gateLater = st => {
  phase('Gate'); toGate.push(st)
  if (toGate.length === 1) queueGate()  // more than one: a gate is already queued behind the running gate and this card rides with it
}
// kit-gate-batch-wait (12-22: 61 of 84 pf gates carried one card): while another card is in flight, a batch waits for up to GATE_MAX cards, at most two naps of WAIT s (18 min). Each nap asks the brake before it waits: a no (time_stop) or a bad reply gates now
const gather = async (naps = 0, nap = null, stop = false) => { while (!stop && naps < 2 && toGate.length < GATE_MAX && !summary.stopped && [...flight.keys()].some(s => !toGate.some(st => st.card.slug === s))) {
  nap = nap || run(`${KIT}/board.py queue --max 0 --wait ${WAIT} --brake`, 'batch wait', 'Gate').catch(threw).then(r => { nap = null, naps++, stop = bad(r) || (r.brake || {}).go !== true })
  await Promise.race([nap, ...flight.values()]) } }
const queueGate = (adopted, held) => {  // adopted: the gate board sync listed, with its cards (held); a stop or a throw leaves them in gate for the next run's sync
  const p = gates = gates.then(async () => {
    if (!held) await gather()
    const accepted = held || toGate.splice(0, GATE_MAX)  // up to three accepted until this gate starts
    if (!held && toGate.length) queueGate()  // the rest ride the next gate in the chain
    try {
      if (summary.stopped && held) return
      if (summary.stopped) for (const s of accepted) await toCheck(s.card.slug, 'run stopped before the gate')  // v0.6.46: checked work; the next sync gates it
      else await gateBatch(accepted, adopted)
    } catch (e) {
      summary.stopped = summary.stopped || `gate stage threw: ${String(e).slice(0, 160)}`
      // a card the chain did not finish (landed, parked or returned) goes back to ready, never left in gate; one that conflicted keeps
      // its flag, so its rebuild reads its earlier diff. A card that landed and then threw goes back to ready too: the next run's board sync finds it in the ledger and marks it done.
      for (const st of accepted) {
        const s = st.card.slug
        if (settled(s) || st.round || held) continue  // a card in a round off the chain is the round's
        try {
          await backToReady(s, 'the gate stage threw; rebuild', 'Gate', st.conflictGate ? { conflicts: 1 } : {})
        } catch { /* the next run's board sync recovers it */ }
      }
    }
  })
  gateWatch.add(p)
  p.then(() => gateWatch.delete(p))  // cards left gate (done, parked or returned): the next ask sees their risk_paths free
}

const stageCheck = async st => st && (summary.stopped ? backToReady(st.card.slug, 'run stopped before the check')
  : (await check(st)) && st)
const settled = s => summary.done.includes(s) || Object.hasOwn(summary.parked, s) || Object.hasOwn(summary.returned, s)
const startCard = c => {
  given.delete(c.slug)  // a new launch
  // one card's pipeline; its end frees the slot, and an accepted card joins the gate chain. A stage that threw drops the card to null with no park or return recorded: it goes back to ready, never left in building or checking.
  const ended = pipeline([c], stageBuild, stageCheck, ...(sync.second_pass === true ? [stageSecond] : []), stageReview).then(async ([st]) => {
    if (st) accepted.add(c.slug), gateLater(st)  // still holds its risk_paths in gate: nothing that waits on it can start yet
    else if (!settled(c.slug)) {
      try { await backToReady(c.slug, 'a stage threw; rebuild') } catch { /* the next run's board sync recovers it */ }
    }
  }).catch(() => { /* never reject: the race and the finally wait on this */ }).finally(() => flight.delete(c.slug))
  flight.set(c.slug, ended)
}
// v0.6.9: cards a dead run left checked but not gated stay in checking (board sync says which): the first gate takes them, no rebuild; with the brake on they wait for the next run
// v0.6.43 (kit-b5-live-gate): one whose gate finished green after its run ended lands that gate first, on the gate chain. Its move to gate stamps land_tried but not the head's regate
// (only a gate that starts uses it up), so when main has moved since it is gated again only if that head had no regate before; refused, or regated before, it goes back to checking.
const landOld = st => {
  const s = st.card.slug, g = st.card.land_gate
  const p = gates = gates.then(async () => {
    const at = await moveFree(s, 'gate', `landing its green gate ${g}`, { land_tried: g }, 'Gate')
    if (onHold(at)) return void (summary.returned[s] = `on hold (${at.status}): its green gate ${g} is not landed`)
    const m = at && await run(`${KIT}/close.py land --slug ${s} --gate ${g}`, `land ${s}`, 'Gate')
    if (m && m.merged) summary.done.push(s)
    else if (m && m.regate && !st.card.regated) gateLater(st)
    else await toCheck(s, `merge refused: ${m ? m.reason || m.runner_error : 'no reply'}`)
  }).catch(() => toCheck(s, `landing its green gate ${g} threw`)).catch(() => { /* the next run's board sync recovers it */ })  // v0.6.43: left in gate (land_tried), sync rebuilt it
  gateWatch.add(p)
  p.then(() => gateWatch.delete(p))
}
const asLeft = c => ({ card: c, rounds: c.rounds || 0, launches: c.launches || 1, tier: c.tier || 'low', review: c.review, findings: c.findings, worktree: c.worktree, base: c.base_sha, head: c.head_sha, pinned: c.pinned && c.rounds > 0 })  // a rebuild starts at 0 rounds: an older build's pinned does not count
if (sync.brake && sync.brake.go) {
  const left = sync.regate || []
  for (const c of left.filter(c => tok(c.land_gate))) landOld(asLeft(c))
  for (const a of (sync.adopt || []).filter(a => tok(a.gate))) queueGate(a.gate, a.cards.map(asLeft))  // before any gate of this run's own
  for (const c of left.filter(c => !tok(c.land_gate))) gateLater(asLeft(c))
}
const drain = async () => { while (rounds.size || gateWatch.size) await Promise.allSettled([...rounds, ...gateWatch]) }  // a round's card rejoins the chain: until both are empty
const WAIT = 540  // seconds board.py queue may wait for a card to become eligible: inside the runner's 10-minute tool limit
const threw = e => ({ error: String(e).slice(0, 160) })  // a runner that threw is a failed answer
const holds = r => (r.queue || []).length > 0 || Object.keys(r.started || {}).length > 0
// `again`: the second send of an ask, which the board may answer from the cards it started for that token: only that answer has cards and no brake
const bad = (r, again) => !r || r.runner_error || r.error || holds(r) && !(r.brake ? r.brake.go === true : again)
const refused = new Set()  // cards the board started and this run gave back: no later ask takes them
let halt = null   // why no card starts any more (the brake, a queue that failed twice); the cards in flight finish
let asks = 0
// One batch in one call: board.py queue --start picks for the free slots, asks the brake and, on its go, starts what it picked. A lost answer is asked for once more with the same token, which starts
// nothing twice; null when that is lost too (what the board had started, the next run's sync puts back). A card this run took is skipped; one that ended only until the driver moves it after this run's last move of it (once).
async function ask(wait) {
  const mine = new Set([...refused, ...flight.keys(), ...moving])
  const skip = new Set([...taken.map(s => settled(s) && stamp[s] && !mine.has(s) && !retaken.has(s) ? `${s}@${stamp[s]}` : s), ...mine])
  const max = room(), rest = `${skip.size ? ` --skip ${[...skip].join(' ')}` : ''} --start --token b${++asks}`
  const send = waits => run(`${KIT}/board.py queue --max ${max}${waits}${rest}`, 'queue', 'Plan').catch(threw)
  let r = await send(wait ? ` --wait ${wait}` : '')
  if (!bad(r, false)) return r
  log(`queue ask b${asks} failed, sent once more with its token: ${JSON.stringify(r).slice(0, 160)}`)
  r = await send('')
  if (!bad(r, true)) return r
  halt = `queue failed: ${JSON.stringify(r).slice(0, 160)}`
  return null
}
// Why a card the board started gets no builder here; '' when it gets one. A card taken before needs a move later than this run's last one, seen when the answer arrives.
const unfit = (slug, c) => !c ? 'it is missing from the queue' : !texted(c) ? 'goal, property or done_when missing' : !whole(c) ? "its text does not match the board's digest"
  : flight.has(slug) || moving.has(slug) || taken.includes(slug) && !(stamp[slug] && !retaken.has(slug) && String(c.moved || '') > stamp[slug]) ? 'this run has it in hand' : ''
async function giveBack({ slug, launches, why }) {  // v0.6.35 (11-27 pf-sb-rules-facts: the runner dropped texts from a 24,040-char answer, builders got "undefined")
  log(`${slug} refused: ${why} in the queue answer; it goes back to ready, no builder starts`)
  refused.add(slug), summary.refused = { ...summary.refused, [slug]: why }
  if (tok(slug)) await moveFree(slug, 'ready', `no builder started: ${why}`, { launches: launches > 0 ? launches - 1 : undefined }, 'Plan', UNBUILT).catch(() => null)  // lost: the next run's board sync recovers it
}

// v0.6.4 (K14): while a builder slot is free, fewer than MAX cards were taken and a card is in flight, the queue is asked with
// --wait: board.py queue answers as soon as a ready card is eligible (a card parked, returned, landed or put back to ready by the
// driver frees its risk_paths) or after WAIT seconds, and the loop asks again; so a card freed mid-run starts within the wait, not at
// the next run (v0.6.3 asked only when something ended inside the run: on 2026-10-26 two slots sat idle 20 minutes beside a card the
// driver had returned). With nothing in flight the ask does not wait: an empty queue ends the run, after a gate still running is let
// land. A queue that failed twice halts new starts and lets the cards in flight finish (stopping would send them back to ready with a launch spent). A loop that throws stops
// the run and still returns its summary; the finally awaits the cards in flight and the gates, so a gate that started is landed, not left holding its cards.
const open = () => !summary.stopped && !halt && room() > 0  // a card may start
let held = null, napping = null  // a RAM hold (run_loop's memory hold): no start until the brake says go; the cards in flight finish, the run goes on
const nap = () => napping = napping || run(`${KIT}/board.py queue --max 0 --wait ${WAIT}`, 'hold wait', 'Plan').catch(() => null).then(() => { napping = null })
try {
  for (let opening = true; ; opening = false) {
    let more = false  // this ask started a card: with a slot free the queue may hold another, even when every one of them went back or has ended
    if (open()) {
      let r = await ask(flight.size ? WAIT : 0)
      // what waits may be waiting on a gate in flight: with nothing building, let it land, then ask again
      if (r && !opening && !r.brake && !holds(r) && !flight.size && (gateWatch.size || rounds.size)) r = await drain().then(() => ask(0))
      if (r) {
        const waits = r.waits || {}
        for (const [slug, why] of Object.entries(waits)) if (summary.waits[slug] !== why) log(`${slug} waits${opening && !String(why).startsWith('byte budget') ? ' for a later run' : ''}: ${why}`)  // v0.6.11: a card over the byte budget starts at the next ask
        summary.waits = waits
        if (r.brake && r.brake.go !== true) {
          if (/^memory hold/.test(r.brake.note)) held || log(`${held = r.brake.note}; asked again as cards end`)
          else halt = r.brake.note || 'the brake said no'
        } else {
          held = null
          const all = Object.entries(r.started || {}).map(([slug, launches]) => ({ slug, launches, c: [].concat(r.queue || []).find(c => c && c.slug === slug) }))
          for (const s of all) s.why = unfit(s.slug, s.c)
          // the board sends queue and started in step: a queued card that `started` lacks was started too, and the relay lost it (its `launches` is the count before this start; a card never launched has none)
          for (const c of [].concat(r.queue || [])) if (c && tok(c.slug) && !all.some(s => s.slug === c.slug) && !flight.has(c.slug) && !moving.has(c.slug)) all.push({ slug: c.slug, c, why: 'it is missing from started', launches: (c.launches ?? (whole(c) ? 0 : NaN)) + 1 })
          const group = all.filter(s => !s.why).map(s => s.c), back = all.filter(s => s.why)
          more = group.length > 0 || back.some(s => !refused.has(s.slug))
          for (const c of group.filter(c => taken.includes(c.slug))) {  // relaunched by the driver: its earlier park or return no longer stands
            retaken.add(c.slug)
            delete summary.parked[c.slug]
            delete summary.returned[c.slug]
          }
          taken.push(...group.map(c => c.slug))
          for (const c of group) startCard(c)
          if (group.length) log(`start: ${group.map(c => c.slug).join(', ')}`)
          await Promise.all(back.map(giveBack))
        }
      }
    }
    const hold = held && open()
    if (!flight.size && !hold && !(more && open())) break  // nothing in flight, nothing startable: the run is over
    if (open() && !hold) continue  // a slot is still free: the next ask waits for a card to free up (the lookout), the cards in flight run meanwhile
    await Promise.race([...flight.values(), ...gateWatch, ...rounds, ...(hold ? [nap()] : [])])  // held: a card ending or a nap, then the ask again
  }
} catch (e) {
  summary.stopped = summary.stopped || `loop threw: ${String(e).slice(0, 160)}`
} finally {
  await Promise.allSettled([...flight.values()])  // every card in flight ends, then every outstanding round and gate
  await drain()
}
if (halt) summary.stopped = summary.stopped || halt

return { ...summary, taken, done_count: summary.done.length,
  parked_count: Object.keys(summary.parked).length, needs_you: needsYou }
