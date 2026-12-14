import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import cleanup_s3_packages as cleanup


def make_obj(
    key: str, timestamp: str, size: int = 1024, etag: str | None = "etag-default"
) -> cleanup.S3Object:
    return cleanup.S3Object(
        key=key,
        size=size,
        last_modified=cleanup.parse_iso8601(timestamp),
        etag=etag,
    )


def write_recipe_fixture(
    recipes_dir: Path,
    dir_name: str,
    *,
    vendor: str = "neurodesk",
    display_name: str,
    package_id: str,
    label_version: str = "VERSION_WILL_BE_REPLACED_BY_SCRIPT",
    params_lines: list[str] | None = None,
) -> Path:
    recipe_dir = recipes_dir / dir_name
    recipe_dir.mkdir(parents=True, exist_ok=True)
    label = {
        "general": {
            "name": {"en": display_name},
            "id": package_id,
            "vendor": vendor,
            "version": label_version,
        }
    }
    (recipe_dir / "OpenReconLabel.json").write_text(json.dumps(label), encoding="utf-8")
    if params_lines is not None:
        (recipe_dir / "params.sh").write_text("\n".join(params_lines) + "\n", encoding="utf-8")
    return recipe_dir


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
            (
                "OpenRecon_neurodesk_afib1_V1.6.0-post1.zip",
                ("OpenRecon", "neurodesk", "afib1"),
                "1.6.0-post1",
                False,
            ),
            (
                "OpenRecon_neurodesk_topofit_V0.2.zip",
                ("OpenRecon", "neurodesk", "topofit"),
                "0.2",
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

    def test_parse_package_key_rejects_unrecognized_and_ambiguous_keys(self):
        for key in (
            "notes.txt",
            "subdir/OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            "OpenRecon_neurodesk_qsmxt_V13.2.0.tar",
            "OpenRecon_neurodesk_qsmxt_latest.zip",
            "FIRE_neurodesk_qsmxt_Vbackup.zip",
            "OpenRecon_neurodesk_qsmxt_Vtest.zip",
            "FIRE_CustomBundle.zip",
            "Other_neurodesk_qsmxt_V13.2.0.zip",
            "OpenRecon_neurodesk_qsmxt_V13.2.0.zip.sig",
        ):
            with self.subTest(key=key):
                self.assertIsNone(cleanup.parse_package_key(key))

    def test_ambiguous_backup_key_cannot_displace_real_archive(self):
        objects = [
            make_obj("FIRE_neurodesk_qsmxt_V13.2.0.zip", "2026-12-01T00:00:00Z"),
            make_obj("FIRE_neurodesk_qsmxt_Vbackup.zip", "2026-12-13T00:00:00Z"),
        ]
        plans, ignored = cleanup.plan_bucket_cleanup(objects)
        self.assertEqual(ignored, ["FIRE_neurodesk_qsmxt_Vbackup.zip"])
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].kept_keys, ("FIRE_neurodesk_qsmxt_V13.2.0.zip",))
        self.assertEqual(plans[0].delete_keys, ())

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
            make_obj("OpenRecon_neurodesk_qsmxt_V12.2.0.zip.sha256", "2026-11-22T10:32:02Z", 80),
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
                "OpenRecon_neurodesk_qsmxt_V12.2.0.zip.sha256",
                "OpenRecon_neurodesk_qsmxt_V12.3.1.zip.sha256",
                "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                "OpenRecon_neurodesk_qsmxt_V12.3.1.zip",
            ),
        )
        self.assertEqual(by_kind["OpenRecon"].delete_bytes, 570)

        self.assertEqual(by_kind["FIRE"].kept_keys, ("FIRE_neurodesk_qsmxt_V13.2.0.zip",))
        self.assertEqual(by_kind["FIRE"].delete_keys, ("FIRE_neurodesk_qsmxt_V12.3.1.zip",))

    def test_incomplete_experimental_upload_does_not_displace_last_verified_release(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "kspacefilter")
        objects = [
            make_obj("OpenRecon_neurodesk_kspacefilter_V0.1.0.zip", "2026-12-01T00:00:00Z", 500),
            make_obj(
                "OpenRecon_neurodesk_kspacefilter_V0.1.0.zip.sha256",
                "2026-12-01T00:00:01Z",
                80,
            ),
            # Sidecar upload failed for V0.2.0:
            make_obj("OpenRecon_neurodesk_kspacefilter_V0.2.0.zip", "2026-12-13T00:00:00Z", 520),
        ]
        # Manual sweep with authoritative V0.2.0 fails closed and deletes nothing.
        plan_authoritative = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_kspacefilter_V0.2.0.zip",
            require_sidecar=True,
            skip_if_preferred_missing=True,
        )
        self.assertIsNotNone(plan_authoritative)
        self.assertTrue(plan_authoritative.skipped)
        self.assertEqual(plan_authoritative.delete_keys, ())

        # Manual sweep without authoritative key also fails closed because V0.2.0 is newer & incomplete.
        plan_fallback = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key=None,
            require_sidecar=True,
        )
        self.assertIsNotNone(plan_fallback)
        self.assertTrue(plan_fallback.skipped)
        self.assertEqual(plan_fallback.delete_keys, ())

        # Once V0.3.0 is completely published with a non-empty .sha256, older versions
        # (including the abandoned V0.2.0) can be cleaned up cleanly.
        completed_v3 = objects + [
            make_obj("OpenRecon_neurodesk_kspacefilter_V0.3.0.zip", "2026-12-14T00:00:00Z", 530),
            make_obj(
                "OpenRecon_neurodesk_kspacefilter_V0.3.0.zip.sha256",
                "2026-12-14T00:00:01Z",
                80,
            ),
        ]
        plan_complete = cleanup.plan_group_cleanup(
            identity,
            completed_v3,
            preferred_key="OpenRecon_neurodesk_kspacefilter_V0.3.0.zip",
            require_sidecar=True,
            skip_if_preferred_missing=True,
        )
        self.assertIsNotNone(plan_complete)
        self.assertFalse(plan_complete.skipped)
        self.assertEqual(
            plan_complete.kept_keys,
            (
                "OpenRecon_neurodesk_kspacefilter_V0.3.0.zip",
                "OpenRecon_neurodesk_kspacefilter_V0.3.0.zip.sha256",
            ),
        )
        self.assertEqual(
            plan_complete.delete_keys,
            (
                "OpenRecon_neurodesk_kspacefilter_V0.1.0.zip.sha256",
                "OpenRecon_neurodesk_kspacefilter_V0.1.0.zip",
                "OpenRecon_neurodesk_kspacefilter_V0.2.0.zip",
            ),
        )

    def test_stale_experimental_sidecar_older_than_zip_is_rejected(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "kspacefilter")
        objects = [
            make_obj("OpenRecon_neurodesk_kspacefilter_V0.1.0.zip", "2026-12-01T00:00:00Z", 500),
            make_obj(
                "OpenRecon_neurodesk_kspacefilter_V0.1.0.zip.sha256",
                "2026-12-01T00:00:01Z",
                80,
            ),
            # Stale orphaned sidecar predating a newly uploaded V0.2.0 ZIP:
            make_obj(
                "OpenRecon_neurodesk_kspacefilter_V0.2.0.zip.sha256",
                "2026-12-10T00:00:00Z",
                80,
            ),
            make_obj("OpenRecon_neurodesk_kspacefilter_V0.2.0.zip", "2026-12-13T00:00:00Z", 520),
        ]
        plan = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_kspacefilter_V0.2.0.zip",
            require_sidecar=True,
            skip_if_preferred_missing=True,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.skipped)
        self.assertEqual(plan.delete_keys, ())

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
            make_obj("OpenRecon_neurodesk_vesselboost_V2.0.5.zip", "2026-10-20T00:00:00Z"),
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

    def test_stale_checkout_cannot_delete_newer_archive_in_s3(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt")
        objects = [
            make_obj("OpenRecon_neurodesk_qsmxt_V12.3.1.zip", "2026-12-06T10:00:00Z"),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T10:00:00Z"),
            make_obj("OpenRecon_neurodesk_qsmxt_V13.3.0.zip", "2026-12-14T10:00:00Z"),
        ]
        plan = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            require_preferred_present=False,
            skip_if_preferred_missing=True,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.skipped)
        self.assertEqual(plan.delete_keys, ())

    def test_keep_key_never_deletes_explicitly_protected_archive_on_timestamp_disagreement(self):
        identity = cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt")
        objects = [
            make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T10:00:00Z"),
            # Stale 1.0.0 re-uploaded later with a newer timestamp:
            make_obj("OpenRecon_neurodesk_qsmxt_V1.0.0.zip", "2026-12-14T10:00:00Z"),
        ]
        plan = cleanup.plan_group_cleanup(
            identity,
            objects,
            preferred_key="OpenRecon_neurodesk_qsmxt_V13.2.0.zip",
            require_preferred_present=True,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.skipped)
        self.assertEqual(plan.delete_keys, ())
        self.assertIn("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", plan.kept_keys)

    def test_verify_remote_ref_blocks_deletion_when_remote_main_moved(self):
        plan = cleanup.GroupCleanupPlan(
            identity=cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt"),
            kept_keys=("OpenRecon_neurodesk_qsmxt_V13.2.0.zip",),
            delete_keys=("OpenRecon_neurodesk_qsmxt_V12.3.1.zip",),
            delete_bytes=100,
            reason="matches authoritative recipe version on main",
        )
        calls = []

        def fake_run(cmd, capture_output=True, text=True, check=False):
            calls.append(list(cmd))
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n", stderr="")
            if "ls-remote" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\trefs/heads/main\n", stderr=""
                )
            raise AssertionError(f"Should abort before calling AWS delete: {cmd}")

        with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as ctx:
                cleanup.execute_plans(
                    "openrecon",
                    [plan],
                    apply=True,
                    verify_remote_ref=(ROOT, "origin", "refs/heads/main"),
                )
        self.assertIn("stale", str(ctx.exception))
        self.assertFalse(any("delete-object" in cmd for cmd in calls))

    def test_verify_remote_ref_revalidates_before_each_delete_and_sends_if_match_etag(self):
        plan = cleanup.GroupCleanupPlan(
            identity=cleanup.PackageIdentity("OpenRecon", "neurodesk", "qsmxt"),
            kept_keys=("OpenRecon_neurodesk_qsmxt_V13.2.0.zip",),
            delete_keys=(
                "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                "OpenRecon_neurodesk_qsmxt_V12.3.1.zip",
            ),
            delete_bytes=200,
            reason="matches authoritative recipe version on main",
            delete_etags=(
                ("OpenRecon_neurodesk_qsmxt_V12.2.0.zip", "etag-1220-1"),
                ("OpenRecon_neurodesk_qsmxt_V12.3.1.zip", "etag-1231-1"),
            ),
        )
        calls = []
        ls_remote_count = {"n": 0}

        def fake_run(cmd, capture_output=True, text=True, check=False):
            calls.append(list(cmd))
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n", stderr=""
                )
            if "ls-remote" in cmd:
                ls_remote_count["n"] += 1
                sha = (
                    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                    if ls_remote_count["n"] == 1
                    else "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{sha}\trefs/heads/main\n", stderr="")
            if "delete-object" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                cleanup.execute_plans(
                    "openrecon",
                    [plan],
                    apply=True,
                    verify_remote_ref=(ROOT, "origin", "refs/heads/main"),
                )

        deletes = [cmd for cmd in calls if "delete-object" in cmd]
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
                    "--if-match",
                    "etag-1220-1",
                ]
            ],
        )

    def test_missing_etag_refuses_unconditional_delete(self):
        with self.assertRaises(RuntimeError) as ctx:
            cleanup.delete_s3_object("openrecon", "OpenRecon_neurodesk_qsmxt_V12.2.0.zip", etag=None)
        self.assertIn("missing ETag", str(ctx.exception))

    def test_dynamic_and_nonstandard_param_assignments_are_rejected(self):
        bad_lines = [
            'export fireBundleName="FIRE_neurodesk_other_V${version}"',
            'declare -x fireBundleName="FIRE_neurodesk_other_V1.0.0"',
            'export toolName=foo fireBundleName=FIRE_neurodesk_other_V1.0.0',
            'version+=.1',
            'version[0]=2.0.0',
            'unset fireBundleName',
            'unset "openrecon_version"',
            'unset -- openrecon_version',
            'unset tmp openrecon_version',
        ]
        for bad_line in bad_lines:
            with self.subTest(line=bad_line), tempfile.TemporaryDirectory() as tmpdir:
                recipes = Path(tmpdir) / "recipes"
                write_recipe_fixture(
                    recipes,
                    "dynamicfire",
                    display_name="dynamicfire",
                    package_id="dynamicfire",
                    params_lines=["export version=1.0.0", bad_line],
                )
                with self.assertRaises(ValueError):
                    cleanup.load_recipe_catalog(recipes)

    def test_stale_rerun_disagreeing_with_authoritative_main_skips_deletion(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recipes = root / "recipes"
            write_recipe_fixture(
                recipes,
                "qsmxt",
                display_name="qsmxt",
                package_id="qsmxt",
                params_lines=["export version=13.2.0"],
            )
            calls = []

            def fake_run(cmd, capture_output=True, text=True, check=False):
                calls.append(list(cmd))
                raise AssertionError("Should skip without listing or deleting when stale key disagrees")

            with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
                rc = cleanup.main(
                    [
                        "--bucket",
                        "openrecon",
                        "--recipes-dir",
                        str(recipes),
                        "--keep-key",
                        "OpenRecon_neurodesk_qsmxt_V12.3.1.zip",
                        "--apply",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, [])

    def test_authoritative_sweep_skips_when_main_version_not_yet_uploaded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recipes = root / "recipes"
            write_recipe_fixture(
                recipes,
                "qsmxt",
                display_name="qsmxt",
                package_id="qsmxt",
                params_lines=["export version=14.0.0"],
            )
            catalog = cleanup.load_recipe_catalog(recipes)
            # Only older versions are in S3 while 14.0.0 is still building.
            objects = [
                make_obj("OpenRecon_neurodesk_qsmxt_V12.3.1.zip", "2026-12-06T10:00:00Z"),
                make_obj("OpenRecon_neurodesk_qsmxt_V13.2.0.zip", "2026-12-13T10:00:00Z"),
            ]
            plans, _ = cleanup.plan_bucket_cleanup(objects, recipe_catalog=catalog)
            self.assertEqual(len(plans), 1)
            self.assertTrue(plans[0].skipped)
            self.assertEqual(plans[0].delete_keys, ())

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

    def test_load_recipe_catalog_handles_overrides_fallbacks_experimental_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recipes = root / "recipes"
            config_dir = root / ".github" / "workflows"
            config_dir.mkdir(parents=True)
            (config_dir / "build-config.json").write_text(
                json.dumps(
                    {
                        "default": {"autoBuild": True},
                        "rawexp": {
                            "autoBuild": True,
                            "buildProfile": "experimental-openrecon-raw",
                        },
                    }
                ),
                encoding="utf-8",
            )
            write_recipe_fixture(
                recipes,
                "frisgo",
                display_name="frisgo",
                package_id="frisgo",
                params_lines=["export version=2.10.0", "export openrecon_version=2.10.3"],
            )
            write_recipe_fixture(
                recipes,
                "mp2ragedenoise",
                display_name="MP2RAGE Denoise",
                package_id="mp2ragedenoise",
                params_lines=["export version=0.1.0"],
            )
            write_recipe_fixture(
                recipes,
                "cbsb0stats",
                vendor="MPGCBS",
                display_name="cbsb0stats",
                package_id="cbsb0stats",
                params_lines=["export version=1.2.0"],
            )
            write_recipe_fixture(
                recipes,
                "customfire",
                display_name="customfire",
                package_id="customfire",
                params_lines=["export version=1.0.0", "export fireBundleName=FIRE_CustomBundle"],
            )
            write_recipe_fixture(
                recipes,
                "rawexp",
                display_name="rawexp experimental",
                package_id="rawexp",
                label_version="0.1.0",
                params_lines=["export version=0.1.0"],
            )

            catalog = cleanup.load_recipe_catalog(recipes)
            self.assertEqual(
                catalog.by_identity[cleanup.PackageIdentity("OpenRecon", "neurodesk", "frisgo")].expected_key,
                "OpenRecon_neurodesk_frisgo_V2.10.3.zip",
            )
            self.assertEqual(
                catalog.by_identity[cleanup.PackageIdentity("FIRE", "neurodesk", "frisgo")].expected_key,
                "FIRE_neurodesk_frisgo_V2.10.3.zip",
            )
            self.assertEqual(
                catalog.by_identity[
                    cleanup.PackageIdentity("OpenRecon", "neurodesk", "mp2ragedenoise")
                ].expected_key,
                "OpenRecon_neurodesk_mp2ragedenoise_V0.1.0.zip",
            )
            self.assertEqual(
                catalog.by_identity[
                    cleanup.PackageIdentity("OpenRecon", "MPGCBS", "cbsb0stats")
                ].expected_key,
                "OpenRecon_MPGCBS_cbsb0stats_V1.2.0.zip",
            )
            self.assertEqual(catalog.unmanaged_fire_keys, {"customfire": "FIRE_CustomBundle.zip"})
            raw_target = catalog.by_identity[
                cleanup.PackageIdentity("OpenRecon", "neurodesk", "rawexp")
            ]
            self.assertTrue(raw_target.require_sidecar)
            self.assertNotIn(
                cleanup.PackageIdentity("FIRE", "neurodesk", "rawexp"), catalog.by_identity
            )

            # Duplicate package identity across two recipes must fail loudly.
            write_recipe_fixture(
                recipes,
                "frisgo_dup",
                display_name="frisgo",
                package_id="frisgo",
                params_lines=["export version=3.0.0"],
            )
            with self.assertRaises(ValueError):
                cleanup.load_recipe_catalog(recipes)

    def test_checked_in_recipes_load_without_duplicates_or_hardcoded_versions(self):
        catalog = cleanup.load_recipe_catalog(ROOT / "recipes")
        recipe_dirs = [
            p.name
            for p in (ROOT / "recipes").iterdir()
            if p.is_dir() and (p / "OpenReconLabel.json").is_file()
        ]
        self.assertGreater(len(recipe_dirs), 0)
        for name in recipe_dirs:
            with self.subTest(recipe=name):
                self.assertIn(name, catalog.by_recipe)
                self.assertGreaterEqual(len(catalog.by_recipe[name]), 1)
                for target in catalog.by_recipe[name]:
                    self.assertIsNotNone(cleanup.parse_package_key(target.expected_key))

    def test_custom_fire_bundle_override_is_safely_skipped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recipes = root / "recipes"
            write_recipe_fixture(
                recipes,
                "customfire",
                display_name="customfire",
                package_id="customfire",
                params_lines=["export version=1.1.0", "export fireBundleName=FIRE_CustomBundle"],
            )
            calls = []

            def fake_run(cmd, capture_output=True, text=True, check=False):
                calls.append(list(cmd))
                if "list-objects-v2" in cmd:
                    payload = {
                        "Contents": [
                            {
                                "Key": "OpenRecon_neurodesk_customfire_V1.0.0.zip",
                                "Size": 100,
                                "LastModified": "2026-11-01T00:00:00Z",
                                "ETag": '"etag-cf-100"',
                            },
                            {
                                "Key": "OpenRecon_neurodesk_customfire_V1.1.0.zip",
                                "Size": 120,
                                "LastModified": "2026-12-01T00:00:00Z",
                                "ETag": '"etag-cf-110"',
                            },
                        ],
                        "IsTruncated": False,
                    }
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
                rc = cleanup.main(
                    [
                        "--bucket",
                        "openrecon",
                        "--recipes-dir",
                        str(recipes),
                        "--applications-json",
                        '["customfire"]',
                        "--apply",
                    ]
                )
            self.assertEqual(rc, 0)
            deletes = [cmd for cmd in calls if "delete-object" in cmd]
            self.assertEqual(len(deletes), 1)
            self.assertIn("OpenRecon_neurodesk_customfire_V1.0.0.zip", deletes[0])

            # --keep-key with --skip-unmanaged-keep-keys also skips FIRE_CustomBundle.zip.
            with patch.object(cleanup.subprocess, "run", side_effect=fake_run):
                rc2 = cleanup.main(
                    [
                        "--bucket",
                        "openrecon",
                        "--keep-key",
                        "FIRE_CustomBundle.zip",
                        "--skip-unmanaged-keep-keys",
                        "--apply",
                    ]
                )
            self.assertEqual(rc2, 0)

    def test_cli_explicit_no_paginate_dry_run_apply_and_incomplete_page_failure(self):
        pages = [
            {
                "Contents": [
                    {
                        "Key": "OpenRecon_neurodesk_qsmxt_V12.2.0.zip",
                        "Size": 100,
                        "LastModified": "2026-11-22T10:32:01.000Z",
                        "ETag": '"etag-v1220"',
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
                        "ETag": '"etag-v1320"',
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
        self.assertIn("--no-paginate", dry_calls[0])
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
                    "--if-match",
                    "etag-v1220",
                ]
            ],
        )

        # Truncated response without NextContinuationToken must fail closed.
        broken_page = subprocess.CompletedProcess(
            ["aws", "s3api", "list-objects-v2"],
            0,
            stdout=json.dumps({"Contents": [], "IsTruncated": True}),
            stderr="",
        )
        with patch.object(cleanup.subprocess, "run", return_value=broken_page):
            with self.assertRaises(RuntimeError):
                cleanup.list_s3_objects("openrecon")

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
        self.assertIn("s3:GetObject", str(ctx.exception))
        self.assertIn("s3:DeleteObject", str(ctx.exception))

    def test_all_cleanup_workflows_share_concurrency_and_use_authoritative_main(self):
        build_apps = (ROOT / ".github/workflows/build-apps.yml").read_text(encoding="utf-8")
        experimental = (ROOT / ".github/workflows/build-experimental-openrecon.yml").read_text(
            encoding="utf-8"
        )
        sweep = (ROOT / ".github/workflows/cleanup-s3-packages.yml").read_text(encoding="utf-8")

        for name, text in (
            ("build-apps.yml", build_apps),
            ("build-experimental-openrecon.yml", experimental),
            ("cleanup-s3-packages.yml", sweep),
        ):
            with self.subTest(workflow=name):
                self.assertIn("group: s3-openrecon-cleanup", text)
                self.assertIn("cancel-in-progress: false", text)
                self.assertIn("queue: max", text)
                self.assertIn("ref: main", text)
                self.assertIn("python3 .github/scripts/cleanup_s3_packages.py", text)
                self.assertIn("--recipes-dir recipes", text)
                self.assertIn("--verify-remote-ref origin refs/heads/main", text)

        self.assertIn(
            "if: success() && github.repository == 'neurodesk/openrecon' && github.ref == 'refs/heads/main'",
            build_apps,
        )
        self.assertIn(
            "if: success() && github.repository == 'neurodesk/openrecon' && github.ref == 'refs/heads/main'",
            experimental,
        )
        self.assertIn("group: build-apps-${{ matrix.application }}", build_apps)
        self.assertIn('--applications-json "$APPLICATIONS"', build_apps)
        self.assertIn('--applications-json "$APPLICATIONS"', experimental)
        # Experimental publish verifies downloaded ZIP bytes before uploading .sha256 sidecar.
        self.assertLess(
            experimental.index('sha256sum --check "$ZIPFILE.sha256"'),
            experimental.index('--key "$ZIPNAME.sha256"'),
        )
        self.assertIn("default: false", sweep)
        self.assertIn("--all", sweep)


if __name__ == "__main__":
    unittest.main()
