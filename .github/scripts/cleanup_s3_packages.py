#!/usr/bin/env python3
"""Clean up superseded OpenRecon and FIRE package archives from AWS S3.

Always preserves the latest version of each package (grouped independently by
product kind, vendor, and package name) and removes only older versions once a
newer authoritative version is confirmed present in the bucket.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

VERSION_RE = r"[0-9]+(?:\.[0-9]+)+(?:[.-](?:post[0-9]+|build[0-9]+))?"
PACKAGE_KEY_RE = re.compile(
    rf"^(?P<kind>OpenRecon|FIRE)_(?P<vendor>[^/_]+)_(?P<name>[^/_]+)_V(?P<version>{VERSION_RE})\.zip(?P<sidecar>\.sha256)?$"
)
SAFE_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
RECIPE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
PARAM_ASSIGNMENT_RE = re.compile(
    r"^\s*(?:export\s+)?(version|openrecon_version|fireBundleName)=(.*)$"
)
ANY_PARAM_ASSIGNMENT_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(version|openrecon_version|fireBundleName)(?:\[[^\]]*\])?\s*\+?="
)
PARAM_MUTATION_CMD_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(unset|declare|typeset|local|readonly|read|eval)(?:$|[^A-Za-z0-9_])"
)
PARAM_NAME_TOKEN_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(version|openrecon_version|fireBundleName)(?:$|[^A-Za-z0-9_])"
)
LITERAL_VALUE_RE = re.compile(
    r"(?:'([A-Za-z0-9._+-]+)'|\"([A-Za-z0-9._+-]+)\"|([A-Za-z0-9._+-]+))(?:\s+#.*)?\s*"
)


@dataclass(frozen=True)
class PackageIdentity:
    kind: str
    vendor: str
    name: str

    @property
    def prefix(self) -> str:
        return f"{self.kind}_{self.vendor}_{self.name}_V"


@dataclass(frozen=True)
class ParsedPackageKey:
    key: str
    identity: PackageIdentity
    version: str
    is_sidecar: bool

    @property
    def archive_key(self) -> str:
        if self.is_sidecar:
            return self.key[: -len(".sha256")]
        return self.key


@dataclass(frozen=True)
class S3Object:
    key: str
    size: int
    last_modified: datetime
    etag: Optional[str] = None


@dataclass(frozen=True)
class RecipeTarget:
    recipe_name: str
    identity: PackageIdentity
    expected_key: str
    require_sidecar: bool


@dataclass(frozen=True)
class RecipeCatalog:
    by_identity: Dict[PackageIdentity, RecipeTarget]
    by_recipe: Dict[str, Tuple[RecipeTarget, ...]]
    unmanaged_fire_keys: Dict[str, str]


@dataclass(frozen=True)
class GroupCleanupPlan:
    identity: PackageIdentity
    kept_keys: Tuple[str, ...]
    delete_keys: Tuple[str, ...]
    delete_bytes: int
    reason: str
    skipped: bool = False
    delete_etags: Tuple[Tuple[str, Optional[str]], ...] = ()


def parse_package_key(key: str) -> Optional[ParsedPackageKey]:
    match = PACKAGE_KEY_RE.fullmatch(key)
    if match is None:
        return None
    return ParsedPackageKey(
        key=key,
        identity=PackageIdentity(
            kind=match.group("kind"),
            vendor=match.group("vendor"),
            name=match.group("name"),
        ),
        version=match.group("version"),
        is_sidecar=match.group("sidecar") is not None,
    )


def parse_iso8601(timestamp: str) -> datetime:
    ts = timestamp.strip()
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    match = re.match(
        r"^(?P<base>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
        r"(?P<fraction>\.\d+)?"
        r"(?P<offset>[+-]\d{2}:\d{2}|[+-]\d{4})?$",
        ts,
    )
    if match:
        base = match.group("base")
        fraction = match.group("fraction") or ""
        offset = match.group("offset") or "+00:00"
        if fraction:
            fraction = "." + fraction[1:7].ljust(6, "0")
        if re.fullmatch(r"[+-]\d{4}", offset):
            offset = f"{offset[:3]}:{offset[3:]}"
        ts = f"{base}{fraction}{offset}"
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_literal_params(params_path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not params_path.is_file():
        return values
    for line in params_path.read_text(encoding="utf-8").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        match = PARAM_ASSIGNMENT_RE.match(line)
        if not match:
            any_assign = ANY_PARAM_ASSIGNMENT_RE.search(stripped)
            if any_assign is not None:
                raise ValueError(
                    f"{params_path}: unsupported assignment form for {any_assign.group(1)}; "
                    "use a standalone literal assignment (e.g. export name=value)."
                )
            mut_cmd = PARAM_MUTATION_CMD_RE.search(stripped)
            param_tok = PARAM_NAME_TOKEN_RE.search(stripped) if mut_cmd is not None else None
            if mut_cmd is not None and param_tok is not None:
                raise ValueError(
                    f"{params_path}: unsupported {mut_cmd.group(1)} modification for "
                    f"{param_tok.group(1)}; use a standalone literal assignment."
                )
            continue
        name, raw = match.groups()
        literal = LITERAL_VALUE_RE.fullmatch(raw)
        if literal is None:
            raise ValueError(
                f"{params_path}: {name} must be a literal value without shell expansion."
            )
        values[name] = next(v for v in literal.groups() if v is not None)
    return values


def _load_experimental_recipes(
    recipes_dir: Path, build_config_path: Optional[Path] = None
) -> Set[str]:
    config_path = build_config_path
    if config_path is None:
        candidate = recipes_dir.resolve().parent / ".github" / "workflows" / "build-config.json"
        if candidate.is_file():
            config_path = candidate
    if config_path is None or not config_path.is_file():
        return set()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"Invalid build config (expected JSON object): {config_path}")
    experimental: Set[str] = set()
    for name, entry in config.items():
        if name == "default" or not isinstance(entry, dict):
            continue
        if entry.get("buildProfile") == "experimental-openrecon-raw":
            experimental.add(name)
    return experimental


def load_recipe_catalog(
    recipes_dir: Path, build_config_path: Optional[Path] = None
) -> RecipeCatalog:
    """Resolve current expected OpenRecon and FIRE .zip keys from recipes/."""
    if not recipes_dir.is_dir():
        raise ValueError(f"Recipes directory does not exist: {recipes_dir}")

    experimental_recipes = _load_experimental_recipes(recipes_dir, build_config_path)
    by_identity: Dict[PackageIdentity, RecipeTarget] = {}
    by_recipe: Dict[str, Tuple[RecipeTarget, ...]] = {}
    unmanaged_fire_keys: Dict[str, str] = {}

    for recipe_dir in sorted(p for p in recipes_dir.iterdir() if p.is_dir()):
        label_path = recipe_dir / "OpenReconLabel.json"
        if not label_path.is_file() or recipe_dir.is_symlink():
            continue
        recipe_name = recipe_dir.name
        label = json.loads(label_path.read_text(encoding="utf-8"))
        general = label.get("general", {})
        vendor = general.get("vendor")
        display_name = general.get("name", {}).get("en", "")
        package_id = general.get("id", "")
        if not isinstance(vendor, str) or not vendor:
            continue
        if isinstance(display_name, str) and SAFE_PACKAGE_NAME_RE.fullmatch(display_name):
            pkg_name = display_name
        elif isinstance(package_id, str) and SAFE_PACKAGE_NAME_RE.fullmatch(package_id):
            pkg_name = package_id
        else:
            continue

        params = _read_literal_params(recipe_dir / "params.sh")
        version = params.get("openrecon_version") or params.get("version")
        label_version = general.get("version")
        if not version:
            if (
                isinstance(label_version, str)
                and label_version
                and label_version != "VERSION_WILL_BE_REPLACED_BY_SCRIPT"
            ):
                version = label_version
            else:
                continue

        is_experimental = recipe_name in experimental_recipes
        recipe_targets: List[RecipeTarget] = []

        openrecon_key = f"OpenRecon_{vendor}_{pkg_name}_V{version}.zip"
        parsed_or = parse_package_key(openrecon_key)
        if parsed_or is not None:
            target = RecipeTarget(
                recipe_name=recipe_name,
                identity=parsed_or.identity,
                expected_key=openrecon_key,
                require_sidecar=is_experimental,
            )
            if parsed_or.identity in by_identity:
                existing = by_identity[parsed_or.identity]
                raise ValueError(
                    f"Duplicate package identity {parsed_or.identity} declared by "
                    f"both recipes/{existing.recipe_name} and recipes/{recipe_name}"
                )
            by_identity[parsed_or.identity] = target
            recipe_targets.append(target)

        if not is_experimental:
            fire_override = params.get("fireBundleName")
            fire_key = (
                f"{fire_override}.zip"
                if fire_override
                else f"FIRE_{vendor}_{pkg_name}_V{version}.zip"
            )
            parsed_fire = parse_package_key(fire_key)
            if parsed_fire is not None:
                target = RecipeTarget(
                    recipe_name=recipe_name,
                    identity=parsed_fire.identity,
                    expected_key=fire_key,
                    require_sidecar=False,
                )
                if parsed_fire.identity in by_identity:
                    existing = by_identity[parsed_fire.identity]
                    raise ValueError(
                        f"Duplicate package identity {parsed_fire.identity} declared by "
                        f"both recipes/{existing.recipe_name} and recipes/{recipe_name}"
                    )
                by_identity[parsed_fire.identity] = target
                recipe_targets.append(target)
            elif fire_override:
                unmanaged_fire_keys[recipe_name] = fire_key

        by_recipe[recipe_name] = tuple(recipe_targets)

    return RecipeCatalog(
        by_identity=by_identity,
        by_recipe=by_recipe,
        unmanaged_fire_keys=unmanaged_fire_keys,
    )


def load_recipe_latest_keys(
    recipes_dir: Path, build_config_path: Optional[Path] = None
) -> Dict[PackageIdentity, str]:
    """Convenience mapping of PackageIdentity -> current expected .zip key."""
    catalog = load_recipe_catalog(recipes_dir, build_config_path=build_config_path)
    return {identity: target.expected_key for identity, target in catalog.by_identity.items()}


def _version_sort_key(version: str) -> Tuple[Tuple[int, object], ...]:
    parts: List[Tuple[int, object]] = []
    for token in re.split(r"([0-9]+)", version):
        if not token:
            continue
        if token.isdigit():
            parts.append((1, int(token)))
        else:
            parts.append((0, token))
    return tuple(parts)


def plan_group_cleanup(
    identity: PackageIdentity,
    objects: Sequence[S3Object],
    preferred_key: Optional[str] = None,
    require_preferred_present: bool = False,
    require_sidecar: bool = False,
    skip_if_preferred_missing: bool = False,
) -> Optional[GroupCleanupPlan]:
    """Compute which keys to keep and which superseded keys to delete in one group.

    Safety invariants:
    - Never deletes anything unless a valid non-empty kept .zip is confirmed present.
    - When ``require_sidecar`` is True (or when the group already uses ``.sha256``
      sidecars), fails closed if any non-empty ``.zip`` in the group lacks a
      non-empty ``.sha256`` sidecar (so an incomplete experimental upload can
      never displace the last verified release or be deleted before manual
      sidecar recovery).
    - When ``preferred_key`` is provided with ``skip_if_preferred_missing=True``
      (authoritative ``main`` recipe check), skips deletion cleanly if
      ``preferred_key`` is not yet uploaded in S3.
    - When ``require_preferred_present=True``, raises ``RuntimeError`` if
      ``preferred_key`` is missing or empty (or missing its sidecar when
      ``require_sidecar=True``).
    """
    parsed_objects: List[Tuple[ParsedPackageKey, S3Object]] = []
    for obj in objects:
        parsed = parse_package_key(obj.key)
        if parsed is not None and parsed.identity == identity:
            parsed_objects.append((parsed, obj))

    if not parsed_objects:
        if require_preferred_present:
            raise RuntimeError(
                f"Expected published archive {preferred_key!r} was not found in S3; "
                "refusing to delete any older versions."
            )
        return None

    by_key = {obj.key: obj for _, obj in parsed_objects}
    archives = [
        (parsed, obj)
        for parsed, obj in parsed_objects
        if not parsed.is_sidecar and obj.size > 0
    ]
    has_any_sidecar = any(
        parsed.is_sidecar and obj.size > 0 for parsed, obj in parsed_objects
    )
    enforce_sidecar = require_sidecar or has_any_sidecar

    def has_valid_sidecar(archive_key: str) -> bool:
        archive = by_key.get(archive_key)
        sidecar = by_key.get(f"{archive_key}.sha256")
        return (
            archive is not None
            and sidecar is not None
            and sidecar.size > 0
            and sidecar.last_modified >= archive.last_modified
        )

    def is_complete_archive(archive_key: str) -> bool:
        obj = by_key.get(archive_key)
        if obj is None or obj.size <= 0:
            return False
        if enforce_sidecar and not has_valid_sidecar(archive_key):
            return False
        return True

    if require_preferred_present and (not preferred_key or not is_complete_archive(preferred_key)):
        raise RuntimeError(
            f"Expected published archive {preferred_key!r} is missing or incomplete in S3; "
            "refusing to delete any older versions."
        )

    complete_archives = [
        (parsed, obj) for parsed, obj in archives if is_complete_archive(obj.key)
    ]
    incomplete_archives = [
        (parsed, obj) for parsed, obj in archives if not is_complete_archive(obj.key)
    ]

    if not complete_archives:
        if incomplete_archives:
            return GroupCleanupPlan(
                identity=identity,
                kept_keys=tuple(sorted(by_key)),
                delete_keys=(),
                delete_bytes=0,
                reason=(
                    "skipped: no complete verified archive present "
                    f"(incomplete: {', '.join(sorted(obj.key for _, obj in incomplete_archives))})"
                ),
                skipped=True,
            )
        return None

    if preferred_key and not is_complete_archive(preferred_key) and skip_if_preferred_missing:
        return GroupCleanupPlan(
            identity=identity,
            kept_keys=tuple(sorted(by_key)),
            delete_keys=(),
            delete_bytes=0,
            reason=f"skipped: authoritative version {preferred_key} not completely published in S3",
            skipped=True,
        )

    kept_obj: S3Object
    reason: str
    if preferred_key and is_complete_archive(preferred_key):
        kept_obj = by_key[preferred_key]
        reason = (
            "newly published archive"
            if require_preferred_present
            else "matches authoritative recipe version on main"
        )
        # Never delete an archive strictly newer than the kept/preferred version:
        # this protects against both a stale checkout when a newer release just landed
        # and a stale rerun disagreeing with the most recent upload in S3.
        newer_other_archives = sorted(
            obj.key
            for _, obj in archives
            if obj.key != kept_obj.key and obj.last_modified > kept_obj.last_modified
        )
        if newer_other_archives:
            return GroupCleanupPlan(
                identity=identity,
                kept_keys=tuple(sorted(by_key)),
                delete_keys=(),
                delete_bytes=0,
                reason=(
                    f"skipped: newer archive(s) in S3 than {kept_obj.key} "
                    f"({', '.join(newer_other_archives)})"
                ),
                skipped=True,
            )
    else:
        kept_obj = max(
            complete_archives,
            key=lambda item: (
                item[1].last_modified,
                _version_sort_key(item[0].version),
                item[1].key,
            ),
        )[1]
        reason = "most recently uploaded archive"

    # Never delete an in-progress or recoverable incomplete archive that is at least
    # as new as the chosen release (nor displace the last verified release while it exists).
    blocking_incomplete = sorted(
        obj.key
        for _, obj in incomplete_archives
        if obj.last_modified >= kept_obj.last_modified
    )
    if blocking_incomplete:
        return GroupCleanupPlan(
            identity=identity,
            kept_keys=tuple(sorted(by_key)),
            delete_keys=(),
            delete_bytes=0,
            reason=(
                "skipped: newer incomplete sidecar publication present "
                f"({', '.join(blocking_incomplete)})"
            ),
            skipped=True,
        )

    kept_set: Set[str] = {kept_obj.key}
    sidecar_key = f"{kept_obj.key}.sha256"
    if sidecar_key in by_key:
        kept_set.add(sidecar_key)

    # Delete .sha256 sidecars before .zip archives so an interruption mid-cleanup
    # can never leave an orphaned sidecar behind for a deleted archive.
    delete_objs = sorted(
        (obj for _, obj in parsed_objects if obj.key not in kept_set),
        key=lambda obj: (0 if obj.key.endswith(".sha256") else 1, obj.key),
    )
    return GroupCleanupPlan(
        identity=identity,
        kept_keys=tuple(sorted(kept_set)),
        delete_keys=tuple(obj.key for obj in delete_objs),
        delete_bytes=sum(obj.size for obj in delete_objs),
        reason=reason,
        delete_etags=tuple((obj.key, obj.etag) for obj in delete_objs),
    )


def plan_bucket_cleanup(
    objects: Sequence[S3Object],
    recipe_catalog: Optional[RecipeCatalog] = None,
    recipe_latest: Optional[Dict[PackageIdentity, str]] = None,
) -> Tuple[List[GroupCleanupPlan], List[str]]:
    """Group all bucket objects and produce per-package cleanup plans."""
    groups: Dict[PackageIdentity, List[S3Object]] = {}
    ignored: List[str] = []
    for obj in objects:
        parsed = parse_package_key(obj.key)
        if parsed is None:
            ignored.append(obj.key)
            continue
        groups.setdefault(parsed.identity, []).append(obj)

    plans: List[GroupCleanupPlan] = []
    for identity in sorted(groups, key=lambda g: (g.kind, g.vendor, g.name)):
        preferred: Optional[str] = None
        require_sidecar = False
        skip_if_missing = False
        if recipe_catalog is not None and identity in recipe_catalog.by_identity:
            target = recipe_catalog.by_identity[identity]
            preferred = target.expected_key
            require_sidecar = target.require_sidecar
            skip_if_missing = True
        elif recipe_latest is not None and identity in recipe_latest:
            preferred = recipe_latest[identity]
            skip_if_missing = True
        plan = plan_group_cleanup(
            identity,
            groups[identity],
            preferred_key=preferred,
            require_preferred_present=False,
            require_sidecar=require_sidecar,
            skip_if_preferred_missing=skip_if_missing,
        )
        if plan is not None:
            plans.append(plan)

    return plans, sorted(ignored)


def _run_aws(cmd: Sequence[str], bucket: str) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        hint = ""
        if "AccessDenied" in stderr or "Access Denied" in stderr:
            hint = (
                f"\nHint: ensure the IAM role has s3:ListBucket on arn:aws:s3:::{bucket} "
                f"and s3:DeleteObject + s3:GetObject on arn:aws:s3:::{bucket}/* "
                "(s3:GetObject is required by AWS S3 conditional --if-match deletes)."
            )
        raise RuntimeError(
            f"AWS CLI command failed ({' '.join(cmd)}): {stderr}{hint}"
        )
    return result.stdout


def list_s3_objects(bucket: str, prefix: Optional[str] = None) -> List[S3Object]:
    objects: List[S3Object] = []
    token: Optional[str] = None
    while True:
        cmd = [
            "aws",
            "s3api",
            "list-objects-v2",
            "--no-paginate",
            "--bucket",
            bucket,
            "--output",
            "json",
        ]
        if prefix:
            cmd.extend(["--prefix", prefix])
        if token:
            cmd.extend(["--continuation-token", token])
        raw = _run_aws(cmd, bucket)
        payload = json.loads(raw) if raw.strip() else {}
        for entry in payload.get("Contents") or []:
            raw_etag = entry.get("ETag")
            etag = raw_etag.strip().strip('"') if isinstance(raw_etag, str) and raw_etag.strip() else None
            objects.append(
                S3Object(
                    key=entry["Key"],
                    size=int(entry.get("Size", 0)),
                    last_modified=parse_iso8601(entry["LastModified"]),
                    etag=etag,
                )
            )
        if payload.get("IsTruncated"):
            token = payload.get("NextContinuationToken")
            if not token:
                raise RuntimeError(
                    "S3 list-objects-v2 returned IsTruncated=true without NextContinuationToken; "
                    "refusing to clean up based on an incomplete listing."
                )
        else:
            break
    return objects


def delete_s3_object(bucket: str, key: str, etag: Optional[str] = None) -> None:
    if not etag or not etag.strip():
        raise RuntimeError(
            f"Refusing unconditional S3 delete for {key!r}: missing ETag for --if-match guard."
        )
    cmd = [
        "aws",
        "s3api",
        "delete-object",
        "--bucket",
        bucket,
        "--key",
        key,
        "--if-match",
        etag.strip(),
    ]
    _run_aws(cmd, bucket)


def format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def verify_git_head_matches_remote(
    repo_dir: Path, remote: str, ref: str
) -> None:
    """Fail closed if the remote branch moved after this checkout was created."""
    head_res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if head_res.returncode != 0 or not head_res.stdout.strip():
        raise RuntimeError(
            f"Unable to read local git HEAD in {repo_dir}: {(head_res.stderr or '').strip()}"
        )
    local_sha = head_res.stdout.strip()

    remote_res = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-remote", remote, ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if remote_res.returncode != 0:
        raise RuntimeError(
            f"Unable to verify remote ref {remote} {ref}: {(remote_res.stderr or '').strip()}"
        )
    lines = [line.strip() for line in remote_res.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise RuntimeError(
            f"Expected exactly one ref for {remote} {ref}, got {len(lines)}."
        )
    remote_sha = lines[0].split()[0]
    if remote_sha != local_sha:
        raise RuntimeError(
            f"Checkout HEAD ({local_sha[:12]}) is stale relative to {remote} {ref} "
            f"({remote_sha[:12]}); refusing to delete any S3 objects."
        )


def execute_plans(
    bucket: str,
    plans: Sequence[GroupCleanupPlan],
    apply: bool,
    ignored: Sequence[str] = (),
    verify_remote_ref: Optional[Tuple[Path, str, str]] = None,
) -> int:
    total_kept = 0
    total_deleted = 0
    total_bytes = 0
    mode = "APPLY" if apply else "DRY-RUN"

    print(f"=== S3 package cleanup ({mode}) on s3://{bucket} ===")
    for plan in plans:
        total_kept += len(plan.kept_keys)
        total_deleted += len(plan.delete_keys)
        total_bytes += plan.delete_bytes
        print(
            f"[{plan.identity.kind}/{plan.identity.vendor}/{plan.identity.name}] "
            f"keep ({plan.reason}): {', '.join(plan.kept_keys)}"
        )
        etag_by_key = dict(plan.delete_etags)
        for key in plan.delete_keys:
            if apply:
                if verify_remote_ref is not None:
                    repo_dir, remote, ref = verify_remote_ref
                    verify_git_head_matches_remote(repo_dir, remote, ref)
                delete_s3_object(bucket, key, etag=etag_by_key.get(key))
                print(f"  deleted: {key}")
            else:
                print(f"  would delete: {key}")

    if ignored:
        print(f"Ignored {len(ignored)} non-package object(s) (untouched).")

    action = "Deleted" if apply else "Would delete"
    print(
        f"Summary: kept {total_kept} object(s) across {len(plans)} package group(s); "
        f"{action.lower()} {total_deleted} superseded object(s) ({format_bytes(total_bytes)})."
    )
    return total_deleted


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Delete superseded OpenRecon/FIRE package archives from S3 while "
            "always preserving the latest version of each package."
        )
    )
    parser.add_argument("--bucket", default="openrecon", help="Target S3 bucket name")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--keep-key",
        action="append",
        dest="keep_keys",
        help=(
            "Newly published .zip S3 key to keep (repeatable). Cleans up older "
            "versions in the same (kind, vendor, name) group."
        ),
    )
    mode_group.add_argument(
        "--applications-json",
        help=(
            "JSON array of recipe directory names to clean up using authoritative "
            "versions from --recipes-dir."
        ),
    )
    mode_group.add_argument(
        "--all",
        action="store_true",
        help="Scan the entire bucket and clean up superseded versions for all packages.",
    )
    parser.add_argument(
        "--recipes-dir",
        type=Path,
        default=None,
        help=(
            "Authoritative recipes/ directory (checked out from main). Required for "
            "--applications-json; recommended for --all and --keep-key."
        ),
    )
    parser.add_argument(
        "--build-config",
        type=Path,
        default=None,
        help="Optional path to build-config.json (auto-discovered from --recipes-dir if omitted).",
    )
    parser.add_argument(
        "--require-sidecar",
        action="store_true",
        help="Require a non-empty .zip.sha256 sidecar alongside kept archives in --keep-key mode.",
    )
    parser.add_argument(
        "--skip-unmanaged-keep-keys",
        action="store_true",
        help=(
            "In --keep-key mode, skip custom non-versioned .zip keys (such as custom "
            "fireBundleName overrides) instead of exiting with an error."
        ),
    )
    parser.add_argument(
        "--verify-remote-ref",
        nargs=2,
        metavar=("REMOTE", "REF"),
        default=None,
        help=(
            "Before executing any deletions in --apply mode, verify that local git HEAD "
            "still matches REMOTE REF (e.g. origin refs/heads/main)."
        ),
    )
    exec_group = parser.add_mutually_exclusive_group()
    exec_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview deletions without removing any objects (default).",
    )
    exec_group.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete superseded objects from S3.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    apply = bool(args.apply)

    catalog: Optional[RecipeCatalog] = None
    if args.recipes_dir is not None:
        catalog = load_recipe_catalog(args.recipes_dir, build_config_path=args.build_config)

    verify_remote_ref: Optional[Tuple[Path, str, str]] = None
    if args.verify_remote_ref is not None:
        repo_dir = args.recipes_dir.resolve().parent if args.recipes_dir is not None else Path.cwd()
        verify_remote_ref = (repo_dir, args.verify_remote_ref[0], args.verify_remote_ref[1])

    if args.applications_json is not None:
        if catalog is None:
            raise SystemExit("[ERROR] --applications-json requires --recipes-dir")
        try:
            applications = json.loads(args.applications_json)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"[ERROR] Invalid --applications-json: {exc}") from exc
        if (
            not isinstance(applications, list)
            or not all(isinstance(item, str) for item in applications)
        ):
            raise SystemExit("[ERROR] --applications-json must be a JSON string array")

        plans: List[GroupCleanupPlan] = []
        seen_identities: Set[PackageIdentity] = set()
        for app in sorted(set(applications)):
            if not RECIPE_NAME_RE.fullmatch(app):
                raise SystemExit(f"[ERROR] Invalid recipe name in --applications-json: {app!r}")
            if app in catalog.unmanaged_fire_keys:
                print(
                    f"[INFO] Skipping custom non-versioned FIRE key for {app}: "
                    f"{catalog.unmanaged_fire_keys[app]}"
                )
            targets = catalog.by_recipe.get(app)
            if not targets:
                print(f"[INFO] Skipping {app}: no managed recipe targets found on main.")
                continue
            for target in targets:
                if target.identity in seen_identities:
                    continue
                seen_identities.add(target.identity)
                objects = list_s3_objects(args.bucket, prefix=target.identity.prefix)
                plan = plan_group_cleanup(
                    target.identity,
                    objects,
                    preferred_key=target.expected_key,
                    require_preferred_present=False,
                    require_sidecar=target.require_sidecar,
                    skip_if_preferred_missing=True,
                )
                if plan is not None:
                    plans.append(plan)
        execute_plans(args.bucket, plans, apply=apply, verify_remote_ref=verify_remote_ref)
        return 0

    if args.keep_keys:
        plans = []
        seen_identities = set()
        for raw_key in args.keep_keys:
            if not raw_key or "/" in raw_key or not raw_key.endswith(".zip"):
                raise SystemExit(
                    f"[ERROR] --keep-key must be a top-level .zip key, got: {raw_key!r}"
                )
            parsed = parse_package_key(raw_key)
            if parsed is None or parsed.is_sidecar:
                if args.skip_unmanaged_keep_keys:
                    print(f"[INFO] Skipping S3 cleanup for custom non-versioned key: {raw_key}")
                    continue
                raise SystemExit(
                    f"[ERROR] --keep-key must be a valid versioned package archive key "
                    f"(<OpenRecon|FIRE>_<vendor>_<name>_V<version>.zip), got: {raw_key!r}"
                )
            if parsed.identity in seen_identities:
                raise SystemExit(
                    f"[ERROR] Duplicate package group passed via --keep-key: {parsed.identity}"
                )
            seen_identities.add(parsed.identity)

            require_sidecar = bool(args.require_sidecar)
            if catalog is not None and parsed.identity in catalog.by_identity:
                target = catalog.by_identity[parsed.identity]
                require_sidecar = require_sidecar or target.require_sidecar
                if target.expected_key != raw_key:
                    print(
                        f"[INFO] Skipping S3 cleanup for {raw_key}: authoritative main "
                        f"recipe expects {target.expected_key}"
                    )
                    continue

            objects = list_s3_objects(args.bucket, prefix=parsed.identity.prefix)
            plan = plan_group_cleanup(
                parsed.identity,
                objects,
                preferred_key=raw_key,
                require_preferred_present=True,
                require_sidecar=require_sidecar,
            )
            if plan is not None:
                plans.append(plan)
        execute_plans(args.bucket, plans, apply=apply, verify_remote_ref=verify_remote_ref)
        return 0

    objects = list_s3_objects(args.bucket)
    plans, ignored = plan_bucket_cleanup(objects, recipe_catalog=catalog)
    execute_plans(
        args.bucket,
        plans,
        apply=apply,
        ignored=ignored,
        verify_remote_ref=verify_remote_ref,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
