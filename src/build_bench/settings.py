"""Load and check an Experiment's settings file."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"

#: The environment variable each login type reads when the settings name none.
DEFAULT_AUTH_ENV = {
    "api-key": "ANTHROPIC_API_KEY",
    "subscription": "CLAUDE_CODE_OAUTH_TOKEN",
}


class SettingsError(Exception):
    """The settings file is unusable. ``problems`` names every problem found."""

    def __init__(self, problems: list[str]):
        super().__init__("\n".join(problems))
        self.problems = problems


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Limits(_Strict):
    timeout_minutes: float | None = Field(default=None, gt=0)
    max_budget_usd: float | None = Field(default=None, gt=0)


class Price(_Strict):
    """US dollars per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_write_5m: float | None = Field(default=None, ge=0)
    cache_write_1h: float | None = Field(default=None, ge=0)
    cache_read: float | None = Field(default=None, ge=0)


#: The coding agents build-bench can start.
AgentKind = Literal["claude", "copilot"]

#: Tools each agent is denied when the settings name none. A headless Trial
#: has no one to wake it, and a pending wakeup keeps it running, idle, long
#: after the work is done.
DEFAULT_DISALLOWED_TOOLS: dict[str, list[str]] = {
    "claude": ["ScheduleWakeup", "CronCreate"],
    "copilot": [],
}


class Variant(_Strict):
    name: str = Field(pattern=NAME_PATTERN)
    #: The agent that builds: Claude Code, or the GitHub Copilot CLI.
    agent: AgentKind = "claude"
    prompt: Path
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    config: Path | None = None
    skills: list[Path] = []
    repeats: int = Field(default=1, ge=1)
    #: Tools this Variant's agent may not use; replaces the Experiment's list.
    disallowed_tools: list[str] | None = None


class CheckCommand(_Strict):
    """One Check: a named command the project must pass."""

    name: str = Field(pattern=NAME_PATTERN)
    command: str


class Compare(_Strict):
    #: The most pairs of Trials this Judge compares, spread over the Variants.
    max_pairs: int = Field(ge=1)


class Judge(_Strict):
    name: str = Field(pattern=NAME_PATTERN)
    #: An Agent Judge (`claude` or `copilot`), or one model call (`api`).
    type: Literal["claude", "copilot", "api"]
    model: str
    prompt: Path | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    api_key_env: str | None = None
    limits: Limits | None = None
    #: Set to have this Judge also say which of two Trials is better. Off when left out.
    compare: Compare | None = None


class Writer(_Strict):
    """The model that writes insights.html's words: one call, or an agent."""

    type: Literal["claude", "copilot", "api"] = "api"
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    api_key_env: str | None = None
    limits: Limits | None = None

    def as_judge(self) -> Judge:
        """The same model as a Judge named `insights`, so it is asked as Judges are."""
        return Judge(name="insights", **self.model_dump())


class Overlay(_Strict):
    """Make `path` in the base commit what it is in the commit `from` names."""

    source: str = Field(alias="from")
    path: str

    @field_validator("source", mode="before")
    @classmethod
    def _as_text(cls, value: Any) -> Any:
        return str(value) if isinstance(value, int) else value


class BaseChanges(_Strict):
    """How the base commit differs from the one `base` names."""

    #: Git pathspecs of the files to take out.
    remove: list[str] = []
    #: Paths to make as other commits have them, after `remove`.
    overlay: list[Overlay] = []


