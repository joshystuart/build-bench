"""`run`: build every Trial in its own clone and save what happened."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path

import yaml

from . import base as base_module
from .agent import COPILOT_LOGIN, STOPPED, AgentRequest, Agents, Headless
from .base import git
from .progress import Live
from .results import (
    Trial,
    mark_workspaces,
    new_workspaces,
    planned_trials,
    read_json,
    saved_trials,
    workspaces,
    write_json,
)
from .settings import CheckCommand, Settings

WARNING = """\
WARNING: build-bench starts coding agents with every permission check bypassed.
They run commands on this machine, as you, in your real home folder, without
asking. Each Trial works in its own clone with no git remote, but nothing else
is sandboxed. Only run Experiments whose prompts, plans and repositories you trust."""

#: How to stop a run, shown while Trials run.
HOW_TO_STOP = "Ctrl+C stops the run; `build-bench run --resume` finishes it later."


class RunError(Exception):
    pass


def in_parallel(work, items: list, concurrency: int, agent: Agents, say) -> None:
    """Call `work` on each item, `concurrency` at a time.

    On Ctrl+C no more items start, the running agents are stopped, and each
    `work` call still returns and saves why it ended; then KeyboardInterrupt
    is raised again. Another Ctrl+C while waiting kills the agents at once.
    """
    pool = ThreadPoolExecutor(max_workers=concurrency)
    futures = [pool.submit(work, item) for item in items]
    try:
        _wait(futures)
    except KeyboardInterrupt:
        for future in futures:
            future.cancel()
        agent.stop()
        told = False
        while True:
            try:
                if not told:
                    told = True
                    say("Stopping: waiting for the agents to end (Ctrl+C again to kill them now)…")
                _wait(futures)
                break
            except KeyboardInterrupt:
                agent.stop(now=True)
        pool.shutdown()
        raise
    pool.shutdown()
    for future in futures:
        future.result()


def _wait(futures: list) -> None:
    # In short waits, not one long one: a Ctrl+C cannot interrupt a thread
    # blocked on a lock everywhere, but it is seen between two waits.
    while wait(futures, timeout=0.2).not_done:
        pass


def preflight(settings: Settings, agents: Agents) -> dict[str, str]:
    """Check what must hold before the first agent starts; return each agent's version."""
    versions = {}
    for kind in settings.agents(judges=False):
        agent = agents.of(kind)
        try:
            versions[kind] = agent.version()
        except (FileNotFoundError, RuntimeError) as error:
            raise RunError(str(error)) from None
        pin = settings.version_pin(kind)
        if pin and versions[kind] != pin:
            raise RunError(f"{agent.name} {versions[kind]} is installed but the settings pin {pin}")
    return versions


def secrets(settings: Settings) -> list[str]:
    """Every login value an agent may be handed, so none is left in a saved file."""
    names = [settings.auth_variable] if settings.auth else []
    return [os.environ[n] for n in [*names, *COPILOT_LOGIN] if os.environ.get(n)]


def inherited_instructions(folder: Path) -> list[Path]:
    """CLAUDE.md files above the workspaces, which Claude Code loads like the repo's own."""
    found = []
    for parent in [folder, *folder.parents]:
        for name in ("CLAUDE.md", "CLAUDE.local.md"):
            if (parent / name).is_file():
                found.append(parent / name)
    return found


def save_skills(settings: Settings, folder: Path) -> None:
    """Copy each Variant's skills into the results folder the first time it runs there.

    Trials take their skills from this copy, so a resumed Experiment runs the
    same skills as its first Trials even if the originals have changed since.
    """
    for variant in settings.variants:
        saved = folder / "skills" / variant.name
        if not variant.skills or saved.exists():
            continue
        for skill in variant.skills:
            # Links are followed, so the copy holds what they pointed at.
            shutil.copytree(skill, saved / skill.name)


