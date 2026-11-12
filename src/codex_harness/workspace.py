"""Isolated review workspace builder.

Allowlist-only: every path copied into the review workspace must (a)
resolve to a location inside policy.project_root (no path traversal via
`..` or symlinks escaping the root -- Path.resolve() follows symlinks,
so a symlink pointing outside project_root is caught the same way `..`
is) and (b) appear explicitly in policy.allowed_relative_paths.

`build_review_workspace()` is not the only thing enforcing isolation:
its return value, `IsolatedWorkspace`, self-verifies in __post_init__
-- so even a direct, bypassing construction (not going through
build_review_workspace at all) is checked. In particular, an
IsolatedWorkspace can never wrap the original project_root itself, or
any ancestor of it, and its on-disk contents are re-scanned against its
own manifest every time `.verify()` is called.
"""
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple

from codex_harness.exceptions import ForbiddenPathError
from codex_harness.policy import ApprovalPolicy, matches_any


def _inside(candidate: Path, project_root: Path, label: str) -> None:
    try:
        candidate.relative_to(project_root)
    except ValueError:
        raise ForbiddenPathError(
            f"{label!r} resolves outside project_root ({project_root}) -- path traversal rejected"
        )


def resolve_allowed_paths(policy: ApprovalPolicy) -> List[Path]:
    """Explicit allowed_relative_paths (each must not be excluded) plus files matched by
    include_globs (silently skipped when excluded). Exclusions = mandatory + policy exclude_globs,
    checked on both the written relative path and the resolved target (a symlink cannot launder
    an excluded file into scope)."""
    project_root = policy.project_root.resolve()
    excludes = policy.effective_exclude_globs
    resolved: List[Path] = []
    seen = set()
    for rel in policy.allowed_relative_paths:
        candidate = (project_root / rel).resolve()
        _inside(candidate, project_root, rel)
        if matches_any(Path(rel).as_posix(), excludes) or \
                matches_any(candidate.relative_to(project_root).as_posix(), excludes):
            raise ForbiddenPathError(f"{rel!r} is excluded by policy")
        if candidate not in seen:
            seen.add(candidate)
            resolved.append(candidate)
    for pattern in policy.include_globs:
        for match in sorted(project_root.glob(pattern)):
            rel = match.relative_to(project_root).as_posix()
            if not match.is_file() or matches_any(rel, excludes):
                continue
            candidate = match.resolve()
            _inside(candidate, project_root, rel)
            if matches_any(candidate.relative_to(project_root).as_posix(), excludes):
                continue
            if candidate not in seen:
                seen.add(candidate)
                resolved.append(candidate)
    return resolved


@dataclass(frozen=True)
class IsolatedWorkspace:
    """A verified, isolated copy of allowlisted files.

    Self-verifying: __post_init__ runs the same checks `.verify()`
    exposes for repeated, defense-in-depth re-checking by callers (e.g.
    harness.submit_review() re-verifies immediately before use, in case
    the filesystem state changed between construction and use).
    """

    path: Path
    project_root: Path
    manifest: Tuple[str, ...]
    source_policy_id: str
    built_at: str

    def __post_init__(self):
        self.verify()

    def verify(self) -> None:
        workspace_path = self.path.resolve()
        project_root = self.project_root.resolve()

        if workspace_path == project_root:
            raise ForbiddenPathError(
                "review workspace must not be the original project root"
            )
        try:
            project_root.relative_to(workspace_path)
        except ValueError:
            pass
        else:
            raise ForbiddenPathError(
                "review workspace must not be an ancestor of the original project root "
                "(the original project root must never be reachable through the review workspace)"
            )

        if not workspace_path.is_dir():
            raise ForbiddenPathError(f"review workspace does not exist or is not a directory: {workspace_path}")

        actual_files = sorted(
            p.relative_to(workspace_path).as_posix()
            for p in workspace_path.rglob("*")
            if p.is_file()
        )
        unexpected = set(actual_files) - set(self.manifest)
        if unexpected:
            raise ForbiddenPathError(
                f"review workspace contains files outside its own manifest: {sorted(unexpected)}"
            )


def build_review_workspace(policy: ApprovalPolicy, workspace_root: Path) -> IsolatedWorkspace:
    """Copies only allowlisted files into a fresh, isolated directory
    and returns a self-verified IsolatedWorkspace describing it."""
    project_root = policy.project_root.resolve()
    workspace_root.mkdir(parents=True, exist_ok=True)

    manifest = []
    for source in resolve_allowed_paths(policy):
        if not source.exists():
            raise ForbiddenPathError(f"allowlisted path does not exist: {source}")
        relative = source.relative_to(project_root)
        dest = workspace_root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        manifest.append(relative.as_posix())

    return IsolatedWorkspace(
        path=workspace_root,
        project_root=project_root,
        manifest=tuple(sorted(manifest)),
        source_policy_id=policy.policy_id,
        built_at=datetime.now(timezone.utc).isoformat(),
    )
