"""Agora materializer: a thin, offline, transactional wrapper around the public CLI.

Agora acquires the pinned source and constrains execution to no network. This
module does not fetch, parse, or transform ORAEC semantics itself: it invokes
the same public conversion path as a researcher running `oraec-tf convert`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import tempfile
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any

from tf_build.publication import publish_path_no_clobber

from . import cli
from .source import (
    DEFAULT_SOURCE_REVISION,
    SOURCE_REPOSITORY,
    SourceAcquisitionError,
    validate_revision,
)
from .tf_fingerprints import hash_tf_feature

REQUIRED_WARP = ("otype.tf", "oslots.tf", "otext.tf")


def _fingerprint_pairs(tf_path: Path) -> dict[str, tuple[str, str]]:
    """Hash once per feature, retaining both raw and timestamp-neutral SHA256."""
    result: dict[str, tuple[str, str]] = {}
    for path in sorted(tf_path.glob("*.tf")):
        # TF creates a cache directory named ".tf", which glob("*.tf") finds.
        if path.is_symlink():
            raise ValueError(f"unexpected symlinked TF feature: {path.name}")
        if not path.is_file():
            continue
        result[path.name] = hash_tf_feature(path)
    return result


def _fingerprints(tf_path: Path) -> dict[str, str]:
    """Backward-compatible raw-byte hash view of validated native features."""
    return {name: pair[0] for name, pair in _fingerprint_pairs(tf_path).items()}


def _discard_tf_runtime_cache(tf_path: Path) -> None:
    """Publish native TF features, not compiled TF runtime caches or sidecars.

    Fabric.load() writes a hidden `.tf` cache folder next to source features;
    these machine-specific compiled files are not portable research data.
    """
    cache = tf_path / ".tf"
    if cache.is_symlink():
        raise ValueError("unexpected symlinked Text-Fabric cache")
    if cache.is_dir():
        shutil.rmtree(cache)
    elif cache.exists():
        raise ValueError("unexpected non-directory Text-Fabric cache")

    extra = [
        path.name for path in tf_path.iterdir()
        if path.is_symlink() or not path.is_file() or path.suffix != ".tf"
    ]
    if extra:
        raise ValueError(f"unexpected non-feature TF output: {sorted(extra)}")


def materialize(
    source: str | Path, destination: str | Path, *,
    source_revision: str = DEFAULT_SOURCE_REVISION,
) -> dict[str, Any]:
    """Build only standard TF plus minimal output validation/provenance.

    No partial artifact can be published: conversion happens in a private
    sibling staging directory; final destination is renamed only on success.
    """
    try:
        revision = validate_revision(source_revision)
    except SourceAcquisitionError as exc:
        raise ValueError(f"invalid source revision: {source_revision!r}") from exc
    if revision != DEFAULT_SOURCE_REVISION:
        raise ValueError("unsupported source revision for frozen ORAEC schema")

    target = Path(destination)
    if target.is_symlink() or (target.exists() and (
        not target.is_dir() or any(target.iterdir())
    )):
        raise ValueError("output must be an absent or empty directory, not a symlink")

    source_path = Path(source).resolve()
    # Pin the output's *physical* parent exactly once. A caller-owned parent
    # symlink may be repointed during the nested CLI or cleanup; never use it
    # for the final artifact, stage cleanup, or restoration.
    resolved_target = target.resolve()
    if source_path == resolved_target or source_path in resolved_target.parents:
        raise ValueError("output cannot be inside the ORAEC source worktree")
    if resolved_target.is_symlink() or (
        resolved_target.exists()
        and (not resolved_target.is_dir() or any(resolved_target.iterdir()))
    ):
        raise ValueError("output must be an absent or empty directory, not a symlink")

    parent = resolved_target.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(
        tempfile.mkdtemp(prefix=f".{resolved_target.name}.agora-", dir=parent)
    )
    preexisting_empty_dir = resolved_target.is_dir()
    original_empty_inode: tuple[int, int] | None = None
    if preexisting_empty_dir:
        original = resolved_target.lstat()
        original_empty_inode = (original.st_dev, original.st_ino)
    removed_original_empty = False
    try:
        tf_dir = stage / "tf"
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            exit_code = cli.main([
                "convert", str(source),
                "--output", str(tf_dir),
                "--upstream-commit", revision,
            ])
        if exit_code != 0:
            raise RuntimeError(f"ORAEC conversion exited with {exit_code}")
        try:
            cli_summary = json.loads(capture.getvalue())
        except json.JSONDecodeError as exc:
            raise RuntimeError("converter did not produce its JSON summary") from exc
        if not isinstance(cli_summary, dict):
            raise RuntimeError("converter summary must be an object")
        if cli_summary.get("revision") != revision:
            raise RuntimeError("converter reported wrong source revision")
        if cli_summary.get("output") != str(tf_dir.resolve()):
            raise RuntimeError("converter reported wrong artifact path")
        if not isinstance(cli_summary.get("counts"), dict):
            raise RuntimeError("converter omitted native TF conservation counts")
        _discard_tf_runtime_cache(tf_dir)
        missing = [name for name in REQUIRED_WARP if not (tf_dir / name).is_file()]
        if missing:
            raise RuntimeError(f"converted TF missing mandatory warp files: {missing}")
        fingerprints = _fingerprint_pairs(tf_dir)
        if not fingerprints:
            raise RuntimeError("converted TF has no feature files")
        report: dict[str, Any] = {
            "format": "text-fabric",
            "source_repository": SOURCE_REPOSITORY,
            "source_revision": revision,
            "converter_package": "oraec-tf",
            "converter_version": version("oraec-tf"),
            "validation": "public CLI pinned-source preflight + TF reload and counts",
            "counts": cli_summary["counts"],
            "tf_sha256": {name: pair[0] for name, pair in fingerprints.items()},
            "tf_semantic_sha256": {
                name: pair[1] for name, pair in fingerprints.items()
            },
        }
        (stage / "conversion-summary.json").write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        if preexisting_empty_dir:
            # The 10+ minute conversion must not delete a different empty
            # directory that another actor installed at this pathname.
            try:
                current = resolved_target.lstat()
            except FileNotFoundError as exc:
                raise FileExistsError(
                    "preexisting output directory disappeared during conversion"
                ) from exc
            if resolved_target.is_symlink() or (
                current.st_dev, current.st_ino
            ) != original_empty_inode:
                raise FileExistsError(
                    "preexisting output directory changed during conversion"
                )
            resolved_target.rmdir()
            removed_original_empty = True
        # This refuses a destination created after removal, unless it is empty.
        # The preceding inode check reduces (but cannot completely eliminate)
        # the separate preexisting-empty ownership race.
        publish_path_no_clobber(stage, resolved_target)
        return report
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        if (
            removed_original_empty
            and not resolved_target.exists()
            and not resolved_target.is_symlink()
        ):
            try:
                resolved_target.mkdir()
            except FileExistsError:
                # Another actor won the publication/restore race.
                pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agora offline ORAEC-TF materializer")
    parser.add_argument("source", type=Path, help="Agora-provided pinned Git source")
    parser.add_argument("output", type=Path, help="empty output artifact root")
    parser.add_argument("--source-revision", required=True)
    args = parser.parse_args(argv)
    result = materialize(
        args.source, args.output, source_revision=args.source_revision,
    )
    print(json.dumps({
        "ok": True,
        "source_revision": result["source_revision"],
        "counts": result["counts"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