def make_base(settings: Settings) -> None:
    """Make the base commit `base_changes` describes, and use it from here on."""
    if settings.base_changes is None or settings.made_base is not None:
        return
    assert settings.base_sha is not None
    try:
        made = base_module.make(settings.repo, settings.base_sha, settings.base_changes)
    except RuntimeError as error:
        raise RunError(f"base_changes: could not make the base commit: {error}") from error
    if made is not None:
        settings.made_base = made
        settings.base_sha = made.sha


def start_folder(settings: Settings, folder: Path, versions: dict[str, str]) -> None:
    """Save the Experiment's own files the first time a results folder is used.
    Raises RunError when the folder's Trials were built from another base commit."""
    built_from = (read_json(folder / "experiment.json") or {}).get("base_sha")
    if built_from and built_from != settings.base_sha:
        raise RunError(
            f"the settings now give the base commit {str(settings.base_sha)[:12]}, but "
            f"this results folder's Trials were built from {built_from[:12]}: `base` or "
            "`base_changes` changed, or a ref they name moved. Put them back, or run "
            "without --resume to start a new results folder."
        )
    save_skills(settings, folder)
    if (folder / "experiment.json").exists():
        experiment = read_json(folder / "experiment.json")
        for kind, version in versions.items():
            seen = experiment.setdefault(f"{kind}_versions", [])
            if version not in seen:
                seen.append(version)
        write_json(folder / "experiment.json", experiment)
        return
    assert settings.path is not None
    shutil.copyfile(settings.path, folder / "settings.yml")
    if settings.plan is not None:
        shutil.copytree(settings.plan, folder / "plan", symlinks=True)
    write_json(
        folder / "experiment.json",
        {
            "name": settings.name,
            "settings_file": str(settings.path),
            "repo": str(settings.repo),
            "base": settings.base,
            "base_sha": settings.base_sha,
            **({"base_changes": settings.made_base.saved()} if settings.made_base else {}),
            "plan": settings.plan_rel,
            "workspaces": str(new_workspaces(folder)),
            "auth": settings.auth,
            **{f"{kind}_version": version for kind, version in versions.items()},
            **{f"{kind}_versions": [version] for kind, version in versions.items()},
            "started_at": time.time(),
            # The parsed settings as data; the file never holds secrets, only
            # the names of the variables that do.
            "settings": yaml.safe_load(settings.path.read_text()),
        },
    )


def run(
    settings: Settings,
    folder: Path,
    *,
    agent: Agents | None = None,
    say=print,
    live: bool = False,
) -> list[Trial]:
    """Build every missing or failed Trial. Returns the Trials that failed.

    With `live`, a progress display is redrawn below the printed lines while
    the Trials run; it needs a terminal.
    """
    agent = agent or Agents(settings.env)
    versions = preflight(settings, agent)
    say(WARNING)
    make_base(settings)
    start_folder(settings, folder, versions)
    mark_workspaces(folder)
    inherited = inherited_instructions(workspaces(folder) or folder)
    if inherited:
        say(
            "WARNING: Claude Code also reads instruction files in folders above a Trial's\n"
            "workspace, so these reach every Trial. Move them:\n"
            + "\n".join(f"  {p}" for p in inherited)
        )

    planned = planned_trials(settings, folder)
    todo = [t for t in planned if not t.finished]
    skipped = len(planned) - len(todo)
    if skipped:
        say(f"Skipping {skipped} finished Trial(s).")
    if todo:
        check_base(settings, folder, say)

    lock = threading.Lock()
    display = Live(settings, planned, todo, hint=HOW_TO_STOP) if live and todo else None
    # With the display on, lines print above it instead of through it.
    tell = display.say if display else say
    if todo and not display:
        say(HOW_TO_STOP)

    def one(trial: Trial) -> None:
        with lock:
            tell(f"[start] {trial.id}")
        status = build_trial(settings, folder, trial, agent, versions)
        with lock:
            if status["status"] == "finished":
                tell(f"[done]  {trial.id} finished in {_minutes(status['agent_seconds'])}")
            else:
                tell(f"[fail]  {trial.id} {status['reason']}")
            if status.get("post_build_failure"):
                tell(f"[warn]  {trial.id} {status['post_build_failure']}")

    with display or nullcontext():
        in_parallel(one, todo, settings.concurrency, agent, tell)

    record_overlap(folder)
    return [t for t in planned_trials(settings, folder) if not t.finished]


