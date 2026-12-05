# The settings file

One YAML file per Experiment. Name it `.benchrc` at the root of a repository
to make it that repository's default (`repo: .`), or name it anything and pass
it to each command. Paths are relative to the settings file, except
`plan`, which is a folder inside the target repository, given relative to the
repository (it is copied to the same place in every Trial).

```yaml
name: opus-vs-sonnet            # letters, digits, . _ -
repo: ../my-project             # the target repository
base: 6ec95b3                   # any commit-ish in that repository
base_changes:                   # optional; build from that commit with these changes (see below)
  remove: [".claude/skills/*/*"]                         # git pathspecs to take out
  overlay: [{ from: 9d2e41c, path: .claude/skills }]   # paths to take from another commit
plan: .scratch/my-plan          # optional; may be ignored by git
results: .bench/results         # optional; this is the default
pre_build: [npm ci]             # optional; run in each Trial before the agent
post_build: [docker compose down -v]   # optional; run in each Trial once it ends, however it ended
env:                            # optional; variables for every command and agent the Experiment starts
  PATH: $HOME/.local/share/mise/shims:${PATH}
runtime_check: node --version | grep -q '^v24\.'   # optional; must pass before each build and the checks
checks: npm run check           # optional; run by `judge` in a copy of each Trial; or a list of named Checks
checks_in_place: false          # optional; run the checks in each Trial's own workspace instead
copy_setup: [mise trust]        # optional; run in every throwaway copy of a Trial before it is used
post_judge: [docker compose down -v]   # optional; run in every folder `judge` used once it is done with it
check_base: true                # optional; true (the default), mark or false: see below
concurrency: 2                  # Trials (and Judges) at once
auth: api-key                   # or: subscription; Claude Code's login, needed only if it is used
auth_env: MY_ANTHROPIC_KEY      # optional; the variable holding the login
claude_version: 2.1.319         # optional; `run` stops if another version is installed
copilot_version: 1.0.112        # optional; the same for the Copilot CLI
limits: { timeout_minutes: 120, max_budget_usd: 40 }   # per Trial, both optional
disallowed_tools: [ScheduleWakeup, CronCreate]   # optional; see "Denied tools" below
languages: [typescript]         # optional presets: rust, typescript, python, go
test_paths: ["e2e/**"]          # optional; added to the presets
ignore_paths: ["**/*.generated.ts"]
prices:                         # optional; US dollars per million tokens
  claude-opus-5-5: { input: 4.0, output: 20.0, cache_read: 0.20 }
variants:
  - name: opus-single
    agent: claude               # optional: claude (the default) or copilot
    prompt: prompts/single.md   # `{{plan}}` becomes the plan's path
    model: claude-opus-5-5
    effort: high                # optional: low, medium, high, xhigh, max
    config: configs/plain       # optional; copied fresh for each Trial
    skills:                     # optional skill folders (each holds a SKILL.md); ~ allowed
      - skills/tdd
      - ~/.agents/skills/code-review
    repeats: 3
    disallowed_tools: []        # optional; replaces the Experiment's list for this Variant
  - name: sonnet-subagents
    prompt: prompts/subagents.md
    model: claude-sonnet-5-5
    config: configs/subagents
    repeats: 3
judges:
  - name: blind-agent
    type: claude                # an agent in a copy of the Trial: claude or copilot
    model: claude-opus-5-5
    effort: high                # optional
  - name: diff-only
    type: api                   # one model call through LiteLLM
    model: openai/gpt-5
    prompt: judges/diff.md      # optional; defaults to the shipped prompt
    api_key_env: MY_OPENAI_KEY  # optional; default is the provider's usual variable
    limits: { timeout_minutes: 10 }   # optional; falls back to the Experiment's
    compare: { max_pairs: 12 }  # optional; also compare pairs of Trials (off when left out)
merge_judge: diff-only          # optional; the Judge that merges Findings (default: the first)
judge_guidance: guidance.md     # optional; added to every judging prompt (see judging.md)
insights:                       # optional; the model that writes insights.html (default: the merge Judge)
  type: api                     # api (the default), claude or copilot
  model: openrouter/anthropic/claude-opus-5-5
```