class Settings(_Strict):
    name: str = Field(pattern=NAME_PATTERN)
    repo: Path
    base: str
    #: Makes the base commit from the one `base` names: see `make_base`.
    base_changes: BaseChanges | None = None
    plan: Path | None = None
    results: Path = Path(".bench/results")
    pre_build: list[str] = []
    #: Commands run in each Trial's workspace once it ends, however it ended, and
    #: in the base commit's after its checks: to stop what `pre_build` started.
    post_build: list[str] = []
    #: One command, or a list of named Checks.
    checks: str | list[CheckCommand] | None = None
    #: Run the checks in each Trial's own workspace, put back afterwards, not in a copy.
    checks_in_place: bool = False
    #: Commands run in every throwaway copy of a Trial before it is used.
    copy_setup: list[str] = []
    #: Commands run in every folder `judge` ran commands in (each copy, and the
    #: workspace with `checks_in_place`) once that step ends, however it ended:
    #: to stop what `copy_setup`, the checks or an Agent Judge started.
    post_judge: list[str] = []
    #: Variables for every process the Experiment's commands start; `$NAME` and
    #: `${NAME}` expand from build-bench's own environment when the settings load.
    env: dict[str, str] = {}
    #: A shell command that fails when the runtime is wrong; run before each build
    #: and before the checks.
    runtime_check: str | None = None
    #: Whether `run` first runs the checks on the base commit: `true` stops the run
    #: when any fails there, `mark` builds anyway and has the report mark it.
    check_base: bool | Literal["mark"] = True
    concurrency: int = Field(default=1, ge=1)
    #: Claude Code's login. Needed only when a Variant or Judge is Claude Code;
    #: the Copilot CLI finds its own login.
    auth: Literal["api-key", "subscription"] | None = None
    auth_env: str | None = None
    claude_version: str | None = None
    copilot_version: str | None = None
    limits: Limits = Limits()
    #: Tools no agent may use, Trials and Agent Judges alike; the default for
    #: each agent is in `DEFAULT_DISALLOWED_TOOLS`.
    disallowed_tools: list[str] | None = None
    languages: list[str] = []
    test_paths: list[str] = []
    ignore_paths: list[str] = []
    prices: dict[str, Price] = {}
    variants: list[Variant] = Field(min_length=1)
    judges: list[Judge] = []
    #: The Judge that merges Findings into Defects; the first Judge when not named.
    merge_judge: str | None = None
    #: A file whose text is added to every judging prompt, under its own heading.
    judge_guidance: Path | None = None
    #: The model that writes insights.html; the merge Judge when left out.
    insights: Writer | None = None

    # Filled in by load(), never read from the file.
    path: Path | None = Field(default=None, exclude=True)
    base_sha: str | None = Field(default=None, exclude=True)
    #: With `base_changes`: the commit `base` names and each change, with the commit
    #: each overlay came from, as saved in experiment.json.
    changed_base: dict | None = Field(default=None, exclude=True)
    plan_rel: str | None = Field(default=None, exclude=True)

    @field_validator("claude_version", "copilot_version", "base", mode="before")
    @classmethod
    def _as_text(cls, value: Any) -> Any:
        # YAML reads 2.1 as a number and an all-digit commit as an integer.
        return str(value) if isinstance(value, int | float) else value

    @property
    def folder(self) -> Path:
        assert self.path is not None
        return self.path.parent

    @property
    def named_checks(self) -> list[CheckCommand]:
        """Every Check, in order. A `checks` string is one Check named `checks`."""
        if isinstance(self.checks, str):
            return [CheckCommand(name="checks", command=self.checks)]
        return list(self.checks or [])

    @property
    def one_checks_command(self) -> bool:
        """`checks` is one command, not a list of named Checks."""
        return isinstance(self.checks, str)

    @property
    def checks_command(self) -> str | None:
        """The checks as one command line, as saved for the checks as a whole."""
        named = self.named_checks
        return " && ".join(c.command for c in named) if named else None

    @property
    def auth_variable(self) -> str:
        assert self.auth is not None
        return self.auth_env or DEFAULT_AUTH_ENV[self.auth]

    def agents(self, *, judges: bool) -> list[str]:
        """The agents the Variants start and, with `judges`, the Agent Judges too."""
        used: list[str] = [v.agent for v in self.variants]
        if judges:
            used += [j.type for j in self.judges if j.type != "api"]
        return list(dict.fromkeys(used))

    @property
    def merger(self) -> Judge | None:
        """The Judge that merges Findings into Defects: `merge_judge`, else the first."""
        named = [j for j in self.judges if j.name == self.merge_judge]
        return named[0] if named else next(iter(self.judges), None)

    @property
    def writer(self) -> Judge | None:
        """The model that writes insights.html: `insights`, else the merge Judge."""
        return self.insights.as_judge() if self.insights is not None else self.merger

    def version_pin(self, agent: str) -> str | None:
        return self.claude_version if agent == "claude" else self.copilot_version

    def agent_login(self, agent: str) -> tuple[str, str] | None:
        """The login to hand an agent: Claude Code's variable and its value. The
        Copilot CLI is handed none; it finds its own."""
        if agent != "claude":
            return None
        assert self.auth is not None
        return DEFAULT_AUTH_ENV[self.auth], os.environ[self.auth_variable]

    def environment(self) -> dict[str, str]:
        """The environment for the commands and agents the Experiment starts."""
        return {**os.environ, **self.env}

    def denied_tools(self, agent: str, variant: Variant | None = None) -> list[str]:
        """The tools an agent may not use: the Variant's list, else the
        Experiment's, else the agent's default."""
        if variant is not None and variant.disallowed_tools is not None:
            return variant.disallowed_tools
        if self.disallowed_tools is not None:
            return self.disallowed_tools
        return DEFAULT_DISALLOWED_TOOLS.get(agent, [])

    def judge_limits(self, judge: Judge) -> Limits:
        """A Judge's own limits win; anything it leaves out comes from the Experiment."""
        own = judge.limits or Limits()
        return Limits(
            timeout_minutes=own.timeout_minutes or self.limits.timeout_minutes,
            max_budget_usd=own.max_budget_usd or self.limits.max_budget_usd,
        )