def checks_in(settings: Settings, cwd: Path) -> tuple[dict, dict[str, str]]:
    """Run every Check in `cwd`, in order, even after one fails. Returns what
    happened, for the checks as a whole and for each Check, and each Check's output."""
    each, outputs = [], {}
    for check in settings.named_checks:
        result, outputs[check.name] = _run_check(settings, check, cwd)
        each.append(result)
    failed = [c for c in each if not c["passed"]]
    whole = {
        "ran": True,
        "command": settings.checks_command,
        "passed": not failed,
        "exit_code": failed[0]["exit_code"] if failed else 0,
        "timed_out": any(c["timed_out"] for c in each),
        "seconds": round(sum(c["seconds"] for c in each), 3),
        "checks": each,
    }
    return whole, outputs


def checks_output(settings: Settings, outputs: dict[str, str]) -> str:
    """Every Check's output as one log: a single Check's as it is, several each
    under the command that wrote it."""
    if len(outputs) == 1:
        return next(iter(outputs.values()))
    commands = {c.name: c.command for c in settings.named_checks}
    return "".join(f"$ {commands.get(name, name)}\n{text}" for name, text in outputs.items())


def _run_check(settings: Settings, check: CheckCommand, cwd: Path) -> tuple[dict, str]:
    timeout = settings.limits.timeout_minutes
    started = time.time()
    try:
        done = subprocess.run(
            check.command,
            shell=True,
            cwd=cwd,
            env=settings.environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout * 60 if timeout else None,
        )
        output, code = done.stdout, done.returncode
    except subprocess.TimeoutExpired as error:
        output, code = error.stdout or b"", None
    result = {
        "name": check.name,
        "command": check.command,
        "passed": code == 0,
        "exit_code": code,
        "timed_out": code is None,
        "seconds": round(time.time() - started, 3),
    }
    return result, output.decode(errors="replace")


def run_steps(name: str, steps: list[str], cwd: Path, out, env: dict | None = None) -> str | None:
    """Run shell `steps` in order in `cwd`, writing each and its output to `out`.
    Returns why one failed, naming the setting `name`, or None when all passed."""
    for step in steps:
        out.write(f"$ {step}\n")
        out.flush()
        done = subprocess.run(step, shell=True, cwd=cwd, stdout=out, stderr=out, env=env)
        if done.returncode != 0:
            return f"{name}: `{step}` exited with code {done.returncode}"
    return None


def tear_down(name: str, steps: list[str], cwd: Path, log: Path, env: dict) -> str | None:
    """Run every teardown step in `cwd`, even after one fails, so each gets its
    chance to stop what it owns. Writes them and their output to `log`; returns
    why the first failed, naming the setting `name`, or None when all passed (or
    there are none).

    Each step runs in its own session, so the Ctrl+C that kills the agents at
    once does not also cut a teardown short and leave its containers running."""
    if not steps or not cwd.is_dir():
        return None
    first = None
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as out:
        for step in steps:
            out.write(f"$ {step}\n")
            out.flush()
            done = subprocess.run(
                step,
                shell=True,
                cwd=cwd,
                stdout=out,
                stderr=out,
                env=env,
                start_new_session=True,
            )
            if done.returncode != 0 and first is None:
                first = f"{name}: `{step}` exited with code {done.returncode}"
    return first


