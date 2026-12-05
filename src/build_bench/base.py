"""Git in the target repository, and the base commit build-bench makes there
from the one `base` names when the settings have `base_changes`."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .settings import BaseChanges

#: Variables that would point git at another repository, index or object store,
#: or change how it reads pathspecs: build-bench says what it means in each call.
_NOT_PASSED = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
}


def git(repo: Path, *args: str, env: dict | None = None, stdin: str | None = None) -> str:
    """Run git in `repo` and return what it printed; raises RuntimeError when it fails."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        # Paths pass through as git wrote them, whatever their bytes.
        encoding="utf-8",
        errors="surrogateescape",
        env={**{k: v for k, v in os.environ.items() if k not in _NOT_PASSED}, **(env or {})},
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def commit(repo: Path, name: str) -> str | None:
    """The sha of the commit `name` names in `repo`, if there is one."""
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").strip()
    except RuntimeError:
        return None


#: Where each base commit build-bench makes is kept, so git never prunes one a
#: results folder still names. A Trial fetches its base by sha, never these refs.
BASE_REFS = "refs/build-bench/bases/"


@dataclass
class MadeBase:
    """A base commit build-bench made, and what it was made from."""

    sha: str
    #: The commit `base` names.
    named: str
    remove: list[str] = field(default_factory=list)
    #: Each overlay: `from` as the settings name it, the `commit` that was, and `path`.
    overlay: list[dict[str, str]] = field(default_factory=list)

    def saved(self) -> dict:
        """As experiment.json keeps it, under `base_changes`."""
        return {"commit": self.named, "remove": self.remove, "overlay": self.overlay}


def problems(repo: Path, named: str, changes: BaseChanges) -> list[str]:
    """What is wrong with `changes`, found without writing anything to `repo`."""
    with _private_index(repo) as in_index:
        return _change(repo, in_index, named, changes)[0]


def make(repo: Path, named: str, changes: BaseChanges) -> MadeBase | None:
    """Make the base commit: the one `named` with `changes` made, as one commit
    whose only parent is that one, so a Trial that fetches it gets no commit past
    the base, whatever an overlay came from. Its author, committer and dates are
    the named commit's, so the same changes make the same sha every time. The
    tree is built in a private index; the checkout and its own index are never
    touched. Kept under BASE_REFS. None when `changes` change nothing."""
    if not changes.remove and not changes.overlay:
        return None
    with _private_index(repo) as in_index:
        found, overlays = _change(repo, in_index, named, changes)
        if found:
            raise RuntimeError("; ".join(found))
        tree = in_index("write-tree").strip()
    paths = [str(PurePosixPath(o.path)) for o in changes.overlay]
    message = "\n".join(
        [f"build-bench: the base commit, made from {named}", ""]
        + [f"remove {spec}" for spec in changes.remove]
        # Not where each came from: a branch's name can tell the agent about the work.
        + [f"overlay {path}" for path in paths]
    )
    sha = git(
        repo,
        # Else a repository that sets another encoding adds a header, and another sha.
        "-c",
        "i18n.commitEncoding=UTF-8",
        "commit-tree",
        "--no-gpg-sign",
        tree,
        "-p",
        named,
        env=_people(repo, named),
        stdin=message + "\n",
    ).strip()
    git(repo, "-c", "core.hooksPath=/dev/null", "update-ref", BASE_REFS + sha, sha)
    return MadeBase(sha, named, list(changes.remove), overlays)


@contextmanager
def _private_index(repo: Path) -> Iterator[Callable[..., str]]:
    with tempfile.TemporaryDirectory(prefix="build-bench-base-") as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def in_index(*args: str, stdin: str | None = None) -> str:
            return git(repo, *args, env=index, stdin=stdin)

        yield in_index


def _change(
    repo: Path, in_index: Callable[..., str], named: str, changes: BaseChanges
) -> tuple[list[str], list[dict[str, str]]]:
    """Fill the private index with `named`'s tree, `changes` made. Returns the
    problems found and each overlay done. Writes no object: every blob is one the
    repository already has."""
    problems: list[str] = []
    overlays: list[dict[str, str]] = []
    in_index("read-tree", named)
    for i, spec in enumerate(changes.remove):
        try:
            files = in_index("ls-files", "-z", "--", spec)
        except RuntimeError as error:
            problems.append(f"base_changes.remove.{i}: {error}")
            continue
        if not files:
            problems.append(f"base_changes.remove.{i}: {spec!r} matches no file in the base commit")
        in_index("update-index", "-z", "--force-remove", "--stdin", stdin=files)
    for i, overlay in enumerate(changes.overlay):
        where = f"base_changes.overlay.{i}"
        path = PurePosixPath(overlay.path)
        source = commit(repo, overlay.source)
        # Not the whole tree: that would make the base the commit `from` names.
        if path.is_absolute() or ".." in path.parts or not path.parts:
            problems.append(f"{where}.path: must be a file or folder inside the repository")
        elif source is None:
            problems.append(f"{where}.from: commit {overlay.source!r} not found in {repo}")
        elif not (files := in_index("ls-tree", "-r", "-z", "--full-tree", source, "--", str(path))):
            problems.append(f"{where}.path: {overlay.path!r} not found in {overlay.source!r}")
        else:
            # The path becomes exactly what it is there: files only the base has go.
            old = in_index("ls-files", "-z", "--", f":(literal){path}")
            in_index("update-index", "-z", "--force-remove", "--stdin", stdin=old)
            in_index("update-index", "-z", "--index-info", stdin=files)
            overlays.append({"from": overlay.source, "commit": source, "path": str(path)})
    return problems, overlays


_PERSON = re.compile(r"^(author|committer) (.*) <(.*)> (\d+ [+-]\d{4})$")


def _people(repo: Path, sha: str) -> dict[str, str]:
    """The author and committer of a commit, names, emails and dates, as the
    variables `git commit-tree` reads them from."""
    header = git(repo, "cat-file", "commit", sha).split("\n\n", 1)[0]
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
