import io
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
import close_superseded_issues as autoclose


def make_issue(
    number: int,
    title: str,
    *,
    state: str = "open",
    comment_count: int = 0,
    assignees: tuple[str, ...] = (),
    is_pull_request: bool = False,
) -> autoclose.IssueSummary:
    return autoclose.IssueSummary(
        number=number,
        title=title,
        state=state,
        comment_count=comment_count,
        assignees=assignees,
        is_pull_request=is_pull_request,
    )


def make_rest_issue(
    number: int,
    title: str,
    *,
    state: str = "open",
    comments: int = 0,
    assignees: list[dict] | None = None,
    assignee: dict | None = None,
    is_pull_request: bool = False,
) -> dict:
    payload: dict = {
        "number": number,
        "title": title,
        "state": state,
        "comments": comments,
        "assignees": assignees if assignees is not None else [],
        "assignee": assignee,
    }
    if is_pull_request:
        payload["pull_request"] = {"url": f"https://api.github.com/repos/neurodesk/openrecon/pulls/{number}"}
    return payload


class CloseSupersededIssuesTests(unittest.TestCase):
    def test_parse_openrecon_image_name_accepts_valid_names_and_rejects_invalid(self):
        valid_cases = [
            (
                "OpenRecon_neurodesk_spinalcordtoolbox_V7.4.0",
                ("neurodesk", "spinalcordtoolbox"),
                "7.4.0",
            ),
            (
                "OpenRecon_neurodesk_spinalcordtoolboxlite_V7.4.0",
                ("neurodesk", "spinalcordtoolboxlite"),
                "7.4.0",
            ),
            (
                "OpenRecon_neurodesk_spinalcordtoolbox_lite_V7.3.4",
                ("neurodesk", "spinalcordtoolbox_lite"),
                "7.3.4",
            ),
            (
                "OpenRecon_MPGCBS_cbsb0stats_V1.2.0",
                ("MPGCBS", "cbsb0stats"),
                "1.2.0",
            ),
            (
                "OpenRecon_neurodesk_ME-ICA_V4.0.4",
                ("neurodesk", "ME-ICA"),
                "4.0.4",
            ),
            (
                "OpenRecon_neurodesk_noddi-webapp_V0.10.20261220",
                ("neurodesk", "noddi-webapp"),
                "0.10.20261220",
            ),
            (
                "OpenRecon_neurodesk_frisgo_V2.10.0-build20261005",
                ("neurodesk", "frisgo"),
                "2.10.0-build20261005",
            ),
            (
                "OpenRecon_neurodesk_afib1_V1.6.0.post1",
                ("neurodesk", "afib1"),
                "1.6.0.post1",
            ),
        ]
        for raw, expected_identity, expected_version in valid_cases:
            with self.subTest(raw=raw):
                parsed = autoclose.parse_openrecon_image_name(raw)
                self.assertIsNotNone(parsed)
                self.assertEqual((parsed.identity.vendor, parsed.identity.name), expected_identity)
                self.assertEqual(parsed.version, expected_version)

        for bad in (
            "",
            "FIRE_neurodesk_qsmxt_V14.0.0",
            "OpenRecon_neurodesk_qsmxt_V14.0.0.zip",
            "OpenRecon_neurodesk_qsmxt_Vtest",
            "OpenRecon_neurodesk_qsmxt_latest",
            "OpenRecon_neurodesk__V1.0.0",
            "OpenRecon_qsmxt_V1.0.0",
            "OpenRecon_neurodesk_qsmxt_V1.0.0 extra",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(autoclose.parse_openrecon_image_name(bad))

    def test_parse_container_issue_title_handles_dual_legacy_and_rejects_annotated_titles(self):
        dual = autoclose.parse_container_issue_title(
            "New container OpenRecon_neurodesk_qsmxt_V14.0.0 / FIRE_neurodesk_qsmxt_V14.0.0"
        )
        self.assertIsNotNone(dual)
        self.assertEqual(dual.identity, autoclose.ContainerIdentity("neurodesk", "qsmxt"))
        self.assertEqual(dual.version, "14.0.0")

        legacy = autoclose.parse_container_issue_title(
            "New container OpenRecon_neurodesk_musclemap_V1.3.12"
        )
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy.identity, autoclose.ContainerIdentity("neurodesk", "musclemap"))
        self.assertEqual(legacy.version, "1.3.12")

        custom_fire = autoclose.parse_container_issue_title(
            "New container OpenRecon_neurodesk_customfire_V1.1.0 / FIRE_CustomBundle"
        )
        self.assertIsNotNone(custom_fire)
        self.assertEqual(custom_fire.identity, autoclose.ContainerIdentity("neurodesk", "customfire"))

        for non_matching in (
            "New container OpenRecon_neurodesk_qsmxt_V14.0.0 / FIRE_neurodesk_qsmxt_V14.0.0 (hold)",
            "Bug: OpenRecon_neurodesk_qsmxt_V14.0.0 crashes",
            "New container FIRE_neurodesk_qsmxt_V14.0.0",
            "New container OpenRecon_neurodesk_qsmxt_Vtest / FIRE_neurodesk_qsmxt_Vtest",
        ):
            with self.subTest(title=non_matching):
                self.assertIsNone(autoclose.parse_container_issue_title(non_matching))

    def test_exact_app_name_match_prevents_spinalcordtoolbox_and_prefix_collisions(self):
        issues = [
            make_issue(
                701,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_V7.3.5 / FIRE_neurodesk_spinalcordtoolbox_V7.3.5",
            ),
            make_issue(
                702,
                "New container OpenRecon_neurodesk_spinalcordtoolboxlite_V7.4.0 / FIRE_neurodesk_spinalcordtoolboxlite_V7.4.0",
            ),
            make_issue(
                703,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_lite_V7.3.4 / FIRE_neurodesk_spinalcordtoolbox_lite_V7.3.4",
            ),
            make_issue(
                704,
                "New container OpenRecon_neurodesk_spinalcordtoolboxgpu_V7.3.4 / FIRE_neurodesk_spinalcordtoolboxgpu_V7.3.4",
            ),
            make_issue(
                705,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_gpu_V7.3.4 / FIRE_neurodesk_spinalcordtoolbox_gpu_V7.3.4",
            ),
            make_issue(
                720,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_V7.4.0 / FIRE_neurodesk_spinalcordtoolbox_V7.4.0",
            ),
        ]

        plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_spinalcordtoolbox_V7.4.0",
            new_issue_number=720,
            issues=issues,
        )
        self.assertEqual([i.number for i in plan.to_close], [701])
        self.assertEqual([s.number for s in plan.skipped], [720])

        # Reverse direction: spinalcordtoolboxlite must NOT close spinalcordtoolbox.
        lite_plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_spinalcordtoolboxlite_V7.5.0",
            new_issue_number=730,
            issues=issues,
        )
        self.assertEqual([i.number for i in lite_plan.to_close], [702])

    def test_prefix_similar_apps_and_different_vendors_never_collide(self):
        issues = [
            make_issue(
                600,
                "New container OpenRecon_neurodesk_ants_V0.7.20261219 / FIRE_neurodesk_ants_V0.7.20261219",
            ),
            make_issue(
                601,
                "New container OpenRecon_neurodesk_antsdenoise_V0.5.20261219 / FIRE_neurodesk_antsdenoise_V0.5.20261219",
            ),
            make_issue(
                602,
                "New container OpenRecon_neurodesk_b0map_V1.0.0 / FIRE_neurodesk_b0map_V1.0.0",
            ),
            make_issue(
                603,
                "New container OpenRecon_neurodesk_b0mapromeo_V1.4.3 / FIRE_neurodesk_b0mapromeo_V1.4.3",
            ),
            make_issue(
                604,
                "New container OpenRecon_MPGCBS_cbsb0stats_V1.2.0 / FIRE_MPGCBS_cbsb0stats_V1.2.0",
            ),
            make_issue(
                605,
                "New container OpenRecon_neurodesk_cbsb0stats_V1.2.0 / FIRE_neurodesk_cbsb0stats_V1.2.0",
            ),
        ]

        ants_plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_ants_V0.7.20261230",
            new_issue_number=706,
            issues=issues,
        )
        self.assertEqual([i.number for i in ants_plan.to_close], [600])

        b0_plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_b0map_V1.1.0",
            new_issue_number=710,
            issues=issues,
        )
        self.assertEqual([i.number for i in b0_plan.to_close], [602])

        vendor_plan = autoclose.plan_superseded_closures(
            "OpenRecon_MPGCBS_cbsb0stats_V1.4.0",
            new_issue_number=712,
            issues=issues,
        )
        self.assertEqual([i.number for i in vendor_plan.to_close], [604])

    def test_strictly_lower_number_guard_skips_same_and_higher_numbered_issues(self):
        issues = [
            make_issue(
                663,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261225 / FIRE_neurodesk_cartilaget1rho_V0.2.20261225",
            ),
            make_issue(
                725,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261230 / FIRE_neurodesk_cartilaget1rho_V0.2.20261230",
            ),
            make_issue(
                730,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20270102 / FIRE_neurodesk_cartilaget1rho_V0.2.20270102",
            ),
        ]

        plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_cartilaget1rho_V0.2.20261230",
            new_issue_number=725,
            issues=issues,
        )
        self.assertEqual([i.number for i in plan.to_close], [663])
        skipped_by_num = {s.number: s.reason for s in plan.skipped}
        self.assertIn(725, skipped_by_num)
        self.assertIn("replacement", skipped_by_num[725])
        self.assertIn(730, skipped_by_num)
        self.assertIn("greater than", skipped_by_num[730])

    def test_assignee_and_comment_guards_skip_issues_with_any_activity(self):
        issues = [
            make_issue(
                500,
                "New container OpenRecon_neurodesk_qsmxt_V12.0.0",
            ),
            make_issue(
                550,
                "New container OpenRecon_neurodesk_qsmxt_V13.0.0 / FIRE_neurodesk_qsmxt_V13.0.0",
                assignees=("stebo85",),
            ),
            make_issue(
                560,
                "New container OpenRecon_neurodesk_qsmxt_V13.1.0 / FIRE_neurodesk_qsmxt_V13.1.0",
                comment_count=1,
            ),
            make_issue(
                570,
                "New container OpenRecon_neurodesk_qsmxt_V13.2.0 / FIRE_neurodesk_qsmxt_V13.2.0",
                assignees=("vnm-neurodesk",),
                comment_count=2,
            ),
            make_issue(
                580,
                "New container OpenRecon_neurodesk_qsmxt_V13.3.0 / FIRE_neurodesk_qsmxt_V13.3.0",
                state="closed",
            ),
            make_issue(
                590,
                "New container OpenRecon_neurodesk_qsmxt_V13.4.0 / FIRE_neurodesk_qsmxt_V13.4.0",
                is_pull_request=True,
            ),
            make_issue(
                600,
                "New container OpenRecon_neurodesk_qsmxt_V13.5.0 / FIRE_neurodesk_qsmxt_V13.5.0",
            ),
        ]

        plan = autoclose.plan_superseded_closures(
            "OpenRecon_neurodesk_qsmxt_V14.0.0",
            new_issue_number=699,
            issues=issues,
        )
        self.assertEqual([i.number for i in plan.to_close], [500, 600])
        skipped_by_num = {s.number: s.reason for s in plan.skipped}
        self.assertEqual(set(skipped_by_num), {550, 560, 570})
        self.assertIn("assignee", skipped_by_num[550])
        self.assertIn("1 comment", skipped_by_num[560])
        self.assertIn("assignee", skipped_by_num[570])

    def test_parse_github_issue_payload_fails_closed_on_missing_or_bad_metadata(self):
        # Singular assignee fallback must be captured even if assignees list is empty.
        parsed = autoclose.parse_github_issue_payload(
            make_rest_issue(
                610,
                "New container OpenRecon_neurodesk_qsmxt_V13.2.0 / FIRE_neurodesk_qsmxt_V13.2.0",
                assignee={"login": "tester"},
                assignees=[],
            )
        )
        self.assertEqual(parsed.assignees, ("tester",))

        bad_payloads = [
            "not-a-dict",
            {"number": 0, "title": "x", "state": "open", "comments": 0, "assignees": []},
            {"number": True, "title": "x", "state": "open", "comments": 0, "assignees": []},
            {"number": 10, "title": "x", "state": "open", "assignees": []},  # missing comments
            {"number": 10, "title": "x", "state": "open", "comments": True, "assignees": []},
            {"number": 10, "title": "x", "state": "open", "comments": -1, "assignees": []},
            {"number": 10, "title": "x", "state": "open", "comments": 0},  # missing assignees
            {"number": 10, "title": "x", "state": "open", "comments": 0, "assignees": None},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    autoclose.parse_github_issue_payload(payload)

    def test_parse_issue_url_and_url_file_validate_repo_and_format(self):
        self.assertEqual(
            autoclose.parse_issue_url(
                "https://github.com/neurodesk/openrecon/issues/725",
                expected_repo="neurodesk/openrecon",
            ),
            725,
        )
        self.assertEqual(
            autoclose.parse_issue_url(
                "https://github.com/Neurodesk/OpenRecon/issues/725/",
                expected_repo="neurodesk/openrecon",
            ),
            725,
        )

        with self.assertRaises(ValueError):
            autoclose.parse_issue_url(
                "https://github.com/otherorg/openrecon/issues/725",
                expected_repo="neurodesk/openrecon",
            )
        with self.assertRaises(ValueError):
            autoclose.parse_issue_url(
                "https://github.com/neurodesk/openrecon/pull/724",
                expected_repo="neurodesk/openrecon",
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            url_file = Path(tmpdir) / "new-issue-url.txt"
            url_file.write_text(
                "warning: something benign\nhttps://github.com/neurodesk/openrecon/issues/726\n",
                encoding="utf-8",
            )
            self.assertEqual(
                autoclose.parse_issue_url_file(url_file, expected_repo="neurodesk/openrecon"),
                726,
            )

            empty_file = Path(tmpdir) / "empty.txt"
            empty_file.write_text("   \n\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                autoclose.parse_issue_url_file(empty_file, expected_repo="neurodesk/openrecon")

            with self.assertRaises(ValueError):
                autoclose.parse_issue_url_file(
                    Path(tmpdir) / "missing.txt", expected_repo="neurodesk/openrecon"
                )

    def test_checked_in_recipes_all_parse_to_unique_container_identities(self):
        catalog = cleanup.load_recipe_catalog(ROOT / "recipes")
        identities: dict[autoclose.ContainerIdentity, str] = {}
        for recipe_name, targets in sorted(catalog.by_recipe.items()):
            for target in targets:
                if target.identity.kind != "OpenRecon":
                    continue
                image_name = target.expected_key.removesuffix(".zip")
                parsed = autoclose.parse_openrecon_image_name(image_name)
                self.assertIsNotNone(parsed, f"Failed to parse {image_name} for {recipe_name}")
                self.assertNotIn(
                    parsed.identity,
                    identities,
                    f"Identity collision for {parsed.identity}: {identities.get(parsed.identity)} vs {recipe_name}",
                )
                identities[parsed.identity] = recipe_name
        self.assertGreater(len(identities), 0)

    def test_cli_dry_run_vs_apply_pagination_and_reverify_guard(self):
        page1 = [
            make_rest_issue(
                663,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261225 / FIRE_neurodesk_cartilaget1rho_V0.2.20261225",
            ),
            make_rest_issue(
                664,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261226 / FIRE_neurodesk_cartilaget1rho_V0.2.20261226",
                comments=1,
            ),
            make_rest_issue(
                665,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261227 / FIRE_neurodesk_cartilaget1rho_V0.2.20261227",
                assignees=[{"login": "reviewer"}],
            ),
            make_rest_issue(
                724,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261228 / FIRE_neurodesk_cartilaget1rho_V0.2.20261228",
                is_pull_request=True,
            ),
            make_rest_issue(
                725,
                "New container OpenRecon_neurodesk_cartilaget1rho_V0.2.20261230 / FIRE_neurodesk_cartilaget1rho_V0.2.20261230",
            ),
        ]

        def run_cli(extra_args: list[str], *, reverify_comment_added: bool = False):
            calls: list[list[str]] = []

            def fake_run(cmd, capture_output=True, text=True, check=False):
                calls.append(list(cmd))
                if cmd[:2] == ["gh", "api"]:
                    endpoint = cmd[2]
                    if endpoint == "repos/neurodesk/openrecon/issues/725":
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(page1[-1]), stderr="")
                    if endpoint == "repos/neurodesk/openrecon/issues/663":
                        refreshed = make_rest_issue(
                            663,
                            page1[0]["title"],
                            comments=1 if reverify_comment_added else 0,
                        )
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(refreshed), stderr="")
                    if endpoint.startswith("repos/neurodesk/openrecon/issues?state=open"):
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(page1), stderr="")
                    raise AssertionError(f"Unexpected gh api endpoint: {endpoint}")
                if cmd[:3] == ["gh", "issue", "close"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected command: {cmd}")

            with tempfile.TemporaryDirectory() as tmpdir:
                url_file = Path(tmpdir) / "new-issue-url.txt"
                url_file.write_text(
                    "https://github.com/neurodesk/openrecon/issues/725\n", encoding="utf-8"
                )
                with patch.object(autoclose.subprocess, "run", side_effect=fake_run):
                    rc = autoclose.main(
                        [
                            "--repo",
                            "neurodesk/openrecon",
                            "--image-name",
                            "OpenRecon_neurodesk_cartilaget1rho_V0.2.20261230",
                            "--new-issue-url-file",
                            str(url_file),
                            *extra_args,
                        ]
                    )
            return rc, calls

        # Default (dry-run) never closes anything.
        rc_default, calls_default = run_cli([])
        self.assertEqual(rc_default, 0)
        self.assertFalse(any(c[:3] == ["gh", "issue", "close"] for c in calls_default))

        # Explicit --dry-run never closes anything.
        rc_dry, calls_dry = run_cli(["--dry-run"])
        self.assertEqual(rc_dry, 0)
        self.assertFalse(any(c[:3] == ["gh", "issue", "close"] for c in calls_dry))

        # --apply re-verifies and closes only #663 with the exact comment.
        rc_apply, calls_apply = run_cli(["--apply"])
        self.assertEqual(rc_apply, 0)
        close_calls = [c for c in calls_apply if c[:3] == ["gh", "issue", "close"]]
        self.assertEqual(
            close_calls,
            [
                [
                    "gh",
                    "issue",
                    "close",
                    "663",
                    "--repo",
                    "neurodesk/openrecon",
                    "--reason",
                    "not planned",
                    "--comment",
                    "Superseded by #725",
                ]
            ],
        )

        # If a comment arrives between list and close, re-verification skips closing.
        rc_race, calls_race = run_cli(["--apply"], reverify_comment_added=True)
        self.assertEqual(rc_race, 0)
        self.assertFalse(any(c[:3] == ["gh", "issue", "close"] for c in calls_race))

    def test_list_open_issues_paginates_deduplicates_and_fails_on_truncation(self):
        pages = [
            [
                make_rest_issue(
                    10,
                    "New container OpenRecon_neurodesk_qsmxt_V1.0.0 / FIRE_neurodesk_qsmxt_V1.0.0",
                    comments=0,
                ),
                make_rest_issue(
                    20,
                    "New container OpenRecon_neurodesk_qsmxt_V2.0.0 / FIRE_neurodesk_qsmxt_V2.0.0",
                    comments=0,
                ),
            ],
            [
                # Overlap with page 1 where #20 now has a comment: must keep stricter count!
                make_rest_issue(
                    20,
                    "New container OpenRecon_neurodesk_qsmxt_V2.0.0 / FIRE_neurodesk_qsmxt_V2.0.0",
                    comments=1,
                ),
            ],
        ]

        def fake_run(cmd, capture_output=True, text=True, check=False):
            endpoint = cmd[2]
            if "page=1" in endpoint:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(pages[0]), stderr="")
            if "page=2" in endpoint:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(pages[1]), stderr="")
            raise AssertionError(f"Unexpected endpoint: {endpoint}")

        with patch.object(autoclose.subprocess, "run", side_effect=fake_run):
            issues = autoclose.list_open_issues("neurodesk/openrecon", per_page=2, max_pages=5)
        self.assertEqual([(i.number, i.comment_count) for i in issues], [(10, 0), (20, 1)])

        # Reaching max_pages while still receiving full pages fails closed.
        def fake_full_pages(cmd, capture_output=True, text=True, check=False):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(pages[0]), stderr="")

        with patch.object(autoclose.subprocess, "run", side_effect=fake_full_pages):
            with self.assertRaises(RuntimeError) as ctx:
                autoclose.list_open_issues("neurodesk/openrecon", per_page=2, max_pages=2)
        self.assertIn("max pagination limit", str(ctx.exception))

    def test_verify_replacement_issue_rejects_mismatch_closed_or_pr(self):
        target = autoclose.ContainerIdentity("neurodesk", "spinalcordtoolbox")

        bad_replacements = [
            make_rest_issue(
                725,
                "New container OpenRecon_neurodesk_spinalcordtoolboxlite_V7.4.0 / FIRE_neurodesk_spinalcordtoolboxlite_V7.4.0",
            ),
            make_rest_issue(
                725,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_V7.4.0 / FIRE_neurodesk_spinalcordtoolbox_V7.4.0",
                state="closed",
            ),
            make_rest_issue(
                725,
                "New container OpenRecon_neurodesk_spinalcordtoolbox_V7.4.0 / FIRE_neurodesk_spinalcordtoolbox_V7.4.0",
                is_pull_request=True,
            ),
        ]
        for payload in bad_replacements:
            with self.subTest(payload=payload):
                with patch.object(
                    autoclose.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(payload), stderr=""),
                ):
                    with self.assertRaises(RuntimeError):
                        autoclose.verify_replacement_issue("neurodesk/openrecon", 725, target)

    def test_cli_error_handling_never_closes_on_invalid_input_or_api_error(self):
        calls = []

        def fake_fail(cmd, capture_output=True, text=True, check=False):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 403: forbidden")

        # Malformed image name fails before calling gh at all.
        stderr_buf = io.StringIO()
        with patch.object(autoclose.subprocess, "run", side_effect=fake_fail), patch.object(
            sys, "stderr", stderr_buf
        ):
            rc = autoclose.main(
                [
                    "--repo",
                    "neurodesk/openrecon",
                    "--image-name",
                    "not-a-valid-image",
                    "--new-issue-number",
                    "725",
                    "--apply",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertIn("Invalid OpenRecon image name", stderr_buf.getvalue())

        # API error returns non-zero without calling gh issue close.
        stderr_buf = io.StringIO()
        with patch.object(autoclose.subprocess, "run", side_effect=fake_fail), patch.object(
            sys, "stderr", stderr_buf
        ):
            rc = autoclose.main(
                [
                    "--repo",
                    "neurodesk/openrecon",
                    "--image-name",
                    "OpenRecon_neurodesk_qsmxt_V14.0.0",
                    "--new-issue-number",
                    "725",
                    "--apply",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertFalse(any(c[:3] == ["gh", "issue", "close"] for c in calls))
        self.assertIn("HTTP 403", stderr_buf.getvalue())

    def test_build_workflow_wires_autoclose_after_upload_and_issue_creation(self):
        workflow = (ROOT / ".github" / "workflows" / "build-apps.yml").read_text(encoding="utf-8")
        upload_idx = workflow.index("Upload zip files")
        create_idx = workflow.index("Generate issue for new container to test and release")
        close_idx = workflow.index("Close superseded container issues")
        cleanup_idx = workflow.index("Remove build outputs from the shared runner disk")

        self.assertLess(upload_idx, create_idx)
        self.assertLess(create_idx, close_idx)
        self.assertLess(close_idx, cleanup_idx)

        close_step = workflow[close_idx:cleanup_idx]
        self.assertIn("python3 .github/scripts/close_superseded_issues.py", close_step)
        self.assertIn("--new-issue-url-file new-issue-url.txt", close_step)
        self.assertIn("--image-name \"$IMAGENAME\"", close_step)
        self.assertIn("--apply", close_step)
        self.assertNotIn("if: always()", close_step)


if __name__ == "__main__":
    unittest.main()
