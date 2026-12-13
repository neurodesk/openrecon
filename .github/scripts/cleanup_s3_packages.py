#!/usr/bin/env python3
"""Clean up superseded OpenRecon and FIRE package archives from AWS S3.

Always preserves the latest version of each package (grouped independently by
product kind, vendor, and package name) and removes only older versions once a
newer version is confirmed present in the bucket.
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

PACKAGE_KEY_RE = re.compile(
    r"^(?P<kind>OpenRecon|FIRE)_(?P<vendor>[^/_]+)_(?P<name>[^/_]+)_V(?P<version>[^/_]+)\.zip(?P<sidecar>\.sha256)?$"
)
SAFE_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
PARAM_ASSIGNMENT_RE = re.compile(
    r"^\s*(?:export\s+)?(version|openrecon_version|fireBundleName)=(.*)$"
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


@dataclass(frozen=True)
class GroupCleanupPlan:
    identity: PackageIdentity
    kept_keys: Tuple[str, ...]
    delete_keys: Tuple[str, ...]
    delete_bytes: int
    reason: str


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
        match = PARAM_ASSIGNMENT_RE.match(line)
        if not match:
            continue
        name, raw = match.groups()
        literal = LITERAL_VALUE_RE.fullmatch(raw)
        if literal is None:
            continue
        values[name] = next(v for v in literal.groups() if v is not None)
    return values


def load_recipe_latest_keys(recipes_dir: Path) -> Dict[PackageIdentity, str]:
    """Resolve current expected OpenRecon and FIRE .zip keys from recipes/."""
    expected: Dict[PackageIdentity, str] = {}
    if not recipes_dir.is_dir():
        raise ValueError(f"Recipes directory does not exist: {recipes_dir}")

    for recipe_dir in sorted(p for p in recipes_dir.iterdir() if p.is_dir()):
        label_path = recipe_dir / "OpenReconLabel.json"
        if not label_path.is_file() or recipe_dir.is_symlink():
            continue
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
            if isinstance(label_version, str) and label_version and label_version != "VERSION_WILL_BE_REPLACED_BY_SCRIPT":
                version = label_version
            else:
                continue

        openrecon_key = f"OpenRecon_{vendor}_{pkg_name}_V{version}.zip"
        parsed_or = parse_package_key(openrecon_key)
        if parsed_or is not None:
            expected[parsed_or.identity] = openrecon_key

        fire_override = params.get("fireBundleName")
        fire_key = (
            f"{fire_override}.zip"
            if fire_override
            else f"FIRE_{vendor}_{pkg_name}_V{version}.zip"
        )
        parsed_fire = parse_package_key(fire_key)
        if parsed_fire is not None:
            expected[parsed_fire.identity] = fire_key

    return expected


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
) -> Optional[GroupCleanupPlan]:
    """Compute which keys to keep and which superseded keys to delete in one group.

    Safety invariants:
    - Never deletes anything unless a valid non-empty kept .zip is confirmed present.
    - Keeps the kept .zip and its matching .zip.sha256 sidecar (if present).
    - If ``preferred_key`` is present, prefers it when ``require_preferred_present`` is
      False (e.g., recipe-declared current version). When ``require_preferred_present``
      is True (post-publish), requires ``preferred_key`` to exist with size > 0, and
      still refuses to delete any archive with a strictly newer LastModified timestamp
      (protecting against out-of-order concurrent builds).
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

    archives = [(parsed, obj) for parsed, obj in parsed_objects if not parsed.is_sidecar and obj.size > 0]
    by_key = {obj.key: obj for _, obj in parsed_objects}

    if require_preferred_present:
        if not preferred_key or preferred_key not in by_key or by_key[preferred_key].size <= 0:
            raise RuntimeError(
                f"Expected published archive {preferred_key!r} is missing or empty in S3; "
                "refusing to delete any older versions."
            )

    if not archives:
        return None

    kept_obj: S3Object
    reason: str
    if require_preferred_present and preferred_key:
        newest_archive = max(
            archives,
            key=lambda item: (
                item[1].last_modified,
                1 if item[1].key == preferred_key else 0,
                _version_sort_key(item[0].version),
                item[1].key,
            ),
        )[1]
        kept_obj = newest_archive
        if kept_obj.key == preferred_key:
            reason = "newly published archive"
        else:
            reason = f"newer archive in S3 than {preferred_key}"
    elif preferred_key and preferred_key in by_key and by_key[preferred_key].size > 0:
        kept_obj = by_key[preferred_key]
        reason = "matches current recipe version"
    else:
        kept_obj = max(
            archives,
            key=lambda item: (
                item[1].last_modified,
                _version_sort_key(item[0].version),
                item[1].key,
            ),
        )[1]
        reason = "most recently uploaded archive"

    kept_set: Set[str] = {kept_obj.key}
    sidecar_key = f"{kept_obj.key}.sha256"
    if sidecar_key in by_key:
        kept_set.add(sidecar_key)

    delete_objs = sorted(
        (obj for _, obj in parsed_objects if obj.key not in kept_set),
        key=lambda obj: obj.key,
    )
    return GroupCleanupPlan(
        identity=identity,
        kept_keys=tuple(sorted(kept_set)),
        delete_keys=tuple(obj.key for obj in delete_objs),
        delete_bytes=sum(obj.size for obj in delete_objs),
        reason=reason,
    )


