#!/usr/bin/env python3
"""Interactive dnfseek release helper.

Walks through a release in the order GitHub Actions / Copr expect:

  1. Preflight checks (clean tracked tree, branch, tag not already present).
  2. Bump the version in ``pyproject.toml`` and ``packaging/dnfseek.spec``.
  3. Add a ``%changelog`` entry to ``packaging/dnfseek.spec``.
  4. Refresh ``uv.lock`` with ``uv lock`` and verify it matches the new version.
  5. Commit ``Release vX.Y.Z`` and create the annotated ``vX.Y.Z`` tag.
  6. Offer to push the branch + tag now, or print the commands to do it later.

Pushing the tag triggers both GitHub Actions workflows (PyPI publish and the
Copr SRPM build), so the script refuses to tag a commit whose versions don't
match. Run it from anywhere in the repository:

    ./packaging/release.py
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import NoReturn


def abort(message: str, code: int = 1) -> NoReturn:
    print(f"\nerror: {message}", file=sys.stderr)
    raise SystemExit(code)


def run(
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command, surfacing its output unless we need to inspect it."""
    if not capture:
        sys.stdout.flush()
        sys.stderr.flush()
    result = subprocess.run(
        args,
        cwd=cwd,
        text=True,
        capture_output=capture,
    )
    if check and result.returncode != 0:
        if capture and result.stderr:
            print(result.stderr.rstrip(), file=sys.stderr)
        abort(f"command failed ({result.returncode}): {' '.join(args)}")
    return result


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        raise SystemExit("\nAborted.")
    except KeyboardInterrupt:
        raise SystemExit("\nAborted.")
    return answer or default


def confirm(prompt: str, default_yes: bool = False) -> bool:
    marker = "[Y/n]" if default_yes else "[y/N]"
    try:
        answer = input(f"{prompt} {marker} ").strip().lower()
    except EOFError:
        print("\nAborted.")
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nAborted.")
        raise SystemExit(1)
    if not answer:
        return default_yes
    return answer in {"y", "yes"}


def parse_version(text: str) -> tuple[int, ...] | None:
    clean = text.strip().removeprefix("v")
    if not re.fullmatch(r"\d+(?:\.\d+)+", clean):
        return None
    return tuple(int(part) for part in clean.split("."))


def project_version(pyproject: Path) -> str:
    data = tomllib.loads(pyproject.read_text())
    return data["project"]["version"]


def spec_version(spec: Path) -> str:
    match = re.search(r"(?m)^Version:[ \t]*(\S+)[ \t]*$", spec.read_text())
    if match is None:
        abort(f"could not find Version: line in {spec}")
    return match.group(1)


def latest_tag_version(repo: Path) -> tuple[str | None, tuple[int, ...] | None]:
    tags = run(
        ["git", "tag", "-l", "v*"], cwd=repo, capture=True
    ).stdout.splitlines()
    best_tag: str | None = None
    best_version: tuple[int, ...] | None = None
    for tag in tags:
        version = parse_version(tag)
        if version is not None and (best_version is None or version > best_version):
            best_tag, best_version = tag, version
    return best_tag, best_version


def bump_version(version: tuple[int, ...]) -> str:
    parts = list(version)
    if len(parts) < 3:
        parts.extend([0] * (3 - len(parts)))
    parts[-1] += 1
    return ".".join(str(part) for part in parts)


def update_pyproject_version(pyproject: Path, version: str) -> None:
    text = pyproject.read_text()
    new_text, count = re.subn(
        r'(?m)^(version[ \t]*=[ \t]*")[^"]*(")',
        rf"\g<1>{version}\g<2>",
        text,
        count=1,
    )
    if count != 1:
        abort(f"could not find version = \"...\" in {pyproject}")
    pyproject.write_text(new_text)