#: The settings file the commands use when none is named.
DEFAULT_NAME = ".benchrc"


def find_default(start: Path) -> Path:
    """The nearest `.benchrc` in `start` or a folder above it."""
    for folder in [start, *start.parents]:
        if (folder / DEFAULT_NAME).is_file():
            return folder / DEFAULT_NAME
    raise SettingsError([f"no settings file given and no {DEFAULT_NAME} in {start} or above it"])


def load(path: str | Path) -> Settings:
    """Read the settings file, resolve its paths and check everything that can be checked."""
    path = Path(path).resolve()
    try:
        raw = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise SettingsError([f"{path}: file not found"]) from None
    except yaml.YAMLError as error:
        raise SettingsError([f"{path}: not valid YAML: {error}"]) from None
    if not isinstance(raw, dict):
        raise SettingsError([f"{path}: expected a mapping of settings"])

    try:
        settings = Settings.model_validate(raw)
    except ValidationError as error:
        errors = [e for e in error.errors() if not _other_branch(e, raw)]
        raise SettingsError([_describe(path, e) for e in errors]) from None

    settings.path = path
    problems = _check(settings)
    if problems:
        raise SettingsError([f"{path}: {p}" for p in problems])
    return settings


def _other_branch(error: Any, raw: dict) -> bool:
    """An error for the string form of `checks` when the file gives a list, or
    the other way round: only the form the file uses is worth naming. Of the
    two errors for a bad `check_base`, only one is kept."""
    loc = error["loc"]
    if loc and loc[0] == "check_base":
        return len(loc) > 1 and loc[1] != "bool"
    if len(loc) < 2 or loc[0] != "checks":
        return False
    return (loc[1] == "str") == isinstance(raw.get("checks"), list)


def _describe(path: Path, error: Any) -> str:
    # A union names the form it tried (`str`, `list[CheckCommand]`); leave that out.
    loc = [
        p for p in error["loc"] if not (isinstance(p, str) and (p in ("str", "bool") or "[" in p))
    ]
    where = ".".join(str(part) for part in loc) or "(top level)"
    message = error["msg"]
    if loc == ["check_base"]:
        message = "must be true, false or mark"
    elif error["type"] == "missing":
        message = "required field is missing"
    elif error["type"] == "extra_forbidden":
        message = "unknown field"
    return f"{path}: {where}: {message}"