def runtime_problem(settings: Settings, cwd: Path, out) -> str | None:
    """Run `runtime_check` in `cwd`, writing it and its output to `out`. Returns why
    it failed, ending with the end of what it wrote to stderr, or None."""
    if not settings.runtime_check:
        return None
    out.write(f"$ {settings.runtime_check}\n")
    out.flush()
    done = subprocess.run(
        settings.runtime_check,
        shell=True,
        cwd=cwd,
        env=settings.environment(),
        stdout=out,
        stderr=subprocess.PIPE,
    )
    said = done.stderr.decode(errors="replace")
    out.write(said)
    if done.returncode == 0:
        return None
    tail = [line.strip() for line in said.strip().splitlines()[-3:] if line.strip()]
    reason = f"runtime_check: `{settings.runtime_check}` exited with code {done.returncode}"
    return reason + (f": {' | '.join(tail)}" if tail else "")


def settings_key(settings: Settings, fields: list[str]) -> str:
    """A short hash of some of the settings, saved beside a result so it is
    reused only while they stay the same."""
    chosen = settings.model_dump(mode="json", include=set(fields))
    chosen["checks"] = [c.model_dump() for c in settings.named_checks]
    text = json.dumps({k: chosen.get(k) for k in sorted([*fields, "checks"])})
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def base_checks_key(settings: Settings) -> str:
    """What the checks on the base commit depend on, besides the commit itself."""
    return settings_key(settings, ["env", "runtime_check"])


#: How many lines of a failing base check's output the error shows.
BASE_LOG_LINES = 20


def check_base(settings: Settings, folder: Path, say=print) -> None:
    """Make sure `pre_build` and `checks` pass on the base commit, before any Trial
    is paid for: checks that fail there fail in every Trial, whatever it builds.

    The result is saved in `base-checks.json`, so a resumed run does not repeat a
    check that passed. Raises RunError when the base fails.
    """
    if not settings.checks or settings.check_base is False:
        return
    key = base_checks_key(settings)
    saved = read_json(folder / "base-checks.json") or {}
    if saved.get("settings_key") == key and (saved.get("passed") or settings.check_base == "mark"):
        return
    # Saved before the key was: reused as it was then, while nothing new is set.
    if (
        "settings_key" not in saved
        and saved.get("passed")
        and saved.get("command") == settings.checks_command
        and not settings.env
        and not settings.runtime_check
    ):
        return
    say(f"Running the checks (`{settings.checks_command}`) on the base commit…")
    log = folder / "base-checks.log"
    home = (workspaces(folder) or folder) / "base"
    repo = home / "repo"
    if home.exists():
        shutil.rmtree(home)
    result: dict = {}
    try:
        make_workspace(settings, folder, repo)
        with log.open("w") as out:
            failure = runtime_problem(settings, repo, out) or run_steps(
                "pre_build", settings.pre_build, repo, out, env=settings.environment()
            )
        if failure:
            result = {"ran": False, "passed": False, "reason": failure}
        if not result:
            result, outputs = checks_in(settings, repo)
            result["command"] = settings.checks_command
            with log.open("a") as out:
                if len(outputs) == 1:
                    out.write(f"$ {settings.checks_command}\n")
                out.write(checks_output(settings, outputs))
    finally:
        torn = tear_down("post_build", settings.post_build, repo, log, settings.environment())
        shutil.rmtree(home, ignore_errors=True)
    if torn:
        say(f"WARNING: {torn} in the base commit's workspace; see {log}")
    _redact_file(log, secrets(settings))
    write_json(
        folder / "base-checks.json", {**result, "base_sha": settings.base_sha, "settings_key": key}
    )
    if result["passed"]:
        say("The checks pass on the base commit.")
        return
    failing = [c for c in result.get("checks") or [] if not c["passed"]]
    if settings.check_base == "mark":
        if not result["ran"]:
            say(f"The checks could not run on the base commit: {result['reason']}.")
        elif len(failing) == 1:
            say(f"The check `{failing[0]['name']}` fails on the base commit; the report marks it.")
        else:
            names = ", ".join(f"`{c['name']}`" for c in failing)
            say(f"The checks {names} fail on the base commit; the report marks them.")
        return
    if not result["ran"]:
        why = f"{result['reason']} on the base commit"
    elif not settings.one_checks_command:
        named = [f"`{c['name']}` (`{c['command']}`)" for c in failing]
        why = (
            f"the check {named[0]} fails"
            if len(named) == 1
            else f"the checks {', '.join(named)} fail"
        ) + " on the base commit"
    elif result["timed_out"]:
        why = f"the checks (`{settings.checks_command}`) timed out on the base commit"
    else:
        why = (
            f"the checks (`{settings.checks_command}`) fail on the base commit "
            f"with exit code {result['exit_code']}"
        )
    tail = log.read_text(errors="replace").splitlines()[-BASE_LOG_LINES:]
    raise RunError(
        f"{why}, so no Trial could pass them. Nothing was built.\n"
        + "".join(f"  {line}\n" for line in tail)
        + f"The whole output is in {log}\n"
        "Fix the checks on this machine, set `check_base: mark` to build anyway and have "
        "the report mark them, or set `check_base: false` to build anyway."
    )