def plan_bucket_cleanup(
    objects: Sequence[S3Object],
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
        preferred = recipe_latest.get(identity) if recipe_latest else None
        plan = plan_group_cleanup(
            identity,
            groups[identity],
            preferred_key=preferred,
            require_preferred_present=False,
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
                f"and s3:DeleteObject on arn:aws:s3:::{bucket}/*."
            )
        raise RuntimeError(
            f"AWS CLI command failed ({' '.join(cmd)}): {stderr}{hint}"
        )
    return result.stdout


def list_s3_objects(bucket: str, prefix: Optional[str] = None) -> List[S3Object]:
    objects: List[S3Object] = []
    token: Optional[str] = None
    while True:
        cmd = ["aws", "s3api", "list-objects-v2", "--bucket", bucket, "--output", "json"]
        if prefix:
            cmd.extend(["--prefix", prefix])
        if token:
            cmd.extend(["--continuation-token", token])
        raw = _run_aws(cmd, bucket)
        payload = json.loads(raw) if raw.strip() else {}
        for entry in payload.get("Contents") or []:
            objects.append(
                S3Object(
                    key=entry["Key"],
                    size=int(entry.get("Size", 0)),
                    last_modified=parse_iso8601(entry["LastModified"]),
                )
            )
        if payload.get("IsTruncated"):
            token = payload.get("NextContinuationToken")
            if not token:
                break
        else:
            break
    return objects


def delete_s3_object(bucket: str, key: str) -> None:
    _run_aws(
        ["aws", "s3api", "delete-object", "--bucket", bucket, "--key", key],
        bucket,
    )


def format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def execute_plans(
    bucket: str,
    plans: Sequence[GroupCleanupPlan],
    apply: bool,
    ignored: Sequence[str] = (),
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
        for key in plan.delete_keys:
            if apply:
                delete_s3_object(bucket, key)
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
        "--all",
        action="store_true",
        help="Scan the entire bucket and clean up superseded versions for all packages.",
    )
    parser.add_argument(
        "--recipes-dir",
        type=Path,
        default=None,
        help=(
            "Optional recipes/ directory used in --all mode to prefer the current "
            "recipe version when present in S3."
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

    if args.keep_keys:
        plans: List[GroupCleanupPlan] = []
        seen_identities: Set[PackageIdentity] = set()
        for raw_key in args.keep_keys:
            parsed = parse_package_key(raw_key)
            if parsed is None or parsed.is_sidecar:
                raise SystemExit(
                    f"[ERROR] --keep-key must be a valid package archive key "
                    f"(<OpenRecon|FIRE>_<vendor>_<name>_V<version>.zip), got: {raw_key!r}"
                )
            if parsed.identity in seen_identities:
                raise SystemExit(
                    f"[ERROR] Duplicate package group passed via --keep-key: {parsed.identity}"
                )
            seen_identities.add(parsed.identity)
            objects = list_s3_objects(args.bucket, prefix=parsed.identity.prefix)
            plan = plan_group_cleanup(
                parsed.identity,
                objects,
                preferred_key=raw_key,
                require_preferred_present=True,
            )
            if plan is not None:
                plans.append(plan)
        execute_plans(args.bucket, plans, apply=apply)
        return 0

    recipe_latest: Optional[Dict[PackageIdentity, str]] = None
    if args.recipes_dir is not None:
        recipe_latest = load_recipe_latest_keys(args.recipes_dir)
    objects = list_s3_objects(args.bucket)
    plans, ignored = plan_bucket_cleanup(objects, recipe_latest=recipe_latest)
    execute_plans(args.bucket, plans, apply=apply, ignored=ignored)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