def _check(s: Settings) -> list[str]:
    problems: list[str] = []
    folder = s.folder

    s.repo = (folder / s.repo).resolve()
    s.results = (folder / s.results).resolve()
    problems += _expand_env(s)
    if not (s.repo / ".git").exists():
        problems.append(f"repo: not a git repository: {s.repo}")
    else:
        s.base_sha = _commit(s.repo, s.base)
        if s.base_sha is None:
            problems.append(f"base: commit {s.base!r} not found in {s.repo}")
        elif s.base_changes is not None:
            try:
                problems += make_base(s, s.base_changes)
            except RuntimeError as error:
                problems.append(f"base_changes: {error}")

    if s.plan is not None:
        # The plan is copied to the same relative path inside each Trial's clone,
        # so it is named relative to the target repository.
        plan = (s.repo / s.plan).resolve()
        if not plan.is_dir():
            problems.append(f"plan: folder not found: {plan}")
        elif not plan.is_relative_to(s.repo) or plan == s.repo:
            problems.append(f"plan: must be a folder inside the repository: {plan}")
        else:
            s.plan = plan
            s.plan_rel = plan.relative_to(s.repo).as_posix()

    names = [v.name for v in s.variants]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"variants: name {name!r} is used more than once")
    for i, variant in enumerate(s.variants):
        variant.prompt = (folder / variant.prompt).resolve()
        if not variant.prompt.is_file():
            problems.append(f"variants.{i}.prompt: file not found: {variant.prompt}")
        elif "{{plan}}" in variant.prompt.read_text() and s.plan is None:
            problems.append(f"variants.{i}.prompt: uses {{{{plan}}}} but the settings name no plan")
        if variant.config is not None:
            variant.config = (folder / variant.config).resolve()
            if not variant.config.is_dir():
                problems.append(f"variants.{i}.config: folder not found: {variant.config}")
        problems += _check_skills(variant, f"variants.{i}", folder)

    uses_claude = [f"variants.{i}" for i, v in enumerate(s.variants) if v.agent == "claude"]
    uses_claude += [f"judges.{i}" for i, j in enumerate(s.judges) if j.type == "claude"]
    if s.insights is not None and s.insights.type == "claude":
        uses_claude.append("insights")
    if s.auth is None and uses_claude:
        problems.append(f"auth: required, because {uses_claude[0]} is Claude Code")

    judge_names = [j.name for j in s.judges]
    for name in sorted({n for n in judge_names if judge_names.count(n) > 1}):
        problems.append(f"judges: name {name!r} is used more than once")
    if s.merge_judge is not None and s.merge_judge not in judge_names:
        problems.append(f"merge_judge: no judge named {s.merge_judge!r}")
    for i, judge in enumerate(s.judges):
        if judge.prompt is not None:
            judge.prompt = (folder / judge.prompt).resolve()
            if not judge.prompt.is_file():
                problems.append(f"judges.{i}.prompt: file not found: {judge.prompt}")
        if judge.type != "api" and judge.api_key_env:
            problems.append(f"judges.{i}.api_key_env: only for api judges")
        if judge.type == "api" and judge.effort:
            problems.append(f"judges.{i}.effort: only for claude and copilot judges")
    if s.insights is not None:
        if s.insights.type != "api" and s.insights.api_key_env:
            problems.append("insights.api_key_env: only for type api")
        if s.insights.type == "api" and s.insights.effort:
            problems.append("insights.effort: only for types claude and copilot")

    check_names = [c.name for c in s.named_checks]
    for name in sorted({n for n in check_names if check_names.count(n) > 1}):
        problems.append(f"checks: name {name!r} is used more than once")

    if s.judge_guidance is not None:
        s.judge_guidance = (folder / s.judge_guidance).resolve()
        if not s.judge_guidance.is_file():
            problems.append(f"judge_guidance: file not found: {s.judge_guidance}")

    for i, language in enumerate(s.languages):
        if find_preset(s, language) is None:
            problems.append(f"languages.{i}: no preset named {language!r}")
    return problems


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: str = "") -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        # Paths pass through as git wrote them, whatever their bytes.
        encoding="utf-8",
        errors="surrogateescape",
        env={**os.environ, **(env or {})},
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {done.stderr.strip()}")
    return done.stdout


def _commit(repo: Path, name: str) -> str | None:
    """The sha of the commit `name` names in `repo`, if there is one."""
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").strip()
    except RuntimeError:
        return None


#: Where each base commit build-bench makes is kept, so git never prunes one a
#: results folder still names. A Trial fetches its base by sha, never these refs.
BASE_REFS = "refs/build-bench/bases/"