def _minutes(seconds: float | None) -> str:
    seconds = seconds or 0
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def build_trial(
    settings: Settings, folder: Path, trial: Trial, agents: Agents, versions: dict[str, str]
) -> dict:
    variant = next(v for v in settings.variants if v.name == trial.variant)
    agent = agents.of(variant.agent)
    if trial.folder.exists():
        # A failed Trial is run again from nothing, never patched up.
        shutil.rmtree(trial.folder)
    if trial.home.exists():
        shutil.rmtree(trial.home)
    trial.folder.mkdir(parents=True)
    status = {
        "trial": trial.id,
        "variant": trial.variant,
        "repeat": trial.repeat,
        "status": "running",
        "reason": None,
        "agent": variant.agent,
        "agent_version": versions[variant.agent],
        # Kept under its first name too, which older reports read.
        "claude_version": versions.get("claude") if variant.agent == "claude" else None,
        "auth": settings.auth if variant.agent == "claude" else None,
        "agent_seconds": None,
    }
    write_json(trial.folder / "status.json", status)
    try:
        status.update(_build(settings, folder, trial, agent))
    except Exception as error:  # noqa: BLE001 - any surprise fails this Trial only
        status.update(status="failed", reason=f"crashed: {type(error).__name__}: {error}")
    # However the Trial ended, even when stopped: what pre_build started stops here.
    started = time.time()
    torn = tear_down(
        "post_build",
        settings.post_build,
        trial.workspace,
        trial.folder / "post_build.log",
        settings.environment(),
    )
    if settings.post_build and trial.workspace.is_dir():
        timings = read_json(trial.folder / "timings.json") or {}
        timings["post_build_seconds"] = time.time() - started
        write_json(trial.folder / "timings.json", timings)
    # It does not fail the Trial (the build is what it is), but it is kept and told.
    status["post_build_failure"] = torn
    if status["status"] != "finished" and agent.stopped:
        # Whatever broke (a pre_build step or git also got the Ctrl+C), the
        # stop is why; the Trial runs again on resume.
        status.update(status="failed", reason=STOPPED)
    _redact(trial.folder, secrets(settings))
    write_json(trial.folder / "status.json", status)
    return status