def update_spec(
    spec: Path,
    version: str,
    notes: list[str],
    author: str,
    email: str,
) -> None:
    text = spec.read_text()
    new_text, count = re.subn(
        r"(?m)^(Version:[ \t]*)\S+[ \t]*$",
        rf"\g<1>{version}",
        text,
        count=1,
    )
    if count != 1:
        abort(f"could not find Version: line in {spec}")

    changelog = re.search(r"(?m)^%changelog[ \t]*\n", new_text)
    if changelog is None:
        abort(f"could not find %changelog section in {spec}")

    now = dt.datetime.now()
    date = f"{now:%a} {now:%b} {now.day} {now:%Y}"
    entry = f"* {date} {author} <{email}> - {version}-1\n"
    entry += "".join(f"- {note}\n" for note in notes)
    entry += "\n"
    insert_at = changelog.end()
    new_text = new_text[:insert_at] + entry + new_text[insert_at:]
    spec.write_text(new_text)


def validate_release(
    pyproject: Path,
    spec: Path,
    lockfile: Path,
    project_name: str,
    version: str,
) -> None:
    if project_version(pyproject) != version:
        abort(f"{pyproject} did not update to {version}")
    if spec_version(spec) != version:
        abort(f"{spec} did not update to {version}")

    lock_data = tomllib.loads(lockfile.read_text())
    matching = [
        package
        for package in lock_data.get("package", [])
        if package.get("name") == project_name
    ]
    if len(matching) != 1:
        abort(f"could not find a single {project_name} package in {lockfile}")
    if matching[0].get("version") != version:
        abort(
            f"uv.lock has {project_name} {matching[0].get('version')}, "
            f"expected {version}; uv lock did not update it"
        )