def make_base(s: Settings, changes: BaseChanges) -> list[str]:
    """Make the base commit: the one `base` names with `changes` made, as one commit
    whose only parent is that one, so a Trial that fetches it gets no commit past
    the base, whatever an overlay came from. Its author, committer and dates are
    the named commit's, so the same settings make the same sha every time. The
    tree is built in a private index; the checkout and its own index are never
    touched. Sets `base_sha` and `changed_base`, or returns the problems found."""
    named = s.base_sha
    assert named is not None
    if not changes.remove and not changes.overlay:
        return []
    problems: list[str] = []
    overlays: list[dict[str, str]] = []
    with tempfile.TemporaryDirectory(prefix="build-bench-base-") as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def git(*args: str, stdin: str = "") -> str:
            return _git(s.repo, *args, env=index, stdin=stdin)

        git("read-tree", named)
        for i, spec in enumerate(changes.remove):
            try:
                files = git("ls-files", "-z", "--", spec)
            except RuntimeError as error:
                problems.append(f"base_changes.remove.{i}: {error}")
                continue
            if not files:
                problems.append(
                    f"base_changes.remove.{i}: {spec!r} matches no file in the base commit"
                )
            git("update-index", "-z", "--force-remove", "--stdin", stdin=files)
        for i, overlay in enumerate(changes.overlay):
            where = f"base_changes.overlay.{i}"
            path = PurePosixPath(overlay.path)
            source = _commit(s.repo, overlay.source)
            # Not the whole tree: that would make the base the commit `from` names.
            if path.is_absolute() or ".." in path.parts or not path.parts:
                problems.append(f"{where}.path: must be a file or folder inside the repository")
            elif source is None:
                problems.append(f"{where}.from: commit {overlay.source!r} not found in {s.repo}")
            elif not (files := git("ls-tree", "-r", "-z", "--full-tree", source, "--", str(path))):
                problems.append(f"{where}.path: {overlay.path!r} not found in {overlay.source!r}")
            else:
                # The path becomes exactly what it is there: files only the base has go.
                old = git("ls-files", "-z", "--", f":(literal){path}")
                git("update-index", "-z", "--force-remove", "--stdin", stdin=old)
                git("update-index", "-z", "--index-info", stdin=files)
                overlays.append({"from": overlay.source, "commit": source, "path": str(path)})
        if problems:
            return problems
        tree = git("write-tree").strip()

    message = "\n".join(
        [f"build-bench: the base commit, made from {named}", ""]
        + [f"remove {spec}" for spec in changes.remove]
        # Not where each came from: a branch's name can tell the agent about the work.
        + [f"overlay {o.path}" for o in changes.overlay]
    )
    made = _git(
        s.repo,
        "commit-tree",
        "--no-gpg-sign",
        tree,
        "-p",
        named,
        "-m",
        message,
        env=_people(s.repo, named),
    ).strip()
    _git(s.repo, "update-ref", BASE_REFS + made, made)
    s.base_sha = made
    s.changed_base = {"commit": named, "remove": list(changes.remove), "overlay": overlays}
    return []


_PERSON = re.compile(r"^(author|committer) (.*) <(.*)> (\d+ [+-]\d{4})$")


def _people(repo: Path, sha: str) -> dict[str, str]:
    """The author and committer of a commit, names, emails and dates, as the
    variables `git commit-tree` reads them from."""
    header = _git(repo, "cat-file", "commit", sha).split("\n\n", 1)[0]
    env: dict[str, str] = {}
    for line in header.splitlines():
        found = _PERSON.match(line)
        if found:
            role, name, email, date = found.groups()
            env |= {
                f"GIT_{role.upper()}_NAME": name,
                f"GIT_{role.upper()}_EMAIL": email,
                f"GIT_{role.upper()}_DATE": f"@{date}",
            }
    if len(env) != 6:
        # Else git would use whoever runs build-bench, now, and the sha would change.
        raise RuntimeError(f"could not read the author and committer of {sha}")
    return env


_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")