def _build(settings: Settings, folder: Path, trial: Trial, agent: Headless) -> dict:
    variant = next(v for v in settings.variants if v.name == trial.variant)
    repo = trial.workspace
    config = trial.home / "config"
    make_workspace(settings, folder, repo)
    if variant.config is not None:
        shutil.copytree(variant.config, config, symlinks=True)
    else:
        config.mkdir(parents=True)
    if (folder / "skills" / variant.name).is_dir():
        skills = config / "skills"
        if variant.config is not None and skills.is_symlink():
            # Copy what the link points at, so the Variant's skills never land in it.
            # Resolved from the original config, where a relative link still works.
            target = (variant.config / "skills").resolve()
            skills.unlink()
            shutil.copytree(target, skills, symlinks=True)
        shutil.copytree(folder / "skills" / variant.name, skills, dirs_exist_ok=True)

    pre_build_seconds = 0.0
    with (trial.folder / "pre_build.log").open("w") as log:
        # A wrong runtime stops the Trial before an agent is paid for.
        failure = runtime_problem(settings, repo, log)
        if failure:
            return {"status": "failed", "reason": failure}
        for step in settings.pre_build:
            if agent.stopped:
                return {"status": "failed", "reason": STOPPED}
            log.write(f"$ {step}\n")
            log.flush()
            started = time.time()
            done = subprocess.run(
                step, shell=True, cwd=repo, stdout=log, stderr=log, env=settings.environment()
            )
            pre_build_seconds += time.time() - started
            if done.returncode != 0:
                write_json(trial.folder / "timings.json", {"pre_build_seconds": pre_build_seconds})
                return {
                    "status": "failed",
                    "reason": f"pre_build: `{step}` exited with code {done.returncode}",
                }

    prompt = variant.prompt.read_text().replace("{{plan}}", settings.plan_rel or "")
    (trial.folder / "prompt.md").write_text(prompt)
    request = AgentRequest(
        prompt=prompt,
        cwd=repo,
        config_dir=config,
        model=variant.model,
        effort=variant.effort,
        session_id=str(uuid.uuid4()),
        stdout_path=trial.folder / "stream.jsonl",
        stderr_path=trial.folder / "stderr.log",
        auth=settings.agent_login(variant.agent),
        timeout_minutes=settings.limits.timeout_minutes,
        max_budget_usd=settings.limits.max_budget_usd,
        disallowed_tools=settings.denied_tools(variant.agent, variant),
    )
    result = agent.start(request)
    write_json(
        trial.folder / "timings.json",
        {
            "pre_build_seconds": pre_build_seconds,
            "agent_seconds": result.seconds,
            "agent_started_at": result.started_at,
            "agent_ended_at": result.ended_at,
            "session_id": request.session_id,
        },
    )
    save_transcript(agent, request, trial.folder / "transcript")
    if result.summary is not None:
        (trial.folder / "summary.md").write_text(result.summary)
    save_diffs(settings, folder, trial)
    if result.failure:
        return {"status": "failed", "reason": result.failure, "agent_seconds": result.seconds}
    if not (trial.folder / "diff.patch").read_text().strip():
        elsewhere = branches_ahead(repo)
        if elsewhere:
            name, ahead = elsewhere[0]
            return {
                "status": "failed",
                "reason": f"the build left its work on the branch `{name}` ({ahead} commit(s) "
                "past the checked-out one), so its diff is empty",
                "agent_seconds": result.seconds,
            }
    return {"status": "finished", "agent_seconds": result.seconds}


def branches_ahead(repo: Path) -> list[tuple[str, int]]:
    """Local branches with commits the checked-out work does not have, and how
    many, the furthest ahead first."""
    found = []
    for name in git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines():
        ahead = int(git(repo, "rev-list", "--count", f"HEAD..refs/heads/{name}"))
        if ahead:
            found.append((name, ahead))
    return sorted(found, key=lambda b: -b[1])


def make_workspace(settings: Settings, folder: Path, repo: Path, base: str | None = None) -> None:
    """A repository holding only the base commit and its history, with no remote,
    and the plan copied in. Nothing past the base (later commits, branches, tags,
    reflogs) is fetched, so the agent cannot read the finished work."""
    repo.mkdir(parents=True)
    git(repo, "init", "--quiet")
    base = base or settings.base_sha or settings.base
    # Fetching a commit that is not a branch tip needs protocol v2 (git >= 2.26).
    git(
        repo,
        "-c",
        "protocol.version=2",
        "fetch",
        "--quiet",
        "--no-tags",
        str(settings.repo),
        f"{base}:refs/heads/build-bench",
    )
    git(repo, "checkout", "--quiet", "build-bench")
    if settings.plan_rel:
        shutil.copytree(folder / "plan", repo / settings.plan_rel, dirs_exist_ok=True)