A settings file with missing or wrong fields is rejected before anything
runs, with every problem named.

## The insights writer

`insights` names the model that writes `insights.html` (see
[report.md](report.md#the-story-insightshtml)). It takes a Judge's fields but
`name`, `prompt` and `compare`: `type` (`api` when left out), `model`,
`effort` (agents only), `api_key_env` (`api` only) and `limits`. Left out,
the merge Judge writes it; with no Judges and no `insights`, there is no page.
The writer is not judging, so the same model family as the builders is fine;
pick one that writes plainly.

## Denied tools

`disallowed_tools` names tools an agent may not use. A Variant's own list
replaces the Experiment's, and the Experiment's applies to Agent Judges too.
When neither names one, Claude Code is denied `ScheduleWakeup` and
`CronCreate`, and the Copilot CLI nothing. A Trial has no one to wake it, and
a pending wakeup keeps the agent running, idle, long after its work is done:
in one Experiment, stale wakeups kept Trials running 13 to 25 minutes past
their last real step. `disallowed_tools: []` allows every tool.

Claude Code is given the list as `--disallowedTools`, which takes Claude
Code's tool names and rules such as `Bash(git push:*)`; the Copilot CLI as one
`--deny-tool` each, which takes rules such as `shell(git push)`.

## Named Checks

`checks` can be one command, or a list of named Checks, each with its own
result:

```yaml
checks:
  - name: lint                  # letters, digits, . _ -; each name once
    command: pnpm lint
  - name: api
    command: pnpm test:api
  - name: ui
    command: pnpm test:ui
```

Every Check runs, in order, even after one fails, each with the Experiment's
`timeout_minutes`. A Trial's `measurements.json` keeps the result for the
checks as a whole (they pass only when every Check passes) and adds one per
Check: its name, command, whether it passed, exit code, whether it timed out,
and how long it took. Each Check's output is in `checks/<name>.log` beside
`checks.log`. A `checks` string is one Check named `checks`, and works as it
always has. Judges are told each Check's result; an API Judge is sent each
Check's output, cut to its end.

## The environment

Every process build-bench starts for an Experiment inherits the shell it was
started from, so a build can run on a different Node or Python than the base
commit pins. `env` sets variables for all of them: `runtime_check`,
`pre_build`, `post_build`, `copy_setup`, `post_judge`, the checks, the building agents,
and Agent Judges in every judging step. Its `PATH` also decides which `claude` or `copilot` is
found and whose version is checked. build-bench's own `git` calls do not use
it.

```yaml
# Run everything on the runtimes mise pins in the repository.
env:
  PATH: $HOME/.local/share/mise/shims:${PATH}
runtime_check: node --version | grep -q '^v24\.'
```

- `$NAME` and `${NAME}` in a value are replaced from build-bench's own
  environment when the settings load. A name that is not set is a settings
  error, so a typo never becomes an empty `PATH` entry.
- For an agent, `env` is applied after build-bench clears the variables that
  would tie it to another session, and before it sets the config folder and
  the login, so `env` can never replace those (see
  [headless-trials.md](headless-trials.md#environment)).
- The settings file is copied into the results folder as written, so `env`
  must not hold secrets. Keep keys in the shell, as the logins below are.

`runtime_check` is one shell command that fails when the runtime is wrong. It
runs in the workspace before `pre_build`, for every Trial and for the checks
on the base commit. When it fails, the Trial fails before any agent starts,
with the end of what the command wrote to stderr as the reason. `judge` runs
it again before the checks, in the folder they will run in, after
`copy_setup`, because `judge` may be started from a different shell than
`run`. There a failure records the checks as not run, with the reason; the
Trial is still judged. It does not run before Judges.

## Where the checks run

By default `judge` runs `checks` in a throwaway copy of each Trial's
workspace, so the workspace itself never changes. A project whose setup
depends on the folder it is in can fail there for reasons that have nothing to
do with the build: Docker Compose names its project after the folder, so the
copy starts a second database on the port the Trial's own already holds, and
mise only trusts the folder it was told to trust.

Two settings deal with this:

- `checks_in_place: true` runs the checks in the Trial's own workspace. Before
  they start, build-bench saves every file git tracks and every untracked file
  git does not ignore. Afterwards it puts those back and removes untracked
  files the checks added. Files git ignores (build output, caches) stay as the
  checks left them. If the workspace cannot be put back, `judge` prints why,
  saves the reason in the Trial's `measurements.json`, does not judge that
  Trial, and exits with code 1. `judge --fresh` keeps that measurement too:
  delete it by hand to measure the Trial again once the workspace is fixed.
- `copy_setup` is a list of commands run in order in every throwaway copy
  before it is used: the checks copy, and each Agent Judge's copy for the
  find, check and compare steps. They do not run in the Trial's own workspace
  or in the merge step's empty folder. Each is told the path of the Trial's
  own workspace in `BUILD_BENCH_WORKSPACE`, and a name for the copy in
  `BUILD_BENCH_COPY` (`trial-3fa9c1`, say) that no other copy in use at the
  same time has. If one fails in the checks copy,
  the checks are recorded as not run, with the reason. If one fails in a
  Judge's copy, that judging step fails with the reason and no agent starts;
  the next `judge` tries it again. Its output is in `checks.log`, or beside
  the Judge's own output as `<judge>.copy_setup.log`.

```yaml
# mise refuses to run in a folder it has not been told to trust.
copy_setup:
  - mise trust

# Or: the checks reuse the database the Trial's own workspace started.
checks_in_place: true
```

```yaml
# Give each copy its own Compose project, so copies in use at once never share one.
copy_setup:
  - echo "COMPOSE_PROJECT_NAME=$BUILD_BENCH_COPY" > .env
```

Neither setting undoes what the checks change outside the folder: rows written
to a database the Trial started, containers, files elsewhere on the machine.
`post_judge` can stop what they started; see
[Cleaning up after judging](#cleaning-up-after-judging).

## Cleaning up after a Trial

`post_build` is a list of commands run in each Trial's workspace once the
Trial ends: after the agent and the diffs, after a failed `pre_build`, after a
crash, and after Ctrl+C stops it. Use it to stop what `pre_build` or the agent
started outside the folder, such as containers and the ports and networks they
hold, so Trials running at once or one after another do not pile them up.

```yaml
pre_build: [docker compose up -d --wait]
post_build: [docker compose down -v --remove-orphans]
```

- Every step runs, even after one fails, so each gets its chance to clean up.
  Write them so they succeed when there is nothing to stop.
- A second Ctrl+C kills the agents at once but does not cut a Trial's
  steps short; `run` waits for the Trials' teardowns to finish.
- A failing step does not change how the Trial ended. `run` prints a
  `[warn]` line, and `status.json` keeps the first failure as
  `post_build_failure`. The output is in `post_build.log` and the time in
  `timings.json` as `post_build_seconds`, which is not part of the Trial's time.
- It also runs in the base commit's workspace after the checks there (its
  output is in `base-checks.log`).
- It runs before `judge`, so checks that need what `pre_build` started must
  start it again: in `copy_setup`, or in the checks themselves with
  `checks_in_place: true`. `post_judge` stops it once `judge` is done.
- A run killed outright (not stopped with Ctrl+C) skips it; clean up by hand
  before `run --resume` or `clean`.

## Cleaning up after judging

`post_judge` is a list of commands run in every folder `judge` ran commands in,
once it is done with that folder: the checks' throwaway copy (or the Trial's
own workspace with `checks_in_place: true`), and each Agent Judge's copy in
the find, check and compare steps. Use it to stop what `copy_setup`, the
checks or an Agent Judge started outside the folder, such as containers, so
Judges running at once or one after another do not pile them up. It does not
run for API Judges or in the merge step's empty folder, where nothing runs.

```yaml
copy_setup:
  - echo "COMPOSE_PROJECT_NAME=$BUILD_BENCH_COPY" > .env
  - docker compose up -d --wait
checks: npm test
post_judge: [docker compose down -v --remove-orphans]
```

- It runs however the step ended: after the checks or the Judge, after a
  failed `copy_setup`, after a Judge that failed or ran out of time, and after
  Ctrl+C stops `judge`. It runs in the copy before the copy is removed, so
  the files `docker compose down` reads are still there.
- It is told the same `BUILD_BENCH_WORKSPACE` and `BUILD_BENCH_COPY` as
  `copy_setup`. In the Trial's own workspace (`checks_in_place: true`) there
  is no copy, so `BUILD_BENCH_COPY` is not set.
- Every step runs, even after one fails, so each gets its chance to clean up.
  Write them so they succeed when there is nothing to stop.
- A failing step does not change a result: the checks, Verdict, Defect check
  or Comparison still counts, and `judge`'s exit code is not changed. `judge`
  prints a `[warn]` line, and the first failure is kept as
  `post_judge_failure`, under `checks` in `measurements.json` or in the
  Judge's saved record.
- Its output is in `checks.log` for the checks, and beside the Judge's own
  output for a Judge: `verdicts/<judge>.post_judge.log`,
  `defect-checks/<judge>.post_judge.log`, and
  `comparisons/<judge>/<trial>__<trial>.build-<n>.post_judge.log`, one per build.
- Changing it does not make the checks run again: it cleans up and changes
  no result.
- A `judge` killed outright (not stopped with Ctrl+C) skips it; clean up by
  hand.

## Changing the base commit

Some Experiments need a base that is not in the history: an old commit with
its skills taken out, so each Variant gets only its own `skills`, or with a
newer commit's skills. `base_changes` describes how the base differs from the
commit `base` names, and build-bench makes that commit itself:

```yaml
base: ced0d1966
base_changes:
  # Take out every skill folder, keeping the files beside them.
  remove: [".claude/skills/*/*"]
  # Or: make .claude/skills what it is in a newer commit.
  overlay:
    - { from: 9d2e41c, path: .claude/skills }
```

- `remove` is a list of git pathspecs, read as `git ls-files` reads them (`*`
  also matches `/`). Each takes the files it matches out of the named commit;
  one that matches none is a settings error.
- `overlay` makes each `path`, a file or a folder, exactly what it is in the
  commit `from` names: its files there are added or replaced, and files under
  it that only the base has are taken out. A file in the base where `path`
  needs a folder is replaced by it. The path must be in `from`: to take a path
  out, use `remove`. Overlays apply after `remove`, in order.
- Loading the settings only checks `base_changes`; `run` makes the commit.
  Other commands write nothing to the target repository, except that `judge`
  makes a base again when the repository no longer has it (below).
- The base commit build-bench makes has the named commit as its only parent,
  so a Trial's clone holds the base's history and the changed files, and no
  commit past the base: an overlay never lets the agent read the finished
  work. It is made from git's objects in a private index; your checkout and
  its index are not touched.
- The same settings make the same commit every time, on any machine: it takes
  the named commit's author, committer and dates, and `GIT_*` variables that
  change how git reads pathspecs are ignored. Name `from` by a commit rather than a
  branch to keep it that way; if the branch moves and the path changed, the
  base changes too.
- Each base it makes is kept as `refs/build-bench/bases/<sha>` in the target
  repository, so git never prunes one that results still name (`judge`
  rebuilds a cleaned Trial from it, and makes it again from `experiment.json`
  when the repository no longer has it). These are not branches, and a plain `git
  push` does not send them. To delete them once no results need them:
  `git for-each-ref --format='delete %(refname)' refs/build-bench | git update-ref --stdin`.
- `experiment.json` saves the made commit as `base_sha` and, as `base_changes`,
  the commit `base` names (`commit`), what was removed, and each overlay with
  the commit it came from.
- `run --resume` stops before building anything when the settings now give a
  different base commit from the one the results folder's Trials were built
  from, so one folder never mixes two bases.

## Checks on the base commit

Checks that fail on the base commit fail in every Trial, whatever it builds,
so they cannot tell one Variant from another. When `checks` is set, `run`
therefore starts by running `pre_build` and then `checks` in a clone of the
base commit (after `runtime_check`), and saves a result per Check in
`base-checks.json`. What happens next depends on `check_base`:

- `true` (the default): if any Check fails, `run` stops before any Trial is
  built, names the Checks that failed, shows the end of the output and exits
  with code 2.
- `mark`: `run` says which Checks failed and builds anyway. In the report, a
  Check that failed on the base reads "fails on base" and is left out of every
  Variant's pass count, and a Check that passed on the base but failed in a
  Trial is flagged as a regression at the top of the report. Use it when one
  Check is known to fail for reasons the builds cannot fix.
- `false`: the checks are not run on the base commit. Use it when they are
  meant to fail there, for example when the base already holds failing tests
  for the build to make pass.

The whole output is in `base-checks.log` in the results folder. `run --resume`
reuses the saved result (one that passed, or with `mark` any) while the
Checks, `env` and `runtime_check` are unchanged, and runs the checks again
when one of them has changed.

## Logins and keys

Keys are read only from environment variables, never from the settings file,
and no results file holds one.

- `auth: subscription` reads `CLAUDE_CODE_OAUTH_TOKEN` (or `auth_env`). Make a
  long-lived token with `claude setup-token`.
- `auth: api-key` reads `ANTHROPIC_API_KEY` (or `auth_env`).
- An API Judge reads its provider's usual variable (for example
  `OPENAI_API_KEY`), or `api_key_env`. Claude Code Judges use the Experiment's
  login.
- The Copilot CLI finds its own login, so there is nothing to set: a token in
  `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN`, else the login
  `copilot login` saved in the system keychain, else the `gh` command's. An
  Experiment that uses only Copilot can leave `auth` out.

If a needed variable is missing, the command stops before the first Trial (or
the first Judge) and names it. The report says which login was used:
subscription rate limits can slow Trials down, so trust time less there.

[headless-trials.md](headless-trials.md) records exactly how a
Trial's agent is started and what each login does with a separate config
folder.

## Keeping Experiments in the repository they build

Commit the Experiment and let git ignore its results:

```
my-project/
  .benchrc                    # the default Experiment: repo: .
  .bench/
    prompts/  configs/  skills/   # committed
    results/                  # ignored: build-bench writes a `.gitignore` of `*` here
```

```sh
cd my-project && build-bench all
```

The repository's own `CLAUDE.md` does not reach the Trials through the results
folder, because Trial workspaces are kept elsewhere (see [trials.md](trials.md)).
Each Trial still reads the `CLAUDE.md` in its own clone, as part of what is
being built.

## Example Experiment

```
experiments/
  settings.yml
  prompts/build.md
  configs/plain/            # an empty folder: a Claude Code config with nothing in it
  configs/subagents/agents/ # e.g. agent definitions for a subagent setup
```

`settings.yml`:

```yaml
name: calc-mul
repo: ../calc
base: main
plan: .scratch/mul
checks: python3 -m pytest -q
concurrency: 2
auth: subscription
limits: { timeout_minutes: 20, max_budget_usd: 5 }
languages: [python]
variants:
  - name: haiku
    prompt: prompts/build.md
    model: claude-haiku-5-5
    effort: low
    config: configs/plain
    repeats: 2
  - name: sonnet
    prompt: prompts/build.md
    model: claude-sonnet-5-5
    effort: medium
    config: configs/plain
    repeats: 2
judges:
  - name: gpt
    type: copilot
    model: gpt-6.1-terra
  - name: sol
    type: api
    model: openrouter/openai/gpt-6.1-sol
```

`prompts/build.md`:

```markdown
Build the plan in {{plan}}. Work until every acceptance criterion is met,
tick each criterion in the plan as you finish it, and run the tests.
```

```sh
export CLAUDE_CODE_OAUTH_TOKEN=...   # from `claude setup-token`
export OPENROUTER_API_KEY=...
build-bench all experiments/settings.yml
open experiments/.bench/results/calc-mul/*/report.html
```
