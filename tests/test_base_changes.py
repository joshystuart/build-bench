"""`base_changes`: a base commit that build-bench makes from one in the repository."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import git, results_folder

REMOVE = {"remove": [".claude/skills/*/*"]}
OVERLAY = {"overlay": [{"from": "main", "path": ".claude/skills"}]}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def old(target_repo: Path) -> str:
    """A commit with old skills, then a later one with newer skills and the finished
    work. Returns the old commit's sha."""
    skills = target_repo / ".claude" / "skills"
    write(skills / "README.md", "how skills are kept, v1\n")
    write(skills / "tdd" / "SKILL.md", "tdd v1\n")
    write(skills / "retired" / "SKILL.md", "a retired skill\n")
    git(target_repo, "add", ".claude")
    git(target_repo, "commit", "-q", "-m", "skills v1")
    sha = git(target_repo, "rev-parse", "HEAD").strip()
    write(skills / "README.md", "how skills are kept, v2\n")
    write(skills / "tdd" / "SKILL.md", "tdd v2\n")
    write(skills / "fresh" / "SKILL.md", "a fresh skill\n")
    git(target_repo, "rm", "-q", "-r", ".claude/skills/retired")
    write(target_repo / "finished.txt", "the finished work\n")
    git(target_repo, "add", "-A")
    git(target_repo, "commit", "-q", "-m", "skills v2 and the finished work")
    return sha


def experiment_json(settings: Path) -> dict:
    return json.loads((results_folder(settings) / "experiment.json").read_text())


def trial_workspace(fake) -> Path:
    [call] = fake.calls()
    return Path(call["cwd"])


def test_removed_files_are_not_in_the_base_the_checks_and_trials_get(experiment, fake, cli, old):
    settings = experiment(
        base=old,
        base_changes=REMOVE,
        checks="test ! -e .claude/skills/tdd/SKILL.md && test -f .claude/skills/README.md",
    )
    code, out, _ = cli("run", settings)
    assert code == 0, out
    assert "The checks pass on the base commit." in out
    [call] = fake.calls()
    skills = sorted(f for f in call["cwd_files"] if f.startswith(".claude/skills/"))
    assert skills == [".claude/skills/README.md"]

    # One commit on top of the named one, and nothing else: the fake added the last.
    workspace = trial_workspace(fake)
    made = git(workspace, "rev-parse", "HEAD~1").strip()
    assert git(workspace, "rev-list", "--parents", "-n", "1", made).split() == [made, old]
    saved = experiment_json(settings)
    assert (saved["base"], saved["base_sha"]) == (old, made)
    assert saved["base_changes"] == {
        "commit": old,
        "remove": [".claude/skills/*/*"],
        "overlay": [],
    }


def test_an_overlay_brings_newer_files_but_no_newer_commit(experiment, fake, cli, old, target_repo):
    newer = git(target_repo, "rev-parse", "main").strip()
    finished = git(target_repo, "rev-parse", "main:finished.txt").strip()
    settings = experiment(base=old, base_changes=OVERLAY)
    assert cli("run", settings)[0] == 0
    workspace = trial_workspace(fake)

    skills = workspace / ".claude" / "skills"
    assert (skills / "tdd" / "SKILL.md").read_text() == "tdd v2\n"
    assert (skills / "README.md").read_text() == "how skills are kept, v2\n"
    assert (skills / "fresh" / "SKILL.md").is_file()
    assert not (skills / "retired").exists()
    assert not (workspace / "finished.txt").exists()
    objects = git(workspace, "cat-file", "--batch-all-objects", "--batch-check")
    reflog = git(workspace, "reflog", "--all", "--format=%H")
    assert newer not in objects and newer not in reflog
    assert finished not in objects
    # Nor does the made commit's message name where the overlay came from.
    assert "main" not in git(workspace, "log", "-1", "--format=%B", "HEAD~1")
    assert experiment_json(settings)["base_changes"]["overlay"] == [
        {"from": "main", "commit": newer, "path": ".claude/skills"}
    ]


def test_the_same_settings_make_the_same_base_whoever_and_whenever(
    experiment, fake, cli, old, target_repo, monkeypatch
):
    settings = experiment(base=old, base_changes={**REMOVE, **OVERLAY})
    made = []
    for when, who in [("2001-01-01T00:00:00", "One"), ("2030-06-06T12:00:00", "Two")]:
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_DATE", when)
            monkeypatch.setenv(f"GIT_{role}_NAME", who)
        assert cli("run", settings)[0] == 0
        made.append(experiment_json(settings)["base_sha"])
    assert len(list(results_folder(settings).parent.iterdir())) == 2
    assert made[0] == made[1]

    # Its author and committer are the named commit's.
    def people(sha: str) -> list[str]:
        lines = git(target_repo, "cat-file", "commit", sha).splitlines()
        return [line for line in lines if line.startswith(("author ", "committer "))]

    assert people(made[0]) == people(old)