def main() -> None:
    repo = Path(__file__).resolve().parent.parent
    pyproject = repo / "pyproject.toml"
    spec = repo / "packaging" / "dnfseek.spec"
    lockfile = repo / "uv.lock"

    for path in (pyproject, spec, lockfile):
        if not path.exists():
            abort(f"required file not found: {path.relative_to(repo)}")

    if shutil.which("git") is None:
        abort("git is not installed or not on PATH")
    if shutil.which("uv") is None:
        abort("uv is not installed or not on PATH")

    # ---- preflight -------------------------------------------------------
    status = run(
        ["git", "status", "--porcelain"], cwd=repo, capture=True
    ).stdout.splitlines()
    untracked: list[str] = []
    dirty_tracked: list[str] = []
    for line in status:
        if line.startswith("??"):
            untracked.append(line[3:])
        else:
            dirty_tracked.append(line)
    if dirty_tracked:
        print("\nUncommitted changes to tracked files:")
        for line in dirty_tracked:
            print(f"  {line}")
        abort("commit or stash tracked changes before releasing")
    if untracked:
        print("\nUntracked files (not included in the release commit/tag):")
        for name in untracked:
            print(f"  {name}")
        if not confirm("Continue with these untracked files present?", default_yes=False):
            raise SystemExit("Aborted.")

    branch = run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, capture=True
    ).stdout.strip()
    if branch == "HEAD":
        abort("cannot release from a detached HEAD; check out a branch first")
    if branch != "main":
        print(f"\nNote: you are on branch '{branch}', not 'main'.")
        if not confirm("Continue releasing from this branch?", default_yes=False):
            raise SystemExit("Aborted.")

    remotes = run(
        ["git", "remote"], cwd=repo, capture=True
    ).stdout.split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)

    current_pyproject = project_version(pyproject)
    current_spec = spec_version(spec)
    if current_pyproject != current_spec:
        print(
            f"\nwarning: pyproject.toml has {current_pyproject} but "
            f"dnfseek.spec has {current_spec}; both will be set to the new version."
        )

    last_tag, last_version = latest_tag_version(repo)
    pyproject_parsed = parse_version(current_pyproject)
    base_version = last_version
    if pyproject_parsed is not None and (
        base_version is None or pyproject_parsed > base_version
    ):
        base_version = pyproject_parsed
    suggested = bump_version(base_version) if base_version is not None else "0.1.1"

    print("\n=== dnfseek release ===")
    print(f"Branch:        {branch}")
    print(f"Remote:        {remote or '(none configured)'}")
    print(f"Latest tag:    {last_tag or '(none)'}")
    print(f"pyproject:     {current_pyproject}")
    print(f"spec:          {current_spec}")

    while True:
        version_text = ask("New version", suggested).lstrip("v")
        parsed = parse_version(version_text)
        if parsed is None:
            print("  Enter a dot-separated numeric version, e.g. 0.1.13 or 0.2.0.")
            continue
        if last_version is not None and parsed <= last_version:
            print(f"  Version must be newer than latest tag v{'.'.join(map(str, last_version))}.")
            continue
        if run(
            ["git", "rev-parse", "-q", "--verify", f"refs/tags/v{version_text}"],
            cwd=repo,
            check=False,
            capture=True,
        ).returncode == 0:
            print(f"  Tag v{version_text} already exists.")
            continue
        break
    version = version_text

    # Show recent commits as a memory aid for the changelog.
    log_range = f"{last_tag}..HEAD" if last_tag else "HEAD"
    recent = run(
        ["git", "log", "--oneline", "--decorate", log_range],
        cwd=repo,
        capture=True,
    ).stdout.strip()
    print(f"\nCommits since {last_tag or 'start'}:")
    print(f"  {recent.replace(chr(10), chr(10) + '  ') if recent else '(none)'}")

    print("\nChangelog / release notes (one bullet per line; blank line to finish).")
    notes: list[str] = []
    while True:
        line = ask(">").strip()
        if not line:
            if notes:
                break
            notes.append(f"Release v{version}")
            break
        line = re.sub(r"^[-*]\s*", "", line).strip()
        if line:
            notes.append(line)

    author = run(
        ["git", "config", "user.name"], cwd=repo, capture=True, check=False
    ).stdout.strip()
    email = run(
        ["git", "config", "user.email"], cwd=repo, capture=True, check=False
    ).stdout.strip()
    if not author or not email:
        abort("set git user.name and user.email before releasing")

    tag = f"v{version}"
    body = "\n".join(f"- {note}" for note in notes)
    print("\nPlanned changes:")
    print(f"  - bump version {current_pyproject} -> {version} in pyproject.toml and packaging/dnfseek.spec")
    print(f"  - add %changelog entry for {version}-1 to packaging/dnfseek.spec:")
    for note in notes:
        print(f"      - {note}")
    print("  - run `uv lock`")
    print(f"  - commit 'Release {tag}'")
    print(f"  - create annotated tag {tag}")
    if not confirm("\nProceed?", default_yes=True):
        raise SystemExit("Aborted.")

    # ---- edit files ------------------------------------------------------
    update_pyproject_version(pyproject, version)
    update_spec(spec, version, notes, author, email)

    print("\n==> Running uv lock")
    run(["uv", "lock"], cwd=repo)
    validate_release(pyproject, spec, lockfile, "dnfseek", version)

    # ---- commit + tag ----------------------------------------------------
    run(
        ["git", "add", str(pyproject), str(spec), str(lockfile)],
        cwd=repo,
    )
    commit_message = f"Release {tag}\n\n{body}"
    run(["git", "commit", "-m", commit_message], cwd=repo)
    tag_message = f"Release {tag}\n\n{body}"
    run(["git", "tag", "-a", tag, "-m", tag_message], cwd=repo)
    print(f"\nCreated commit and annotated tag {tag}.")

    # ---- push now or later ----------------------------------------------
    if remote is None:
        print(
            "\nNo git remote is configured. Add one, then push manually:\n"
            f"  git push <remote> {branch}\n"
            f"  git push <remote> {tag}"
        )
        return

    if confirm(
        f"\nPush {branch} and {tag} to '{remote}' now? (tag push starts "
        "PyPI + Copr workflows)",
        default_yes=False,
    ):
        print(f"\n==> Pushing {branch} to {remote}")
        run(["git", "push", remote, "HEAD"], cwd=repo)
        print(f"==> Pushing tag {tag} to {remote}")
        run(["git", "push", remote, f"refs/tags/{tag}"], cwd=repo)
        print(
            f"\nPushed. GitHub Actions will now publish {tag} to PyPI and "
            "submit the Copr build."
        )
    else:
        print(
            "\nChanges committed locally; nothing has been pushed yet.\n"
            "When you are ready to trigger PyPI + Copr, run:\n"
            f"  git push {remote} {branch}\n"
            f"  git push {remote} {tag}"
        )


if __name__ == "__main__":
    main()
