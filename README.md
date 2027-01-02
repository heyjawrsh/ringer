# Ringer

[![tests](https://github.com/NateBJones-Projects/ringer/actions/workflows/tests.yml/badge.svg)](https://github.com/NateBJones-Projects/ringer/actions/workflows/tests.yml)

![Ringer — she reviews; the wall works](docs/hero.png)

**Parallel AI-agent swarms that prove their work. Your expensive model plans and reviews; cheap workers do the typing.**

Frontier models are finally good enough to trust with real implementation — but their tokens are priced like senior-engineer hours, and most of a build is not senior-engineer work. It's scaffolding, migrations, test suites, batch transforms. Mechanical labor.

So split the roles. Your best model writes the specs and reviews the results. A swarm of cheap workers — Codex, Grok, anything with a CLI — does the implementation in parallel. Your premium budget stops scaling with lines of code written and starts scaling with decisions made.

One problem: parallel agents lie. "Done" doesn't mean working. Ringer doesn't take the worker's word for anything — it **executes your check command** against the artifact. Pass or fail is decided by running the code, not by reading the agent's summary. Honest rejections retry once with the failure context injected, and every attempt is logged so your setup gets measurably better over time.

And because a swarm you can't see is a swarm you don't trust: **Ringside**, a local web page every run opens automatically, showing every live swarm on your machine — who's running it, what each worker is doing, elapsed time, token burn — in real time, plus a versioned library of what past runs produced.

Ringside ships themes based on the MIT-licensed Solarized (Ethan Schoonover), Catppuccin, Tokyo Night, Nord, Dracula, One Dark, and Gruvbox community colour schemes.

## How it works

```
manifest.json ──▶ ringer.py ──▶ N parallel workers (codex exec, each in its own dir)
                      │                │
                      │                ▼
                      │         executed checks ── fail ──▶ retry once w/ failure context
                      │                │
                      ▼                ▼
              ~/.ringer/runs/    eval log (JSONL or Postgres)
                      │
                      ▼
              Ringside, in the browser (live, all swarms, all identities)
```

## Quickstart

Ringer runs on macOS and Linux (Windows via WSL) and needs Python 3.12+.

1. Install a worker CLI and sign in (Codex is the built-in default engine):

```bash
npm install -g @openai/codex   # or: brew install --cask codex
codex login                    # sign in with your ChatGPT plan
```

2. Get the repo:

```bash
git clone https://github.com/NateBJones-Projects/ringer && cd ringer
mkdir -p ~/.config/ringer && cp config.sample.toml ~/.config/ringer/config.toml   # optional — sane defaults without it
```

3. Teach your agent to route work through Ringer:

```bash
# optional but recommended: teach your agent to route work through ringer
./ringer.py install-agent
```

4. Run the demo:

```bash
./ringer.py demo                                      # 3 real workers, verified end to end
```

The demo spawns three Codex workers in parallel, verifies each artifact by executing it, and prints a verdict table — and Ringside, the live dashboard, opens in your browser on its own. If all three say PASS, that's the whole setup.

Run your own batch:

```bash
./ringer.py run swarm.json --max-parallel 4
```

```json
{
  "run_name": "my-batch",
  "workdir": "/tmp/my-batch",
  "max_parallel": 3,
  "tasks": [
    {
      "key": "alpha",
      "spec": "Create alpha.txt containing exactly one line: alpha ready\nEnd the file with exactly one newline. Do not add punctuation.",
      "check": "printf 'alpha ready\\n' | diff -u - alpha.txt || { echo 'FAIL: alpha.txt must contain exactly alpha ready followed by one newline'; exit 1; }",
      "expect_files": ["alpha.txt"]
    }
  ]
}
```

Each task gets its own directory, its own worker, its own log, and its own verdict. `check` is any shell command. Exit 0 is `PASS`; a nonzero exit with an intentional diagnostic is `FAIL`; a check that could not execute is `CRASHED`. Worker or check timeouts remain `TIMEOUT`, and worker startup/runtime errors remain `ERROR`.

> **Write checks that print why they fail.** A silent nonzero exit (the `git diff --quiet` style) is treated as a broken check: `CRASHED`, not retried, and excluded from model-routing pass/fail data. This is the same rule enforced by the no-worker gates and encouraged by lint. If the check ran and rejected the work, print why: `diff` beats `diff -q`; an assert with a message beats a bare test. That diagnostic makes the verdict `FAIL`, supplies the retry with actionable context, and keeps the rejection in the model's measured rate.

> **A check cannot demand evidence the spec never supplied.** Before failing a worker for missing evidence or input, re-read the task inputs. If the spec didn't provide a value, the check must not invent one and fail on its absence — an honest UNVERIFIABLE answer is not a failure. Reserve hard failure for what the spec actually asserted.

> **Executed checks catch laziness, not subtle wrongness.** A check that *runs* the artifact catches a plausible-but-wrong change far less often than it catches a missing one. Whenever a swarm touches a dogfood artifact (Ringer's own docs, config, or checks), add an "our own artifact passes our own validator" test so the checker exercises what it preaches. And keep orchestrator patch review mandatory regardless of PASS status — a green check is not proof of semantic correctness.

**Identity**: runs are stamped with an orchestrator identity (shown in Ringside and eval rows). Resolution order: `--identity` > `FLEET_IDENTITY`/`RINGER_IDENTITY` env > a `.fleet-agent` file found walking up from the working directory (drop one in a repo root to give that repo's swarms their own name) > `identity_default` in config > short hostname.

### Manifest fields

Manifest fields are strict: an unknown run-level or task-level field is an
error, so a misspelling cannot silently disable a feature. Keys beginning with
`x-` are reserved for your own annotations at either level and are preserved by
`rerun` (for example, `x-ticket` or `x-job-metadata`). Boolean fields must use
the JSON booleans `true` or `false`, not quoted strings.

| Field | What it does |
|---|---|
| `key` | Task name — becomes the working subdirectory and the label everywhere |
| `spec` | The prompt handed to the worker |
| `check` | Shell command run after the worker exits; exit 0 = PASS |
| `expect_files` | Files that must exist and be non-empty before the check runs |
| `known_bad` | Optional shell command that mutates the task's scratch dir into a known-bad state; used only by `--prove-fail`; absent means the task has no prove-fail coverage |
| `known_bad_cases` | Optional list of labelled mutations for `--prove-fail`. Each object requires a non-empty `command`, may set a `label` (default `case-N`), and may set an `expect` marker that must appear in the check's rejection output. Every case runs independently in fresh scratch state. When both forms are present, this list takes precedence and `known_bad` is reported as ignored |
| `known_good` | Optional shell command that fabricates a correct deliverable in the task's scratch dir; used only by `--prove-pass`; absent means the task has no prove-pass coverage |
| `engine` | Which configured engine runs this task (default `codex`) |
| `model` | Which model a harness engine runs for this task — fills the engine's `{model}` placeholder (e.g. `"openrouter/moonshotai/kimi-k2.7"`); empty uses the engine's `model_default` |
| `task_type` | Optional free-form string naming the kind of work this task is, so the model-performance log can slice pass rates by task shape rather than only by model. Suggested vocabulary: `code-feature`, `code-fix`, `code-review`, `test-hardening`, `docs`, `research`, `persona-review`, `copywriting`, `site-build`, `motion-design`, `image-gen`, `data-pipeline`, `format-conversion`, `probe`, `bakeoff`. Empty is allowed; the log just reports it under `(none)`. |
| `timeout_s` | Per-task kill timer (default 900). On expiry the worker's process group is signalled and the attempt is recorded with `worker_terminated=true` — read that, not the exit status, which a shell can report as `0` after its child was killed. Known and accepted: a group member that ignores SIGTERM may finish inside the 5s grace, so a timed-out worker can still write into its taskdir before it goes |
| `check_timeout_s` | Per-task kill timer for `check` (default 60) |
| `max_attempts` | How many times this task may run (default 2 — one try plus one retry after `FAIL` or `TIMEOUT`, with the check's failure output injected). `CRASHED` checks are not retried. Set `1` for a hard no-retry lane |
| `redact_spec` | Replace this task's spec with `[redacted request packet]` in the run state, the logged command line, and the eval row, for specs carrying sensitive material. The run state's structured attempt excerpts are redacted too. Captured worker output is never rewritten (invariant), so a worker that echoes its request still puts that text in `worker.log` |
| `engine_args` | Extra CLI flags for this task's worker, spliced in at the engine's `{engine_args}` placeholder — e.g. `["-c", "model_reasoning_effort=low"]` so the orchestrator picks reasoning depth per task |
| `verified` | One plain-English sentence saying what the check proves — shown on the results page next to "finished & checked" |
| `full_access` | Boolean. Worker runs unsandboxed — required for workers that spawn their own sub-workers; must also be enabled in config |
| `owns` | Per-task list of repo-relative paths or globs; after the worker exits and before the check runs, any changed path outside it is an ownership violation that fails the attempt — offending paths named in the failure output that reaches the retry prompt. Paths the foundation patch touched are excluded; tasks without `owns` are not checked (opt-in) |
| `protect_assertions` (run-level) | Opt-in list of repo-relative path globs whose existing files may not lose recognizable assertions. A removed assertion fails the attempt and is quoted with its file in the retry output. Files newly added by a lane are exempt |
| `worktrees` (run-level) | Boolean. Give each task an isolated git worktree of `repo` so parallel workers can't collide; setting it to `true` requires `repo` |
| `integration_check` (run-level) | Optional shell command run once after ALL tasks pass, against the combined result; nonzero fails the run |
| `integration_timeout_s` (run-level) | Kill timer for `integration_check` (default 600) |
| `pilot` (run-level) | Optional key of the one task to run first; the run pauses for review after it passes |
| `pilot_wait_s` (run-level) | How long the paused run waits for a decision (default 1800) |
| `foundation` (run-level) | Key of the one task that runs FIRST and alone while every other lane is held unspawned; on failure the run fails, on pass its diff is exported to `<workdir>/foundation.patch` and applied to every other lane's worktree before its worker starts (empty diff allowed). Requires worktrees; cannot combine with `pilot`; naming a missing task key is an error |
| `contracts` (run-level) | List of symbol names no lane may redefine — an added line defining one (`class`, `def`, `struct`, `enum`, `interface`, `type`, `typedef`, `protocol`, `func`, `fn`, `const`, `let`, `var`) fails that lane with the symbol, file, and line named. CSS custom properties count when the contract includes the leading dashes (`--accent`). The foundation task itself is exempt |
| `budget_wall_clock_s` (run-level) | Once the run has been going longer than this, no further task is started; tasks already running finish and are verified normally, and unstarted tasks are recorded as not started rather than failed |
| `failure_breaker` (run-level) | After this many consecutive failed attempts across the run, no further task is started — something systemic is wrong and grinding through the manifest wastes tokens; a passing attempt resets the count |
| `questions_file` (run-level) | Names a file (e.g. `questions.md`) a worker may write when it hits a judgment call it should not guess at; Ringer harvests it — it never blocks, never fails a task, and never changes a verdict |

> **Worktree footgun:** on PASS the task's worktree is removed — including anything written inside it. In worktrees mode, worker logs live outside task worktrees in `workdir/logs/`; have workers write deliverables outside the worktree too, or have your `check` copy artifacts out before it exits 0. Ringer now names the files it discards on a passing worktree, so you can declare them in `expect_files` next time — it does not change what is deleted.

> **Worktree pre-flight:** every worktrees run begins with a sweep over all lanes, before engines are even checked, so a blocked lane costs zero tokens. It prints a verification table — each lane marked fresh or stale, with the repo's base commit SHA. Failed tasks keep their worktrees for post-mortems, so stale lanes show up by design on re-runs. If any lane is stale the run aborts before anything spawns and prints the exact removal command per lane. Pass `--reset-worktrees` instead and it removes stale registered worktrees for you (`git worktree remove --force`, then a prune) and proceeds:

```
./ringer.py run swarm.json --reset-worktrees
```

`--reset-worktrees` lists the uncommitted or untracked paths inside each stale worktree before removing it, so you see what you are about to lose. A stale path that is NOT a registered worktree — a plain directory — is never auto-deleted, flag or no flag: move or delete it yourself. `--dry-run`, `--baseline`, and `--prove-fail` are unaffected.

Not sure what your tasks even are yet? [`docs/interview-prompt.md`](docs/interview-prompt.md) is a prompt you paste into any chatbot; it interviews you about the job and hands back a brief your orchestrating agent can turn into a manifest. Ready-made skeletons for the patterns that work live in [`templates/`](templates/).

## `ask` — one bounded question, one clean worker

Not every question deserves a manifest. When you want a read-only answer over
source you can already point at, `ask` selects the passages that match the
request, caps the packet, and runs a single worker on it:

```bash
./ringer.py ask "Why did the Wednesday release slip?" --source notes/status.md
./ringer.py ask "..." --source src/ --source docs/ --dry-run   # show the packet, spend nothing
```

Repeat `--source` for more files or directories. `--state` takes a small file
of settled decisions and is preferred over ordinary sources when the packet is
tight. `--max-packet-bytes` sets the budget (default 16,000). `--dry-run`
prints the selection report and stops before any model call. `--redact` keeps
the request out of the run state and eval row. The run appears on Ringside and
in the artifact library like any other.

If everything that matches is too big for the packet, `ask` says so — naming the
budget you'd need — and stops **before** calling a model. It never sends an
empty packet. A source small enough to fit whole is included whole, whether or
not it looks relevant, so pointing `ask` at unrelated material still costs one
call: the packet is only as good as the sources you name.

Directory scans stay inside the tree you named. A symlink pointing out of it, or
one resolving to a sensitive filename, is skipped and reported. A file you name
explicitly is always read — naming it is consent.

> `ask` verifies only that an answer was produced and is non-empty. There is
> nothing to execute against free-form prose, so this is the one lane in Ringer
> where the check does not prove the result is right. Read the answer. Anything
> whose output a check could actually execute belongs in a manifest.

## Lint

Lint checks a manifest for the mistakes that make swarms hard to trust: checks that cannot fail, silent checks, worktree deliverables that disappear, worker commits that die with deleted worktrees, serial fan-out, write collisions, and underspecified specs.

```bash
./ringer.py lint templates/review-swarm/manifest.json
lint: clean (1 tasks)
```

Lint now also reports:

- a task with non-empty `owns` whose spec explicitly tells the worker to write a conventional task-relative path such as `./notes.md` that its ownership patterns do not cover; the configured run-level `questions_file` remains exempt, exactly as it is during runtime enforcement
- a check that greps for a bare literal with no word boundary or anchor, because `grep todo` matches `mastodon` — use `grep -w` or anchor the pattern
- a check or spec containing a command that steals window focus (`open`, `xdg-open`, `osascript ... activate`, `screencapture`, a simulator launch) — use a headless probe and write evidence to a file
- in worktrees mode, an `expect_files` deliverable under a path ignored by the repo's .gitignore, because `git add -A` cannot stage ignored files, so the patch export silently omits it and the worktree is then deleted — have the check copy the artifact outside the worktree and verify the copy
- an authored task that declares neither `known_bad` nor a non-empty `known_bad_cases`, or declares no `known_good`, because that task cannot be covered by `run --prove-fail` or `run --prove-pass` respectively — these are nudges to make missing proof coverage visible, not runtime refusals. Ringer's uninstantiated template skeletons defer the `known_good` nudge until copied and filled in, because a truthful passing fixture depends on the resolved placeholders.
- a non-failing nudge when a scalar `known_bad` accompanies a check that looks like several chained assertions; use `known_bad_cases` to exercise those assertions independently. This advice is printed by lint but does not change lint's exit status.

`run` and `demo` also print any lint findings as non-blocking warnings after the manifest loads. They teach at the moment of use; they do not stop a run.

A check that cannot fail is trusting the worker with extra steps.

`scripts/check_helpers.py` is a standard-library-only module that check scripts import (by putting the scripts directory on sys.path) to stop re-hand-rolling fragile assertions. It offers normalize, assert_section, assert_contains, assert_runs, assert_json_valid and fail. Its house rule is tolerant on format, strict on substance: section matching ignores case, markdown decoration and non-breaking spaces, while every failure prints exactly what broke — because a check's failure text is injected into the worker's retry prompt.

Two more helpers exist for checks that read free-form model prose, the hardest deliverable to verify mechanically:

- `assert_labeled_blocks(text, labels, values=...)` counts parallel `Label:` blocks and returns how many, so three `Finding:` lines must carry three of every other label. It reads a label written plain, as a heading, bulleted, numbered, bolded or quoted — via the `LABEL_PREFIX` pattern, which exists because a check that accepts `Finding:` but not `### Finding:` will one day reject an honest report for choosing the other dress, and you will pay for that in worker attempts.
- `assert_verbatim_quotes(text, source_text)` is the anti-hallucination gate: every quoted span of evidence must actually appear in the document under review, whitespace- and case-normalized, with an ellipsis inside a quote matched piecewise. A model invents a plausible quotation far more easily than one that survives a verbatim lookup. Spans that match nothing are returned rather than rejected, since reports also quote proposed fixes and new code.

```python
import sys
sys.path.insert(0, 'scripts')
from check_helpers import assert_section

assert_section('python3 --version', '3.12')
```

### Preflight: gate the whole manifest

Run the complete no-worker gate with one command before spending worker attempts:

```bash
./ringer.py preflight swarm.json
```

`preflight` names and runs `lint`, `baseline`, `prove-fail`, and `prove-pass`, in that order. It prints one per-task coverage matrix before the stages. The matrix marks prove-fail coverage (`known_bad` or a non-empty `known_bad_cases`), prove-pass coverage (`known_good`), explicit `GAP` cells, and whether each task is fully gated. A failing stage stops the sequence, exits nonzero, names that stage, and prints a concrete repair. A successful verdict prints the exact `./ringer.py run ...` command to use next. The individual `lint` and `run --baseline`/`--prove-fail`/`--prove-pass` commands remain available and their flags remain mutually exclusive.

After all four stages pass, Ringer writes a content-hash receipt below the configured `state_dir`. A byte-for-byte manifest edit invalidates that receipt. `run` reports one of three states—preflighted at the current content, preflighted at a different version, or never preflighted—but this is a notice, not a gate, so existing workflows without receipts continue to run.

The receipt has a deliberately narrow guarantee: it attests only to the manifest content. It does **not** attest to external scripts invoked by checks. If a manifest still says `python3 gates/my_gate.py .` while that script changes, the receipt remains current because the manifest bytes did not change. Both `preflight` and `run` state this limit when they report the receipt.

### Baseline: prove your checks before spending tokens

Lint reads the manifest; `--baseline` executes it — every task's `check` runs against the unmodified tree, spawning no workers and writing no eval rows:

```bash
./ringer.py run swarm.json --baseline
```

Each check runs in a fresh scratch dir (a detached worktree when the manifest uses worktrees) through the same verifier as a real run. Reading the results: an assertion that demands the NEW behavior workers will build is *expected* to FAIL baseline; an assertion about UNCHANGED behavior that fails baseline is a bug in the check itself. Fix the check before spawning. An ordinary **FAIL** still exits 0 because only the author can make that distinction. A check that **CRASHED** or otherwise could not run is an **error** and exits nonzero: it proves nothing; in a live run it is recorded distinctly, not retried, and excluded from model-routing rates.

### Prove-fail: prove your checks can catch a lie

`--baseline` catches checks that false-FAIL on a good tree. `--prove-fail` catches the opposite — checks that false-PASS on a bad one. A check proven both ways is worth trusting.

For each task that declares `known_bad`, prove-fail makes a fresh scratch dir (a detached worktree when the manifest uses worktrees), runs the command there to fake a broken deliverable, then runs the task's real `check` against that bad state. The scalar form remains backward compatible. For checks with several assertions, `known_bad_cases` declares one or more independent experiments:

```json
"known_bad_cases": [
  {
    "label": "missing-alpha",
    "command": "printf 'BETA\\n' > out.txt",
    "expect": "ALPHA missing"
  },
  {
    "label": "missing-beta",
    "command": "printf 'ALPHA\\n' > out.txt",
    "expect": "BETA missing"
  }
]
```

Each case gets its own fresh scratch directory or detached worktree and is cleaned up before the next result, so mutations cannot share leftovers. Labels appear in the result lines. If both fields are declared, `known_bad_cases` wins and prove-fail says that the scalar `known_bad` was ignored. The mode spawns no workers and writes no eval rows:

```bash
./ringer.py run swarm.json --prove-fail
```

The check FAILING is the good outcome only for the mutation exercised. Without `expect`, any honest rejection is reported as **proved**, preserving scalar behavior. With `expect`, the rejection output must contain that exact marker; a nonzero result missing the marker is explicitly **NOT PROVED** and does not count, because a different assertion rejected the fixture. The failure output is shown in either case (it is what a retry prompt would see). A check that PASSES on the known-bad state is **broken**: it cannot be trusted to verify the task. A check that passes while `expect_files` are missing is **inconclusive** — the mutation command must fabricate the deliverables in bad form for the test to mean anything. A mutation command that itself fails or times out is an **error**. A check timeout is also an **error**, never proof: the check did not complete or produce the rejection evidence a worker retry would need. Tasks without either form are **skipped**; coverage is opt-in per task.

The summary reads `prove-fail: P proved, B broken, I inconclusive, E error, S skipped, covered N of T task(s).` and separately reports how many mutations were exercised. Counts are per mutation while coverage remains per task. Seeing one exercised mutation against a multi-assertion check is intentionally not a claim that every assertion ran: a shell chain stops at its first failure. Partial coverage remains successful when every covered mutation is proved, but it is stated explicitly. Zero coverage exits nonzero and says the gate proved nothing. Otherwise, exit code is 0 only when broken, inconclusive, and error are all zero. Unlike an ordinary `--baseline` failure, a check that passes on a known-bad state is objectively broken. The two flags cannot be combined in one invocation.

### Prove-pass: prove your checks can accept honest work

`--prove-fail` proves a check rejects broken work. `--prove-pass` proves the opposite end — that it can ever pass at all, on correct work. A check proven all three ways (`--baseline` included) is worth trusting.

For each task that declares `known_good`, prove-pass makes a fresh scratch dir (a detached worktree when the manifest uses worktrees), runs the `known_good` command there to fabricate a correct deliverable, then runs the task's real `check` against that good state. The mode spawns no workers and writes no eval rows:

```bash
./ringer.py run swarm.json --prove-pass
```

The check PASSING is the good outcome — reported as **proved**. A check that FAILS on correct work is **broken**: it can never pass, so it would burn every attempt a worker has, and the run reads as a model failure when it is a specification failure. A `known_good` that does not create a declared `expect_files` entry is **broken** too, with the missing file named. A `known_good` command that itself fails or times out is an **error**. Tasks without `known_good` are **skipped**; coverage is opt-in per task.

The summary reads `prove-pass: P proved, B broken, E error, S skipped, covered N of T task(s).` Partial coverage remains successful when every covered task is proved, but it is stated explicitly. Zero coverage exits nonzero and says the gate proved nothing. Otherwise, exit code is 0 only when broken and error are both zero. It cannot be combined with `--prove-fail` or `--baseline`.

All three gates tell a **crashed** check apart from a failing one. A check that cannot run — a missing command, a syntax error, an unhandled exception — used to exit nonzero and look exactly like a check that had caught a problem, so `--prove-fail` would call it proved.
It is now reported as **crashed**, the mode exits nonzero, and the message says the check itself failed to run — the gate proves nothing about it.
A check that merely fails, printing its reason, is unaffected.
So is a check that runs a test suite and prints that suite's traceback — a traceback alone is not treated as a crash.

### Integration check: verify the merged result

Per-task checks verify each lane in isolation; lanes that each pass can still break the combined build. `integration_check` runs exactly once, only when every task passed. In worktrees mode its cwd is a fresh detached worktree of `repo` at HEAD (removed afterwards); otherwise it is the run's `workdir`. If any task failed, it is skipped and reported as skipped.

It never retries — it is the orchestrator's gate, not a worker task. Exit 0 prints `integration: pass`; nonzero or timeout fails the WHOLE run even though every task passed, with the output surfaced and the full log in `<workdir>/logs/integration.log`. `--dry-run`, `--baseline`, and `--prove-fail` never run it.

```json
{
  "worktrees": true,
  "integration_check": "git apply patches/*.patch && pytest -q",
  "integration_timeout_s": 600
}
```

### Pilot lanes: approve the direction before the fan-out

With `pilot` set, that one task runs first while every other lane is held back unspawned. If the pilot fails, nothing else spawns and the run fails. If it passes, the run pauses in an awaiting-review state — visible in the run state and on the console, which prints the exact approve and reject commands with the run id.

`./ringer.py approve <run_id>` releases the held lanes and the run continues normally: retries and `integration_check` are unchanged. `./ringer.py reject <run_id>` ends the run nonzero; the held lanes never spawn; the pilot's deliverables, logs, and worktree are kept for review. No decision within `pilot_wait_s` (default 1800) counts as a rejection with a timeout reason. Both refuse a run whose orchestrator has exited, printing that the decision cannot be delivered and writing nothing.

The point: redirect after one lane, not after N — aesthetic and architectural misses cost one pilot instead of a finished build. `--dry-run`, `--baseline`, and `--prove-fail` are unaffected.

```
./ringer.py approve <run_id>
./ringer.py reject <run_id>
```

### Unattended runs: stop sensibly, report in the morning

A run you leave unattended needs two things: a reason to stop, and a record waiting for you. Three run-level fields provide both. `budget_wall_clock_s` stops the run from *starting* new tasks once the clock runs out — tasks already running finish and are verified normally, and unstarted tasks are recorded as not started rather than failed. `failure_breaker` stops new tasks after that many consecutive failed attempts across the run, because something systemic is wrong and grinding through the manifest wastes tokens; a passing attempt resets the count. `questions_file` names a file (e.g. `questions.md`) a worker may write when it hits a judgment call it should not guess at — Ringer harvests it, and it never blocks, never fails a task, and never changes a verdict.

When any of these is set, Ringer writes `<workdir>/RUN_REPORT.md` at the end of the run: why the run ended (finished, budget, or breaker), every task and its outcome including the ones that never started, totals, and the harvested questions attributed to the task that raised them. With none of the fields set, behaviour is unchanged and no report is written.

Ringer is not a scheduler: it still runs one manifest, and deciding what runs next is still the orchestrator's job.

```json
{
  "budget_wall_clock_s": 3600,
  "failure_breaker": 3,
  "questions_file": "questions.md"
}
```

### Foundation rounds: freeze the shared vocabulary first

Parallel lanes over one repo collide on shared vocabulary — two lanes define the same type and the combined build breaks even though every lane passed. `foundation` names one task that runs FIRST and alone while every other lane is held unspawned. If it fails, nothing else spawns and the run fails. If it passes, its diff is exported to `<workdir>/foundation.patch` and applied to every other lane's worktree before that lane's worker starts, so every lane inherits the same shared vocabulary. An empty foundation diff is allowed and noted.

`foundation` requires worktrees mode (propagation is impossible without it) and cannot be combined with `pilot`; naming a task key that does not exist is an error.

`contracts` is a run-level list of symbol names no lane may redefine. An added line defining one of those symbols — `class`, `def`, `struct`, `enum`, `interface`, `type`, `typedef`, `protocol`, `func`, `fn`, `const`, `let`, `var` — fails that lane with the symbol, file, and line named. The foundation task itself is exempt; it is what defines them.

CSS custom properties are covered too, but you must include the leading dashes in the contract: `"--accent"`, not `"accent"`. A custom property is declared as `--accent: value` with no keyword in front of it, so the keyword list above cannot see one — without the dashes the contract silently passes and a lane can redefine your design token unnoticed. Using a token (`var(--accent)`) is never a violation; only redefining it is.

`owns` is a per-task list of repo-relative paths or globs. After the worker exits and before the check runs, any changed path outside that list is an ownership violation that fails the attempt, with the offending paths named in the failure output that reaches the retry prompt. Paths the foundation patch touched are excluded — a lane is never blamed for inheriting foundation output. Tasks without `owns` are not ownership-checked; it is opt-in.

`protect_assertions` is an opt-in run-level list of repo-relative path globs. In matching files that existed at the worktree's base commit, removing a recognizable assertion fails the lane's attempt; the violation names the file and quotes the removed assertion so a retry can restore it. Newly added files are exempt, so lanes remain free to create new tests. Recognized forms include bare `assert` statements, `assertX(...)` and `self.assertX(...)` calls, `expect(...)`, and `XCTAssert` calls.

Ownership, contract, and protected-assertion violations are recorded in the run state.

```json
{
  "worktrees": true,
  "foundation": "schema",
  "contracts": ["User", "Order", "Repository"],
  "protect_assertions": ["tests/**"],
  "tasks": [
    { "key": "schema", "spec": "Define the shared types.", "check": "pytest -q test_schema.py", "owns": ["src/schema/**"] },
    { "key": "api", "spec": "Build the API on the shared types.", "check": "pytest -q test_api.py", "owns": ["src/api/**"] }
  ]
}
```

## `rerun` — repair the lanes that did not pass

`rerun` reads a manifest and a finished run and writes a new manifest holding only the tasks that did not pass — failed, errored, timed out, or never spawned (held lanes). Without `--run` it considers runs matching both the manifest's `run_name` and resolved project path, prefers an exact manifest SHA-256 match when available, then prefers runs sharing at least one task key, and finally picks the most recent candidate. This keeps repeated runs of the same manifest on the latest run while preventing a newer, unrelated same-named run from silently taking precedence. Historical state without a manifest fingerprint remains usable. Tasks are copied verbatim from the original manifest, not rebuilt from run state: run state records no `expect_files`, `task_type`, `known_bad`, `known_bad_cases`, `owns`, or `engine_args`, so reconstructing from it would silently drop them. Run-level fields are preserved — `run_name` included — so the repair round lands on the same job and the same artifact page instead of splitting the job in two.

`--with-context` appends the previous attempt's check failure output to each failing task's spec, so the next worker sees why it failed. The command prints the selected run ID, and a written repair manifest records it as `x-rerun-source-run-id`. The repair manifest is written to `<manifest-stem>-repair.json` beside the source unless `-o` says otherwise, and the source manifest is never overwritten. When every task passed, `rerun` exits nonzero with a clear message instead of writing an empty manifest.

It spawns no workers, writes no run state, and writes no eval rows — it writes that one file, which you then read before running.

```bash
./ringer.py rerun swarm.json --with-context          # best matching run, failure notes appended
./ringer.py rerun swarm.json --run 2026-08-13-swarm -o round2.json
```

## Make your agent actually use this

Between swarms, agents drift back to invisible inline work. Reminders decay, so enforcement ships with the product.

Run one command:

```bash
./ringer.py install-agent
```

It installs the ringer skill — the orchestrator playbook — user-level for Claude Code, and registers two gentle hooks: a Bash hook that notices model-calling or harness commands running outside a live Ringer run, and an edit-loop hook that notices batch editing without a run. Each hook nudges ONCE per session, pointing the agent at the skill.

The hooks never block anything. A user who says "just do it inline" is obeyed; uninstall with `./ringer.py uninstall-agent`.

For CI and evals, `config.sample.toml` includes `[engines.mock]` so the enforcement stack can be tested without an API bill.

## Engines are pluggable

![Identical workers, each under its own light](docs/engines.png)

Ringer ships with three worker lanes: **Codex CLI** is the built-in default, and `config.sample.toml` carries verified engine blocks for **Grok Build CLI** (works as-is once you `grok login`) and **OpenCode + OpenRouter** (one edit: point `bin` at the sandbox wrapper in your clone). Anything else with a headless CLI is a config block away:

```toml
[engines.mymodel]
bin = "/usr/local/bin/mycli"
args_template = ["run", "{spec}", "--dir", "{taskdir}"]
```

Per-task `"engine": "mymodel"` routes work to it — the invariants (stdin closed, process-group kill, executed verification, raw logs) apply to every engine identically.

### The universal harness: OpenCode + OpenRouter

Unless a model ships its own first-class harness (Codex does), OpenCode is the harness that runs it — one engine block covers every OpenRouter-served model. `config.sample.toml` includes a ready-to-uncomment engine whose `{model}` placeholder is filled per task from the manifest's `"model"` field, with `model_default` as the fallback. The shipped default is OpenRouter's `z-ai/glm-5.2` — roughly $0.74/M input and $2.33/M output (2026-07), about 20-30x cheaper output than frontier coding models; a complete write-code-and-pass-the-check task lands around a penny.

OpenCode ships no OS sandbox, so the engine's `bin` points at an absolute path to `engines/opencode-sandboxed.sh` (ringer does not resolve engine bins relative to the repo): a macOS Seatbelt wrapper that confines writes to the task dir, a per-run scratch dir (wired as the agent's `TMPDIR`/`XDG_CACHE_HOME`), and OpenCode's own state/config dirs. It is not a security boundary. Reads, running programs and the network stay open, so a worker can read any credential file your account can read (`~/.ssh`, `~/.aws`, `.env` files) and start other programs. The only exceptions are Ringside's sign-in files and Ringside's port, which are closed. Run OpenCode workers in an account or on a machine that holds no secrets you would not hand the model. The `--dangerously-skip-permissions` flag only silences OpenCode's interactive prompts; Seatbelt is what confines the writes. Task paths reach the profile as `sandbox-exec -D` parameters rather than string interpolation, so a task dir with quotes or parens can't inject sandbox rules. `--no-sandbox` is wired as the engine's `full_access_args`, so ringer's `allow_full_access` gate still governs escapes. Non-macOS installs need their own sandbox (or full-access mode).

Setting it up takes about five minutes:

```bash
# 1) Install the OpenCode CLI (pick one)
curl -fsSL https://opencode.ai/install | bash
# or: npm install -g opencode-ai
# or: brew install anomalyco/tap/opencode

# 2) Connect OpenRouter — create a key at https://openrouter.ai/settings/keys
opencode auth login   # select OpenRouter, paste the key

# 3) In ~/.config/ringer/config.toml, uncomment [engines.opencode] and set
#    bin to the ABSOLUTE path of engines/opencode-sandboxed.sh in this clone.
#    (Linux/WSL: the wrapper is macOS-only — set bin to the opencode binary
#    itself; there is no OS write-confinement then, so keep manifests scoped.)
```

Route with per-task `"engine": "opencode"`, pick the model with per-task `"model": "openrouter/<any-model>"`, and set reasoning effort in the model ID: `"openrouter/<any-model>#high"` (OpenCode 2.4 dropped `--variant`). A sensible split: mechanical or tightly-specced tasks on the cheap lane, gnarly ones on your frontier engine — the executed check catches shortfalls either way, and `swarm_runs` rows tell you whether the cheap lane's pass rate holds.

### The plan lane: Grok Build CLI

If you already pay for SuperGrok or X Premium Plus, Grok Build is a second flat-rate worker lane — no per-token bill:

```bash
# 1) Install (pick one)
curl -fsSL https://x.ai/cli/install.sh | bash
# or: npm install -g @xai-official/grok

# 2) Sign in — OAuth on a SuperGrok or X Premium Plus plan
grok login

# 3) In ~/.config/ringer/config.toml, uncomment [engines.grok]
```

Route with per-task `"engine": "grok"` and pick the model with `"model": "grok-build"` or `"model": "grok-composer-2.5-fast"` (the shipped default — the speed pick). Grok brings its own OS sandbox on macOS (profile `workspace`: read everywhere, writes confined to the task dir, temp, and `~/.grok`), and its JSON output exposes no token counts — plan-billed workers report cost as included in plan.

### The long-context lane: SubQ Savant

SubQ Savant 1.4 (Subquadratic) has a 4M-token context window at $0.10/M input and $0.50/M output, called on SubQ's own OpenAI-compatible API. It runs on the OpenCode lane. Savant is early access and is turned on per organization; until it is, requests return `403 model_not_allowed`.

Add a `subq` provider to `~/.config/opencode/opencode.json`:

```json
"subq": {
  "npm": "@ai-sdk/openai-compatible",
  "name": "SubQ",
  "options": { "baseURL": "https://api.subq.ai/v1", "apiKey": "{env:SUBQ_API_KEY}" },
  "models": {
    "subq-savant-1.4": {
      "name": "SubQ Savant 1.4", "reasoning": true, "tool_call": true, "attachment": true,
      "temperature": false, "limit": { "context": 4000000, "output": 131072 }
    }
  }
}
```

`temperature` stays `false`: Savant only accepts its fixed default. Route with `"engine": "opencode"` and `"model": "subq/subq-savant-1.4"`.

The key is read at run time, never stored. Set `SUBQ_API_KEY`, or set `SUBQ_OP_REF` to its 1Password reference (`op://<vault>/<item>/credential`), and `engines/opencode-sandboxed.sh` runs `op read` once, outside the sandbox, for `subq/*` models only. A locked 1Password means a Touch ID prompt, so an unattended run should export `SUBQ_API_KEY` up front (`op run --env-file ... -- ./ringer.py run ...`).

The same key drives SubQ Snap, the `subq` decision provider beside Jev (`decisions/subq.py`). Its measurement is in `docs/decisions/snap-measured.md`.

`args_template` is an argv array, not a shell string. Ringer replaces `{taskdir}`, `{spec}`, and `{model}` inside each argv element. `{access_args}`, `{sandbox_args}`, `{full_access_args}`, `{model_args}` (becomes `-m <resolved model>` when the task or engine names one), and `{engine_args}` (the task's per-task `engine_args`) expand to multiple argv elements only when they appear as their own array item.

Watch for variadic CLI flags. If an engine has a flag that consumes all following values, put `{spec}` before that flag. For Claude-style CLIs, prefer:

```toml
args_template = ["-p", "{spec}", "--allowedTools", "Bash"]
```

not:

```toml
args_template = ["-p", "--allowedTools", "Bash", "{spec}"]
```

Each worker process runs with cwd set to `workdir/<task.key>/`. Use absolute paths in `spec` when workers need shared inputs outside their task directory.

Ringer starts every worker's prompt with a short role note, ahead of any steering block and the spec. It tells the worker that it has this one task, that nobody will answer questions, and to leave orchestrator playbooks unloaded. Set `role_note = false` under `[worker]` in the config to turn it off. Workers also run with `RINGER_WORKER=1` in their environment, which keeps the nudge hook quiet inside them.

## Ringside — mission control

![Ringside in the browser: a run's live results page with per-worker status and verification](docs/ringside.png)

Ringside is a local web page — no install, no account, nothing leaves your machine. Your first run opens it automatically; every later run streams into the same tab:

```bash
./ringer.py run manifest.json   # starts Ringside and opens the tab for you
./ringer.py hud                 # or open it any time → http://127.0.0.1:8700
./ringer.py hud status          # report the running instance, version, PID, and code root
./ringer.py hud stop            # gracefully stop the recorded instance
./ringer.py hud restart         # gracefully stop it, then start detached on the current code
```

All three lifecycle verbs accept `--port`; `status` is read-only and exits
successfully when no Ringside is running. `restart` returns after the detached
replacement answers its health probe; it exits nonzero if that cannot be confirmed.

Each Ringside start makes a new sign-in token, so a bare `http://127.0.0.1:8700` tab or a bookmark shows "signed out": open a signed-in tab with `./ringer.py hud`, or click the one-time link a terminal prints. Scripts that read `/api/*`, `/logs` or `/artifacts` send the header `X-Ringside-Token: $(cat ~/.ringer/hud-token-8700)`, with your HUD port in the name (the folder is `$RINGER_HOME` when that is set).

What changed with token sign-in, for anyone upgrading:

- Scripts that read Ringside without the token header now get 401: add the header above.
- JavaScript in a worker's page never runs, in a Ringside preview or in its own tab.
- A worker's page opened in its own tab loads no external CSS, fonts or images (a CDN stylesheet, say): only inline styles, `data:` images and files Ringside serves. Links that open a new tab, and forms, do nothing there. Ringside's preview still loads external CSS and images.
- The HUD a run starts in the background shows the runs and outputs of the config that started it (`--config`), until it stops.
- A HUD self-update signs open browser tabs out (see Self-update below).
- Ringside answers on a forwarded port (`ssh -L 9000:localhost:8700`) when the browser addresses it as `localhost` or `127.0.0.1`. The printed sign-in link names the HUD's own port: change it to the forwarded one (9000 here) before opening it.

The top of the page is the run's live results document: what the job is, a progress bar of rounds, and "The work" — every deliverable each worker filed, with a plain-English line saying what the check proved and the raw check output one click away. Below it, the agents: expand a worker to see the exact brief it was handed, which engine and model are typing, and its live work stream. Past runs stay in a versioned library, and a swarm whose orchestrator *died* without finishing gets its own unmissable state — the failure mode every dashboard forgets.

`./ringer.py hud` reuses an open Ringside tab when it has pinged the server within the last 15 seconds. Use `./ringer.py hud --force-open` to open a new tab anyway, or set `reuse_open_tab = false` under `[hud]` in your config to always open one.

**Live runs** shows every swarm, its progress, and a searchable task table. Select a task to inspect its brief, model, harness, attempts, last executed check and raw worker log. A failed check stays visible while its task retries; stopped workers are marked explicitly. **Outputs** keeps each run's result and saved versions together, with a live preview and access to its folder. **Models** shows first-try pass rates alongside task/attempt counts, task-type filtering and a low-sample warning. Expand all signals for the full scoreboard and judgment notes. Compact view keeps live runs and runs needing attention in a small window.

Ringside doesn't show pilot review yet ([#2](https://github.com/heyjawrsh/ringer/issues/2)). Use `./ringer.py approve <run_id>` or `./ringer.py reject <run_id>`. A run whose orchestrator has exited can't take a decision; restart the job instead. The pilot task's worktree, logs and deliverables stay on disk for review.

Multiple swarms at once is the designed-for case: run three batches under three identities and Ringside shows all three, live. `--browser` opens a simpler per-run fallback dashboard, and `--no-dashboard` runs headless.

The Models view in Ringside is owned by the dashboard rail and reads the stable
`/api/models` endpoint directly. `./ringer.py models --open` remains the separate
standalone scoreboard page.

Each run-state JSON records two top-level provenance fields. `project` is the absolute resolved manifest `repo` path, or the resolved `workdir` when `repo` is omitted. `ringer_version` identifies the Ringer code that produced the state. Older state files lack these fields; Ringside treats that provenance as unknown and continues to load them.

Live and versioned artifact paths are namespaced by project: `artifacts/live/<project-slug>/<run-name>.html` and `artifacts/versions/<project-slug>/<run-name>/<run-id>.html`. The slug combines a readable sanitized repository basename with a hash of the full absolute project path, so same-named repositories remain distinct. The artifact library records `project` on new entries. Existing flat artifacts and pre-project library indexes remain in place and readable; Ringer does not migrate or delete them.

Implementation notes: project slugs use `<sanitized-basename>-<12 hex SHA-256 characters>` from the full resolved path, giving a readable name plus 48 bits of path-derived collision resistance. Clean Git checkouts use the full `git rev-parse HEAD` SHA for `ringer_version`. Dirty or non-Git installs use `source-<SHA-256 of ringer.py>`, computed once per process; this fallback cannot distinguish changes outside `ringer.py`, build/environment differences, or installations with identical `ringer.py` bytes. Backward-compatible readers checked include artifact/report/index rendering, HUD run and library endpoints, the per-run dashboard, artifact serving and reconciliation, and CLI `rerun` selection.

A native desktop build (Tauri, under `hud/`) exists as a v0.1.1 prototype. It shares `dashboard/ringside.html`, `ringside.css`, `ringside.js` and `ringside-session.js` with the browser, plus the native transport in `hud/frontend/hud.js`, which reads the sign-in token of the HUD on its configured port from `~/.ringer/hud-token-<port>`. The browser remains the primary interface. Native Models and folder actions need the local `ringer.py hud` server; runs and artifact reads also have native transports. Build assets under `hud/dist/` are generated by `hud/scripts/sync-dist.sh`, never edited directly. The older `dashboard/dashboard.html` remains the per-run `--browser` fallback.

The visual direction is recorded in [the Ringside Figma design](https://www.figma.com/design/iG6yecFGAcwTH4rUos3Juk?node-id=5-2). Verification and a disposable preview fixture are documented in [tests/TESTING.md](tests/TESTING.md).

Watch Ringer beside your Claude Code chat with [Referee](referee/README.md), a read-only function-hooks plugin.

## Self-update

Ringer checks `origin/main` in the background when a command starts, so the command does not wait for the network. Whatever the check finds is applied, or announced if it is blocked, at the start of a later command. Checks are throttled to once per hour by default. You can also run `./ringer.py self-update` for an immediate, human-readable check that ignores the throttle.

An automatic update applies only when the checkout containing `ringer.py` is on `main`, has no tracked changes, and `origin/main` can be reached with a fast-forward-only update. Untracked files do not block it. After applying, Ringer restarts the original invocation so the requested command runs on the new code.

Ringer never creates a merge commit, never rebases, never stashes or deletes changes, and never updates a dirty tracked tree. Regular commands do not update in the middle of a run: the background check only fetches, and an update applies only at process start before dispatch.

The persistent `hud` command is the exception for long-running code. It checks on the configured interval and restarts itself after an ff-only update. It also restarts when the checkout's on-disk HEAD changes after a manual pull. Before restarting it closes the HTTP server, whose socket is configured for immediate reuse. The restarted HUD makes a new sign-in token, so open browser tabs show "signed out" after a HUD update: open a signed-in tab again with `./ringer.py hud`. The native app reads the new token itself. If an update is available but blocked, Ringside keeps serving the running code and shows the reason in a dismissible banner.

Disable automatic checks for one invocation with `--no-self-update`, for an environment or service with `RINGER_NO_SELF_UPDATE=1`, or permanently in config:

```toml
[update]
auto = false
check_interval_s = 3600
```

## The eval loop

![Timed, verified, logged](docs/eval-loop.png)

Every worker attempt — pass, fail, timeout, crashed check, retry — is logged with its spec, engine, duration, token count, and the raw check output. Each task in the run-state JSON also has an `attempt_records` list. A record carries `attempt`, `verdict`, `check_returncode`, `check_timed_out`, and a `check_output_excerpt`; the list is capped at 20 records (retaining attempt 1), and each excerpt is capped at 500 characters. Local JSONL is the default eval sink; point `[eval.postgres]` at a database to aggregate across machines. Failure rows are the point: they tell you which spec styles, engines, and task shapes actually work, so the swarm gets better on evidence instead of vibes. `CRASHED` rows remain in the record for diagnosing authoring defects but are excluded from model pass/fail aggregation.

### Postgres eval logging: the server is verified

Postgres logging works with any Postgres host: self-hosted, RDS, Neon, Supabase. Ringer verifies the server's certificate and host name (`sslmode=verify-full`) before it sends anything, so nobody on the network path can pose as your database and read or alter the rows.

- **Root certificate.** Set `SUPABASE_DB_SSLROOTCERT=/path/to/root.crt` in the `[eval.postgres]` env file to the root certificate file your host provides (Supabase: Database Settings, SSL Configuration; RDS publishes a CA bundle; a self-hosted server: the CA that signed its certificate). The key keeps its old name but is a plain Postgres root certificate, not Supabase-specific.
- **No file set.** Ringer checks the server against the computer's trusted certificates: the bundle Python's `ssl` module reports (`SSL_CERT_FILE` when set), else libpq's `sslrootcert=system`. That works for hosts signed by a public CA, such as Neon. libpq's `system` needs libpq 16 or newer (the `psycopg[binary]` wheel bundles libpq 18); with an older libpq, set the file. On native Windows, set the file: Neon's docs report that libpq's `sslrootcert=system` does not work there.
- **Checked before any work.** `run`, `ask` and `demo` connect once before the HUD or any worker starts. A server that cannot be verified stops the command with exit 2, the reason from libpq and the fix: no worker runs and no tokens are spent. A server that offers no TLS stops the same way, since Ringer will not send it the password in cleartext; the fix there is to enable TLS on the server or set `backend = "jsonl"`. A certificate issued for another host name also stops, and its fix is to set `SUPABASE_DB_HOST` to a host name the certificate covers (the message quotes the name libpq found), not a root file. Ringer never retries with weaker settings.
- **Opt-out.** `verify_server = false` under `[eval.postgres]` connects encrypted but without verifying the server (`sslmode=require`, SCRAM password auth only). Anyone on the network path can then pose as the server, so every run prints a warning while it is off. The opt-out needs libpq 16 or newer for `require_auth`; with an older libpq the connection fails and rows go to the JSONL fallback with a warning.
- **Other failures keep working.** Missing env keys, a missing `psycopg`, an unreachable host, a rejected password, a server rule that refuses the connection (`pg_hba.conf`), a client certificate the server rejects, a handshake the far end drops, or a port that is not serving Postgres log to the JSONL file with a `fallback_reason`, as before, now with a warning. A connection that drops mid-run does the same, so finished work is kept, and warns once.

**Upgrading:** JSONL users see no change. Postgres runs stop, before any worker, until configured in these common cases:

- **Supabase.** Its certificates chain to Supabase's own root, not a public CA. Download the root certificate from the project's database settings (SSL Configuration) and point `SUPABASE_DB_SSLROOTCERT` at it.
- **A self-hosted server with a self-signed certificate.** Point `SUPABASE_DB_SSLROOTCERT` at the CA that signed it, or at the certificate itself.
- **Native Windows Python, where no CA bundle is found.** Set `SUPABASE_DB_SSLROOTCERT` to your host's root certificate file, even for a host signed by a public CA.
- **A server that offers no TLS,** which earlier versions used unencrypted. Enable TLS on the server or set `backend = "jsonl"`.

Any other Postgres host whose certificate is not signed by a public CA needs its root certificate file the same way. `verify_server = false` is the last resort, for a host whose certificate cannot be checked at all.

## Model performance log

### Model identity taxonomy

The scoreboard keeps the trained model, its lab, the invoking harness, the access plan, and any explicit reasoning effort as separate fields. Reserved test names never render, and historical rows without a stamped model are quarantined instead of being credited to an engine default. Models with a declared canonical access route are enforced at lint and run time — a manifest that reaches a model through a non-sanctioned harness/slug is refused unless you pass `--allow-noncanonical-route`, and historical rows from such routes display as `misrouted` and are never ranked. See the normative [model identity taxonomy](docs/TAXONOMY.md).

Every task attempt is logged **automatically and locally** to `~/.ringer/runs.jsonl` — no setup, no account, nothing leaves your machine. Each row carries the 1-based integer `attempt`, structured `check_returncode`, per-attempt verdict (`PASS`, `FAIL`, `TIMEOUT`, `ERROR`, or `CRASHED`), duration, tokens, the resolved `model`, the task's `task_type` (if the manifest set one), and the boolean `retry` flag. The existing `notes` text, including `raw_check_output_first_2000_chars`, remains intact. Historical rows without `attempt` still use their original `logged_at` plus `retry` ordering during aggregation.

Read it with:

```bash
./ringer.py models          # per-(model, task_type) scoreboard across the local log
```

The scoreboard reports, per model and task_type: evaluative tasks and attempts, `pass_rate`, `first_try_pass_rate`, median duration and token count, and `last_seen`. The signal for routing is `first_try_pass_rate` — the share of evaluative tasks that passed on attempt 1 without a retry; `pass_rate` is the rescued rate after Ringer's single retry, so the gap between the two is the cost of the retry lane. A task whose final verdict is `CRASHED` is an authoring defect and does not enter either denominator; real `FAIL`, `TIMEOUT`, and `ERROR` outcomes remain model misses. Slice the log with `--log` (a different JSONL), `--task-type`, `--model`, `--engine`, `--since`, or `--json` for piping elsewhere.

History from before the `model` / `task_type` / `retry` columns existed can be seeded in one pass:

```bash
./scripts/backfill_model_log.py \
  --log ~/.ringer/runs.jsonl \
  --runs-dir ~/.ringer/runs \
  --mapping mapping.json
```

The `--mapping` file joins old log rows to a `task_type`. Each line uses one of three key forms, applied in order:

- `run_id:task_key` — names one task in one run (most specific).
- `run_id` — names every task in that run.
- `name:prefix` — names every task whose key begins with `prefix`, across all runs (least specific, the usual way to cover a whole kit's keys).

Rows that match nothing keep their old `task_type` (empty); rows whose run-state JSON can't be found keep their old `model`.

`docs/MODEL-NOTES.md` is where the human-readable judgment lives on top of these numbers — the scoreboard tells you the pass rates; the notes tell you why a model shines or chokes on a given task shape. Concurrent sessions write one file each under `docs/model-notes/incoming/`, using the same level-2 headings and dated bullets; the scoreboard merges those entries automatically, and `./ringer.py notes curate` periodically folds them into the canonical log. See the [model notes inbox convention](docs/model-notes/README.md).

### Evidence-based routing

The scoreboard only knows models you've already run. To reason about models you *haven't* tried yet, Ringer keeps a local snapshot of the OpenRouter catalog and a change log alongside the runs log:

```bash
./ringer.py catalog                  # fetch/refresh ~/.ringer/openrouter-catalog.json
```

| Flag | What it does |
|---|---|
| `--refresh` | Force a re-fetch even if the snapshot is fresh |
| `--source URL_OR_PATH` | Pull from a non-default URL or local file instead of the live OpenRouter API |
| `--file PATH` | Read a catalog document you already have on disk, no network |
| `--free` | Filter to models with a $0 price — promo models included |
| `--changes` | Print the recorded add/remove/price_change/went_free/went_paid events from `.changes.jsonl` |
| `--json` | Emit the snapshot (or, with `--changes`, the event log) as JSON for piping |

The snapshot lives at `~/.ringer/openrouter-catalog.json`; the change log sits beside it as `~/.ringer/openrouter-catalog.changes.jsonl`, appending one row per added, removed, price-changed, went-free, or went-paid event between snapshots. Free promos get their own call-out (`went_free`) because a temporarily-free model is a zero-cost experiment — the cheapest way to audition a new model is to catch it while someone else is paying for it.

Catalog fetches are throttled to once per 24 hours. A `run` triggers that refresh in the background on its way up; it never blocks or fails a run — if the fetch is slow or the network is down, Ringer carries on with the snapshot it has. The throttle and the auto-refresh-on-run are both documented in `./ringer.py run --help` and can be turned off there.

Once you have a catalog and a log, `models --explore` joins them into a routing recommendation:

```bash
./ringer.py models --explore                 # tiers across all task types
./ringer.py models --explore --task-type docs # tiers for one task shape
```

Models with local evidence are sorted into tiers:

- **proven** — 3+ tasks of this `task_type` logged, with `first_try_pass_rate >= 0.67`. The lane you trust with heavy work.
- **probation** — some attempts logged but not enough volume or not enough first-try passes. Use it; don't lean on it.
- **untested** — nothing in the log yet. Pulled from the catalog: text→text, 32k+ context window, up to 10 candidates, FREE models first then cheapest. These are your audition queue.

The promotion ladder is the point. A model enters as **untested**. You spend a small slice of suitable runs — about one task per run — auditioning cheap or free candidates on small, low-stakes work where the executed check is strong and the single retry absorbs the failure: docs sweeps, mechanical edits, persona reviews. While evidence accumulates the model sits on **probation**. At 3+ tasks with `first_try_pass_rate >= 0.67` it's **proven** for that task type and earns a lane on the heavy work. The recommendation flow is the same one this ladder implies: exploit proven models for the load-bearing tasks, and keep spending that small slice auditioning untested candidates so the bench refills itself.

The per-user philosophy, stated plainly: every user's workload is different, so the scoreboard learns what works for *your* tasks on *your* machine. A model that's proven in someone else's log is untested in yours until you've run it. The numbers are not portable between users, and the routing recommendations get personal as the log grows — which is exactly why the catalog and the change log stay local and the explore tiers are computed from your own `runs.jsonl`, not from anyone's aggregate.

## Steering profiles

Ringer can optionally load per-model steering profiles, prepend applicable worker rules to both first-attempt and retry prompts, print driver guidance for the orchestrator, and collect one local observation row per attempt. The feature is fail-open: missing or malformed steering data never blocks a run. Setup, the profile contract, and the observation schema are documented in [`docs/STEERING.md`](docs/STEERING.md).

## Hard-won invariants

Four rules are baked into every worker invocation. They all cost us real debugging hours; you get them for free:

1. **stdin is always closed** (`< /dev/null`) — headless CLI agents hang forever waiting on a TTY that isn't there.
2. **Sandbox mode is always explicit** — default sandboxes silently resolve to read-only in temp directories and block every artifact write.
3. **Verification executes the artifact** — an agent's own "done" is not evidence. Exit codes are.
4. **Raw output only** — logs and eval rows carry verbatim worker output, never a summary. Anything that needs judgment reads the raw data.

## Contributors

Every community PR that lands in main is credited here — that's a project rule, enforced by a test. Thank you:

- [@Fiddlehead-MB](https://github.com/Fiddlehead-MB) (Melinda Byerley) — exact-byte demo checks, explicit newline instructions, and regression coverage (#101)
- [@oceanonline](https://github.com/oceanonline) — portable `python3` in template checks + lint quickstart path fix (#24)
- [@davekopecek](https://github.com/davekopecek) (Dave Kopecek) — committed the design-reference fixture so the design-token guard runs on every machine (#30)
- [@snapsynapse](https://github.com/snapsynapse) (Sam Rogers) — graceful shutdown on SIGINT/SIGTERM with worker-tree cleanup and finished state, plus the 14-test end-to-end CLI regression suite (#4)
- [@mlava](https://github.com/mlava) (Mark Lavercombe) — named setup failures across every diagnostic surface (#37), `run --baseline`, the no-workers check preflight (#38), guidance on check-writing failure modes (#57), early warnings for missing worker commands (#59), and preserving fix-swarm patches across retries (#56)
- [@heyjawrsh](https://github.com/heyjawrsh) (Joshua Butner) — verification and orchestration work carried on this fork: `run --prove-fail`, the worktree pre-flight and `--reset-worktrees`, run-level integration checks, pilot lanes with in-page approve/reject, foundation rounds with `owns` and `contracts` enforcement, the red-team kit, and shared check helpers
- [@eazene](https://github.com/eazene) (Ezana Azene) — same-origin checks on the local Ringside HUD, serving worker artifacts sandboxed without following links, and refusing symlinked, hard-linked and non-regular worker logs, so the worker log can no longer make ringer write, read or block outside the task folder; and verifying the eval database server's certificate and host name
- [@antmcc-hub](https://github.com/antmcc-hub) (Ant McCallum) — the design for per-start token auth on the Ringside HUD, and keeping test runs from leaving a HUD running
- [@joshpierce](https://github.com/joshpierce) (Joshua Pierce) — the company's legal name in the license notice

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for the philosophy and what gets a PR merged fast. The short version: small and scoped, rebased on current main, every claim backed by an executed test. Authorship is always preserved — where a maintainer pushes a mechanical fix to your branch, you remain the commit author.

## License

[PolyForm Shield 1.0.0](LICENSE.md) — free to use, modify, and share, including inside your own commercial work. The one thing you can't do is offer Ringer or Ringside (or a derivative that competes with them) as a product or service of your own. Commercial rights to the tool itself belong to Nate B Jones Media LLC.

## Requirements

- Python 3.12+ (stdlib only; `psycopg` needed only for the optional Postgres eval backend, where verifying against the system store needs libpq 16+; with an older libpq set the root certificate file, see [Postgres eval logging](#postgres-eval-logging-the-server-is-verified))
  - **Changed:** the supported floor moved from 3.11 to 3.12. CI has only ever run 3.12, so 3.11 was a promise nothing enforced — the honest fix is to state the version we actually test. Today's code still happens to run on 3.11; that is no longer guaranteed, and 3.11 breakage won't be treated as a bug.
- At least one agent CLI (Codex works out of the box)
- Rust toolchain, only if you're building Ringside from source

![Between rounds](docs/between-rounds.png)

---

Built by [Nate Jones](https://natejones.com) and maintained by [LEJ](https://limitededitionjonathan.com) — a Claude orchestrator wrote the specs and reviewed the diffs, Codex swarms wrote the implementation, and this repo's own eval table caught its first three bugs. The tool is its own proof of concept.

- a check that greps for a long exact phrase (four or more words): that asserts your wording, not the claim, and honest work phrased differently fails; match a keyword case-insensitively instead.
- a pattern containing a non-breaking space, zero-width space or non-breaking hyphen: normalize whitespace and keep exotic characters out.
- a check inspecting paths under `.git/`: that asserts the shape of the checkout, not the work, and in worktrees mode .git is a file.