def test_the_checkout_is_untouched_and_a_ref_keeps_the_base(
    experiment, fake, cli, old, target_repo
):
    index = (target_repo / ".git" / "index").read_bytes()
    head = git(target_repo, "rev-parse", "HEAD")
    status = git(target_repo, "status", "--porcelain", "--ignored")
    branches = git(target_repo, "branch", "--list")
    settings = experiment(base=old, base_changes={**REMOVE, **OVERLAY})
    assert cli("run", settings)[0] == 0
    assert (target_repo / ".git" / "index").read_bytes() == index
    assert git(target_repo, "rev-parse", "HEAD") == head
    assert git(target_repo, "status", "--porcelain", "--ignored") == status
    assert git(target_repo, "branch", "--list") == branches

    made = experiment_json(settings)["base_sha"]
    git(target_repo, "gc", "--quiet", "--prune=now")
    refs = git(target_repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/build-bench")
    assert refs == f"refs/build-bench/bases/{made} {made}\n"
    assert git(target_repo, "cat-file", "-t", made) == "commit\n"


def test_an_agent_judge_rebuilds_a_removed_workspace_on_the_made_base(
    experiment, fake, cli, old, target_repo
):
    judge = {"name": "blind-agent", "type": "claude", "model": "claude-sonnet-5-5"}
    settings = experiment(base=old, base_changes=OVERLAY, judges=[judge])
    assert cli("run", settings)[0] == 0
    assert cli("clean", settings)[0] == 0
    git(target_repo, "gc", "--quiet", "--prune=now")
    code, out, _ = cli("judge", settings)
    assert code == 0, out
    [call] = fake.calls(judge=True, kind="find")
    assert ".claude/skills/fresh/SKILL.md" in call["cwd_files"]
    assert "finished.txt" not in call["cwd_files"]
    assert f"`git diff {experiment_json(settings)['base_sha']}`" in call["prompt"]


def test_base_changes_that_name_nothing_are_rejected(experiment, fake, cli, old, target_repo):
    settings = experiment(
        base=old,
        base_changes={
            "remove": [".claude/skills/*/*", ".claude/nothing/*"],
            "overlay": [
                {"from": "no-such-ref", "path": ".claude/skills"},
                {"from": "main", "path": "missing"},
                {"from": "main", "path": "../outside"},
                {"from": "main", "path": "."},
            ],
        },
    )
    code, _, err = cli("run", settings)
    assert code == 2
    for expected in [
        "base_changes.remove.1: '.claude/nothing/*' matches no file in the base commit",
        "base_changes.overlay.0.from: commit 'no-such-ref' not found",
        "base_changes.overlay.1.path: 'missing' not found in 'main'",
        "base_changes.overlay.2.path: must be a file or folder inside the repository",
        "base_changes.overlay.3.path: must be a file or folder inside the repository",
    ]:
        assert expected in err
    assert "base_changes.remove.0" not in err
    assert git(target_repo, "for-each-ref", "refs/build-bench") == ""
    assert fake.calls() == []


def test_resuming_on_a_different_base_is_refused(experiment, fake, cli, old):
    fake.set(mode="crash")
    settings = experiment(base=old, base_changes=REMOVE)
    assert cli("run", settings)[0] == 1
    first = experiment_json(settings)["base_sha"]

    fake.set()
    written = yaml.safe_load(settings.read_text())
    settings.write_text(yaml.safe_dump({**written, "base_changes": OVERLAY}, sort_keys=False))
    code, _, err = cli("run", settings, "--resume")
    assert code == 2
    assert f"this results folder's Trials were built from {first[:12]}" in err
    assert len(fake.calls()) == 1

    settings.write_text(yaml.safe_dump(written, sort_keys=False))
    assert cli("run", settings, "--resume")[0] == 0
    assert experiment_json(settings)["base_sha"] == first


def test_commands_other_than_run_write_nothing_to_the_repository(experiment, cli, old, target_repo):
    objects = git(target_repo, "count-objects", "-v")
    settings = experiment(base=old, base_changes={**REMOVE, **OVERLAY})
    # It loads the settings, then finds nothing to clean.
    assert "no results folder" in cli("clean", settings)[2]
    assert git(target_repo, "for-each-ref", "refs/build-bench") == ""
    assert git(target_repo, "count-objects", "-v") == objects


def test_git_variables_and_config_do_not_change_the_base(
    experiment, fake, cli, old, target_repo, monkeypatch
):
    settings = experiment(base=old, base_changes={**REMOVE, **OVERLAY})
    assert cli("run", settings)[0] == 0
    plain = experiment_json(settings)["base_sha"]

    # Pathspecs read another way, another encoding and a path written another way.
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    git(target_repo, "config", "i18n.commitEncoding", "ISO-8859-1")
    overlay = {"overlay": [{"from": "main", "path": "./.claude/skills/"}]}
    settings = experiment(base=old, base_changes={**REMOVE, **overlay})
    assert cli("run", settings)[0] == 0
    assert experiment_json(settings)["base_sha"] == plain


def test_an_agent_judge_makes_the_base_again_when_the_repository_lost_it(
    experiment, fake, cli, old, target_repo
):
    judge = {"name": "blind-agent", "type": "claude", "model": "claude-sonnet-5-5"}
    settings = experiment(base=old, base_changes=OVERLAY, judges=[judge])
    assert cli("run", settings)[0] == 0
    assert cli("clean", settings)[0] == 0
    # As on another machine: no ref, and the made commit pruned.
    made = experiment_json(settings)["base_sha"]
    git(target_repo, "update-ref", "-d", f"refs/build-bench/bases/{made}")
    git(target_repo, "reflog", "expire", "--expire=now", "--all")
    git(target_repo, "gc", "--quiet", "--prune=now")
    assert subprocess.run(["git", "-C", str(target_repo), "cat-file", "-e", made]).returncode
    code, out, _ = cli("judge", settings)
    assert code == 0, out
    [call] = fake.calls(judge=True, kind="find")
    assert ".claude/skills/fresh/SKILL.md" in call["cwd_files"]
    assert git(target_repo, "cat-file", "-t", made) == "commit\n"
