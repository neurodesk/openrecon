from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import cleanup_s3_packages as cleanup


def make_obj(key: str, timestamp: str, size: int = 1024) -> cleanup.S3Object:
    return cleanup.S3Object(
        key=key,
        size=size,
        last_modified=cleanup.parse_iso8601(timestamp),
    )


class CleanupS3PackagesTests(unittest.TestCase):
    def test_parse_package_key_accepts_valid_archives_and_sidecars(self):
        cases = [
            (
                "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                ("OpenRecon", "neurodesk", "qsmxt"),
                "13.2.0",
                False,
            ),
            (
                "FIRE_neurodesk_qsmxt_V13.2.0.zip",
                ("FIRE", "neurodesk", "qsmxt"),
                "13.2.0",
                False,
            ),
            (
                "OpenRecon_neurodesk_kspacefilter_V0.1.0.zip.sha256",
                ("OpenRecon", "neurodesk", "kspacefilter"),
                "0.1.0",
                True,
            ),
            (
                "OpenRecon_MPGCBS_cbsb0stats_V1.2.0.zip",
                ("OpenRecon", "MPGCBS", "cbsb0stats"),
                "1.2.0",
                False,
            ),
            (
                "OpenRecon_neurodesk_ME-ICA_V4.0.4.zip",
                ("OpenRecon", "neurodesk", "ME-ICA"),
                "4.0.4",
                False,
            ),
            (
                "OpenRecon_neurodesk_frisgo_V2.10.0-build20261005.zip",
                ("OpenRecon", "neurodesk", "frisgo"),
                "2.10.0-build20261005",
                False,
            ),
        ]
        for key, expected_identity, expected_version, expected_sidecar in cases:
            with self.subTest(key=key):
                parsed = cleanup.parse_package_key(key)
                self.assertIsNotNone(parsed)
                self.assertEqual(
                    (parsed.identity.kind, parsed.identity.vendor, parsed.identity.name),
                    expected_identity,
                )
                self.assertEqual(parsed.version, expected_version)
                self.assertEqual(parsed.is_sidecar, expected_sidecar)

    def test_parse_package_key_rejects_unrecognized_keys(self):
        for key in (
            "notes.txt",
            "subdir/OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            "OpenRecon_neurodesk_qsmxt_V13.2.0.tar",
            "OpenRecon_neurodesk_qsmxt_latest.zip",
            "Other_neurodesk_qsmxt_V13.2.0.zip",
            "OpenRecon_neurodesk_qsmxt_V13.2.0.zip.sig",
        ):
            with self.subTest(key=key):
                self.assertIsNone(cleanup.parse_package_key(key))

    def test_single_latest_version_is_never_deleted(self):
        objects = [
            make_obj("OpenRecon_neurodesk_LCModel_V6.3.0.zip", "2025-01-01T00:00:00Z"),
            make_obj("FIRE_neurodesk_LCModel_V6.3.0.zip", "2025-01-01T00:00:00Z"),
        ]
        plans, ignored = cleanup.plan_bucket_cleanup(objects)
        self.assertEqual(ignored, [])
        self.assertEqual(len(plans), 2)
        for plan in plans:
            self.assertEqual(plan.delete_keys, ())
            self.assertEqual(len(plan.kept_keys), 1)

    def test_older_versions_and_old_sidecars_are_deleted_once_newer_version_exists(self):
        objects = [
            make_obj("OpenRecon_neurodesk_qsmxt_V12.2.0.zip", "2026-11-22T10:32:01Z", 200),
            make_obj("OpenRecon_neurodesk_qsmxt_V12.3.1.zip", "2026-12-06T10:22:15Z", 210),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T21:43:05Z", 220),
            make_obj("OpenRecon_neurodesk_qsmxt_V12.3.1.zip.sha256", "2026-12-06T10:22:16Z", 80),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip.sha256", "2026-12-13T21:43:06Z", 80),
            make_obj("FIRE_neurodesk_qsmxt_V12.3.1.zip", "2026-12-06T10:22:59Z", 190),
            make_obj("FIRE_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T21:43:39Z", 195),
            make_obj("manual-README.txt", "2026-01-01T00:00:00Z", 50),
        ]
        plans, ignored = cleanup.plan_bucket_cleanup(objects)
        self.assertEqual(ignored, ["manual-README.txt"])
        by_kind = {plan.identity.kind: plan for plan in plans}

        self.assertEqual(
            by_kind["OpenRecon"].kept_keys,
            (
                "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                "OpenRecon_neurodesk_qsmxt_V13.2.0.zip.sha256",
            ),
        )
        self.assertEqual(
            by_kind["OpenRecon"].delete_keys,
            (
                "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                "OpenRecon_neurodesk_qsmxt_V12.3.1.zip",
                "OpenRecon_neurodesk_qsmxt_V12.3.1.zip.sha256",
            ),
        )
        self.assertEqual(by_kind["OpenRecon"].delete_bytes, 490)

        self.assertEqual(by_kind["FIRE"].kept_keys, ("FIRE_neurodesk_qsmxt_V13.2.0.zip",))
        self.assertEqual(by_kind["FIRE"].delete_keys, ("FIRE_neurodesk_qsmxt_V12.3.1.zip",))

    def test_sibling_package_names_do_not_collide(self):
        objects = [
            make_obj("OpenRecon_neurodesk_b0map_V1.0.0.zip", "2026-10-01T00:00:00Z"),
            make_obj("OpenRecon_neurodesk_b0mapromeo_V1.4.3.zip", "2026-12-01T00:00:00Z"),
            make_obj("OpenRecon_neurodesk_spinalcordtoolbox_V7.3.4.zip", "2026-10-01T00:00:00Z"),
            make_obj("OpenRecon_neurodesk_spinalcordtoolboxgpu_V7.3.4.zip", "2026-10-01T00:00:00Z"),
        ]
        plans, _ = cleanup.plan_bucket_cleanup(objects)
        self.assertEqual(len(plans), 4)
        for plan in plans:
            self.assertEqual(plan.delete_keys, ())

    def test_recipe_current_version_wins_even_when_version_number_decreased(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "vesselboost")
        objects = [
            make_obj("OpenRecon_neurodesk_vesselboost_V2.0.64.zip", "2026-10-15T00:00:00Z"),
            make_obj("OpenRecon_neurodesk_vesselboost_V2.0.5.zip", "2026-10-10T00:00:00Z"),
        ]
        plan = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_vesselboost_V2.0.5.zip",
            require_preferred_present=False,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.kept_keys, ("OpenRecon_neurodesk_vesselboost_V2.0.5.zip",))
        self.assertEqual(plan.delete_keys, ("OpenRecon_neurodesk_vesselboost_V2.0.64.zip",))

    def test_post_publish_refuses_to_delete_when_new_archive_missing_or_empty(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt")
        existing = [
            make_obj("OpenRecon_neurodesk_qsmxt_V12.3.1.zip", "2026-12-06T10:22:15Z"),
        ]
        with self.assertRaises(RuntimeError):
            cleanup.plan_group_cleanup(
                identity,
                existing,
                preferred_key="OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                require_preferred_present=True,
            )

        empty_new = existing + [
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T21:43:05Z", size=0),
        ]
        with self.assertRaises(RuntimeError):
            cleanup.plan_group_cleanup(
                identity,
                empty_new,
                preferred_key="OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                require_preferred_present=True,
            )

    def test_post_publish_preserves_newer_archive_on_out_of_order_completion(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt")
        objects = [
            make_obj("OpenRecon_neurodesk_qsmxt_V12.2.0.zip", "2026-11-22T10:00:00Z"),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T10:00:00Z"),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.3.0.zip", "2026-12-13T10:05:00Z"),
        ]
        plan = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            require_preferred_present=True,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.kept_keys, ("OpenRecon_neurodesk_qsmxt_V13.3.0.zip",))
        self.assertEqual(
            plan.delete_keys,
            (
                "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            ),
        )

    def test_load_recipe_latest_keys_resolves_checked_in_recipes(self):
        latest = cleanup.load_recipe_latest_keys(ROOT / "recipes")
        self.assertEqual(
            latest[cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt")],
            "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
        )
        self.assertEqual(
            latest[cleanup.PackageIdentity("FIRE", "neurodesk", "qsmxt")],
            "FIRE_neurodesk_qsmxt_V13.2.0.zip",
        )
        # Uses openrecon_version override from params.sh.
        self.assertEqual(
            latest[cleanup.PackageIdentity("OpenRecon", "neurodesk", "frisgo")],
            "OpenRecon_neurodesk_frisgo_V2.10.3.zip",
        )
        # Uses general.id fallback when general.name.en has spaces.
        self.assertEqual(
            latest[cleanup.PackageIdentity("OpenRecon", "neurodesk", "mp2ragedenoise")],
            "OpenRecon_neurodesk_mp2ragedenoise_V0.1.0.zip",
        )
        # Uses non-default vendor from OpenReconLabel.json.
        self.assertEqual(
            latest[cleanup.PackageIdentity("OpenRecon", "MPGCBS", "cbsb0stats")],
            "OpenRecon_MPGCBS_cbsb0stats_V1.2.0.zip",
        )

    def test_cli_pagination_dry_run_and_apply(self):
        pages = [
            {
                "Contents": [
                    {
                        "Key": "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                        "Size": 100,
                        "LastModified": "2026-11-22T10:32:01.000Z",
                    }
                ],
                "IsTruncated": True,
                "NextContinuationToken": "page-2",
            },
            {
                "Contents": [
                    {
                        "Key": "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                        "Size": 120,
                        "LastModified": "2026-12-13T21:43:05.000Z",
                    }
                ],
                "IsTruncated": False,
            },
        ]

        def run_with_mode(mode_flag: str):
            calls = []
            page_index = {"i": 0}

            def fake_run(cmd, capture_output=True, text=True, check=False):
                calls.append(list(cmd))
                if "list-objects-v2" in cmd:
                    payload = pages[page_index["i"]]
                    page_index["i"] += 1
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
                if "delete-object" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected AWS command: {cmd}")

            with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
                rc = cleanup.main(
                    [
                        "--bucket",
                        "openrecon",
                        "--keep-key",
                        "OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
                        mode_flag,
                    ]
                )
            self.assertEqual(rc, 0)
            return calls

        dry_calls = run_with_mode("--dry-run")
        self.assertEqual(len(dry_calls), 2)
        self.assertIn("--continuation-token", dry_calls[1])
        self.assertFalse(any("delete-object" in cmd for cmd in dry_calls))

        apply_calls = run_with_mode("--apply")
        deletes = [cmd for cmd in apply_calls if "delete-object" in cmd]
        self.assertEqual(
            deletes,
            [
                [
                    "aws",
                    "s3api",
                    "delete-object",
                    "--bucket",
                    "openrecon",
                    "--key",
                    "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                ]
            ],
        )

    def test_access_denied_includes_permission_hint(self):
        failed = subprocess.CompletedProcess(
            ["aws", "s3api", "list-objects-v2"],
            254,
            stdout="",
            stderr="An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied",
        )
        with patch.object(cleanup.subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError) as ctx:
                cleanup.list_s3_objects("openrecon", prefix="OpenRecon_neurodesk_qsmxt_V")
        self.assertIn("s3:ListBucket", str(ctx.exception))
        self.assertIn("s3:DeleteObject", str(ctx.exception))

    def test_workflows_wire_s3_cleanup(self):
        build_apps = (ROOT / ".github/workflows/build-apps.yml").read_text(encoding="utf-8")
        self.assertIn("group: build-apps-${{ matrix.application }}", build_apps)
        self.assertIn("python3 .github/scripts/cleanup_s3_packages.py", build_apps)
        self.assertIn('--keep-key "${IMAGENAME}.zip"', build_apps)
        self.assertIn('--keep-key "${FIRE_IMAGENAME}.zip"', build_apps)

        experimental = (ROOT / ".github/workflows/build-experimental-openrecon.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("python3 .github/scripts/cleanup_s3_packages.py", experimental)
        self.assertIn('--keep-key "$ZIPNAME"', experimental)

        sweep = (ROOT / ".github/workflows/cleanup-s3-packages.yml").read_text(encoding="utf-8")
        self.assertIn("default: false", sweep)
        self.assertIn("--recipes-dir recipes", sweep)
        self.assertIn("--all", sweep)


if __name__ == "__main__":
    unittest.main()