def _expand_env(s: Settings) -> list[str]:
    """Expand `$NAME` and `${NAME}` in each `env` value; an unset name is a problem,
    so a typo never becomes an empty entry in `PATH`."""
    problems = []
    for name, value in s.env.items():
        unset = [a or b for a, b in _VARIABLE.findall(value) if (a or b) not in os.environ]
        for missing in dict.fromkeys(unset):
            problems.append(f"env.{name}: ${missing} is not set")
        if not unset:
            s.env[name] = _VARIABLE.sub(lambda m: os.environ[m.group(1) or m.group(2)], value)
    return problems


def _check_skills(variant: Variant, where: str, folder: Path) -> list[str]:
    """Resolve a Variant's skill folders; each becomes `skills/<folder name>` in its config."""
    problems = []
    variant.skills = [(folder / p.expanduser()).resolve() for p in variant.skills]
    names = [p.name for p in variant.skills]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"{where}.skills: skill {name!r} is listed more than once")
    for j, skill in enumerate(variant.skills):
        if not skill.is_dir():
            problems.append(f"{where}.skills.{j}: folder not found: {skill}")
        elif not (skill / "SKILL.md").is_file():
            problems.append(f"{where}.skills.{j}: no SKILL.md in {skill}")
        elif variant.config is not None and (variant.config / "skills" / skill.name).exists():
            problems.append(
                f"{where}.skills.{j}: the config folder already has a skill named {skill.name!r}"
            )
    return problems


def find_preset(s: Settings, name: str) -> Path | None:
    """A preset is a YAML file: one beside the settings file wins over a shipped one."""
    local = s.folder / "presets" / f"{name}.yaml"
    if local.is_file():
        return local
    shipped = resources.files("build_bench") / "presets" / f"{name}.yaml"
    return Path(str(shipped)) if shipped.is_file() else None


def path_rules(s: Settings) -> tuple[list[str], list[str], bool]:
    """The test and ignore globs after presets are added, and whether Rust inline tests count."""
    tests: list[str] = []
    ignore: list[str] = []
    rust_inline = False
    for language in s.languages:
        preset_path = find_preset(s, language)
        assert preset_path is not None
        preset = yaml.safe_load(preset_path.read_text()) or {}
        tests += preset.get("test_paths", [])
        ignore += preset.get("ignore_paths", [])
        rust_inline = rust_inline or preset.get("inline_tests") == "rust"
    return tests + s.test_paths, ignore + s.ignore_paths, rust_inline


def required_env(s: Settings, *, judges: bool) -> list[str]:
    """Names of the environment variables the phase needs that are not set."""
    needed = []
    if "claude" in s.agents(judges=judges):
        needed.append(s.auth_variable)
    if judges:
        needed += [n for j in s.judges for n in judge_env(j)]
    return [n for n in dict.fromkeys(needed) if not os.environ.get(n)]


def writer_env(s: Settings) -> list[str]:
    """Names of the environment variables the insights writer needs that are not set."""
    writer = s.writer
    assert writer is not None
    needed = judge_env(writer) + ([s.auth_variable] if writer.type == "claude" else [])
    return [n for n in dict.fromkeys(needed) if not os.environ.get(n)]


#: Models reached through a GitHub Copilot subscription. LiteLLM logs in to these
#: itself, with a code to enter at github.com, and keeps the login in its own folder.
COPILOT = "github_copilot/"


def judge_env(judge: Judge) -> list[str]:
    """The variables an API Judge needs; Agent Judges use the Experiment's login."""
    if judge.type != "api":
        return []
    if judge.api_key_env:
        return [judge.api_key_env]
    if judge.model.startswith(COPILOT):
        # No variable holds this login, and asking LiteLLM about it starts the login.
        return []
    import litellm

    found = litellm.validate_environment(model=judge.model)
    return list(found.get("missing_keys") or [])


def log_in_judges(judges: list[Judge]) -> None:
    """Log in each of these Judges (or the insights writer) that logs in by itself,
    while someone is at the terminal: a GitHub Copilot model with no saved login
    prints a code to enter at github.com."""
    if any(j.type == "api" and j.model.startswith(COPILOT) for j in judges):
        from litellm.llms.github_copilot.authenticator import Authenticator

        Authenticator().get_access_token()