def save_transcript(agent: Headless, request: AgentRequest, into: Path) -> None:
    main, subagents = agent.transcript(request)
    if main is None:
        return
    into.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(main, into / "main.jsonl")
    if subagents is not None:
        shutil.copytree(subagents, into / "subagents")


def save_diffs(settings: Settings, folder: Path, trial: Trial) -> None:
    """Everything that differs from the base commit, committed or not, as one diff.

    Files git ignores are left out. The plan folder is diffed on its own, against
    the copy saved when the Experiment started.
    """
    repo = trial.workspace
    base = settings.base_sha or settings.base
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        if (repo / ".git" / "index").exists():
            shutil.copyfile(repo / ".git" / "index", index)
        env = {"GIT_INDEX_FILE": str(index)}
        git(repo, "add", "--all", env=env)
        tree = git(repo, "write-tree", env=env).strip()
    # The plan is diffed on its own below, whether git tracks it or not.
    paths = ["--", ".", f":(exclude,literal){settings.plan_rel}"] if settings.plan_rel else []
    (trial.folder / "diff.patch").write_text(git(repo, "diff", base, tree, *paths))
    # Whole files on both sides, so measurements can see code around each change.
    (trial.folder / "diff-full.patch").write_text(git(repo, "diff", "-U100000", base, tree, *paths))

    plan_diff = ""
    if settings.plan_rel:
        # Both sides side by side in one folder, so the diff names short relative paths.
        with tempfile.TemporaryDirectory(prefix="build-bench-plan-") as tmp:
            after = "plan-after"
            shutil.copytree(folder / "plan", Path(tmp) / "plan", symlinks=True)
            if (repo / settings.plan_rel).is_dir():
                shutil.copytree(repo / settings.plan_rel, Path(tmp) / after, symlinks=True)
            plan_diff = subprocess.run(
                ["git", "diff", "--no-index", "--no-prefix", "plan", after],
                cwd=tmp,
                capture_output=True,
                text=True,
            ).stdout
        # Name both sides by the plan's path in the repository.
        header = re.compile(r"^(diff --git |--- |\+\+\+ )(.*)$", re.M)
        plan_diff = header.sub(
            lambda m: (
                m.group(1)
                + re.sub(
                    rf"(^| )(plan|{re.escape(after)})/",
                    lambda p: (
                        f"{p.group(1)}{'a' if p.group(2) == 'plan' else 'b'}/{settings.plan_rel}/"
                    ),
                    m.group(2),
                )
            ),
            plan_diff,
        )
    (trial.folder / "plan.diff").write_text(plan_diff)


def _redact(trial_folder: Path, hidden: list[str]) -> None:
    """Belt and braces: no saved file may hold a login's value."""
    top = [p for p in trial_folder.iterdir() if p.name != "workspace"]
    files = [f for p in top for f in ([p] if p.is_file() else p.rglob("*")) if f.is_file()]
    for path in files:
        _redact_file(path, hidden)


def _redact_file(path: Path, hidden: list[str]) -> None:
    hidden = [secret for secret in hidden if len(secret) >= 8]
    try:
        text = path.read_text()
    except (UnicodeDecodeError, OSError):
        return
    if any(secret in text for secret in hidden):
        for secret in hidden:
            text = text.replace(secret, "[redacted]")
        path.write_text(text)


def record_overlap(folder: Path) -> None:
    """Save, for each Trial, the most Trials whose agents were running at once during it."""
    spans = {}
    for trial in saved_trials(folder):
        timings = read_json(trial.folder / "timings.json") or {}
        if timings.get("agent_started_at") is not None:
            spans[trial] = (timings["agent_started_at"], timings["agent_ended_at"], timings)
    for trial, (start, end, timings) in spans.items():
        points = [start] + [s for s, _, _ in spans.values() if start <= s < end]
        timings["max_active"] = max(
            sum(1 for s, e, _ in spans.values() if s <= p < e) for p in points
        )
        write_json(trial.folder / "timings.json", timings)
