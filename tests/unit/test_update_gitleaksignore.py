"""Unit tests for scripts/update_gitleaksignore.py and its manual workflow."""

import json
import sys
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from scripts.update_gitleaksignore import (
    ALLOWED_FILE,
    apply_findings_bytes,
    load_and_validate_findings,
    main,
)

REPO_ROOT = Path(__file__).parent.parent.parent
NBSP = "\u00a0"


def _sample_ignore_bytes() -> bytes:
    text = (
        "# Acknowledged historical Gitleaks findings from pre-sanitization raw-upload commits\n"
        "# (2026-07-14 through 2027-01-01). All 3 unique fingerprints (4 raw log entries)\n"
        "# are already removed/sanitized from main.\n"
        "\n"
        "# azure-storage-account-key: Historical MS Learn lab transcript AccountKey (already pruned from main; 2026-07-14..2027-01-01) (1 unique)\n"
        "1111111111111111111111111111111111111111:data/microsoft-learn.json:azure-storage-account-key:100\n"
        "\n"
        "# azure-sas-signature: Historical MS Learn lab transcript SAS signature (already pruned from main; 2026-07-14..2027-01-01) (1 unique)\n"
        "1111111111111111111111111111111111111111:data/microsoft-learn.json:azure-sas-signature:90\n"
        "\n"
        "# google-xsrf-token: Historical raw Google Developer MHTML XSRF meta tags (already sanitized on main; 2026-08-23..2026-10-13) (1 unique)\n"
        f"2222222222222222222222222222222222222222:data/Learning {NBSP}_{NBSP} Google.mhtml:google-xsrf-token:116\n"
    )
    return text.encode("utf-8")


def _ms_finding(
    sha: str,
    rule: str,
    line: int,
    date: str = "2027-01-05T12:00:00Z",
    file_path: str = ALLOWED_FILE,
) -> dict:
    return {
        "RuleID": rule,
        "File": file_path,
        "Commit": sha,
        "StartLine": line,
        "Date": date,
        "Fingerprint": f"{sha}:{file_path}:{rule}:{line}",
    }


class TestUpdateGitleaksIgnore:
    """Tests for allowlist validation, deduplication, and byte preservation."""

    def test_adds_unique_ms_learn_findings_and_preserves_nbsp_bytes(self):
        original = _sample_ignore_bytes()
        sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        findings = [
            _ms_finding(sha, "azure-storage-account-key", 85999),
            _ms_finding(sha, "azure-storage-account-key", 85999),  # duplicate raw hit
            _ms_finding(sha, "azure-sas-signature", 85970),
        ]

        updated, added, new_raw = apply_findings_bytes(original, findings)

        assert len(added) == 2
        assert new_raw == 3
        assert updated.count(b"\xc2\xa0") == original.count(b"\xc2\xa0") == 2
        assert b"\r\n" not in updated

        text = updated.decode("utf-8")
        assert (
            "(2026-07-14 through 2027-01-05). All 5 unique fingerprints (7 raw log entries)"
            in text
        )
        assert "2026-07-14..2027-01-05) (2 unique)" in text
        assert (
            f"{sha}:data/microsoft-learn.json:azure-storage-account-key:85999" in text
        )
        assert f"{sha}:data/microsoft-learn.json:azure-sas-signature:85970" in text

    def test_is_idempotent_when_findings_already_present(self):
        original = _sample_ignore_bytes()
        findings = [
            _ms_finding(
                "1111111111111111111111111111111111111111",
                "azure-storage-account-key",
                100,
            )
        ]

        updated, added, new_raw = apply_findings_bytes(original, findings)

        assert updated == original
        assert added == []
        assert new_raw == 0

    @pytest.mark.parametrize(
        "rule,file_path",
        [
            ("google-xsrf-token", "data/Developer.mhtml"),
            ("google-xsrf-token", ALLOWED_FILE),
            ("github-pat", ALLOWED_FILE),
            ("azure-storage-account-key", "other/file.json"),
        ],
    )
    def test_rejects_non_allowlisted_rule_or_path(self, tmp_path, rule, file_path):
        report = tmp_path / "report.json"
        sha = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        report.write_text(
            json.dumps([_ms_finding(sha, rule, 12, file_path=file_path)]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="non-allowlisted"):
            load_and_validate_findings(report)

    def test_rejects_malformed_fingerprint(self, tmp_path):
        report = tmp_path / "report.json"
        bad = _ms_finding(
            "cccccccccccccccccccccccccccccccccccccccc",
            "azure-sas-signature",
            10,
        )
        bad["Fingerprint"] = "not-a-valid-fingerprint"
        report.write_text(json.dumps([bad]), encoding="utf-8")

        with pytest.raises(ValueError, match="non-allowlisted"):
            load_and_validate_findings(report)

    def test_cli_dry_run_does_not_modify_file(self, tmp_path):
        ignore_file = tmp_path / ".gitleaksignore"
        original = _sample_ignore_bytes()
        ignore_file.write_bytes(original)

        report = tmp_path / "report.json"
        sha = "dddddddddddddddddddddddddddddddddddddddd"
        report.write_text(
            json.dumps([_ms_finding(sha, "azure-sas-signature", 55)]),
            encoding="utf-8",
        )
        summary = tmp_path / "summary.md"

        rc = main(
            [
                "--report",
                str(report),
                "--ignore-file",
                str(ignore_file),
                "--dry-run",
                "--summary-file",
                str(summary),
            ]
        )

        assert rc == 0
        assert ignore_file.read_bytes() == original
        assert "Dry run" in summary.read_text(encoding="utf-8")

    def test_cli_handles_empty_or_null_report(self, tmp_path):
        ignore_file = tmp_path / ".gitleaksignore"
        original = _sample_ignore_bytes()
        ignore_file.write_bytes(original)

        report = tmp_path / "report.json"
        report.write_text("null", encoding="utf-8")

        assert main(["--report", str(report), "--ignore-file", str(ignore_file)]) == 0
        assert ignore_file.read_bytes() == original


class TestUpdateGitleaksIgnoreWorkflow:
    """Verify workflow triggers, gating order, and env-based input handling."""

    def test_workflow_is_manual_only_and_gated_on_clean_head(self):
        wf_path = REPO_ROOT / ".github" / "workflows" / "update_gitleaksignore.yml"
        data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        on_section = data.get("on") or data.get(True)

        assert list(on_section.keys()) == ["workflow_dispatch"]
        inputs = on_section["workflow_dispatch"]["inputs"]
        assert "confirm_sanitized" in inputs
        assert inputs["confirm_sanitized"]["default"] is False
        assert data["concurrency"]["group"] == "git-push-main"

        steps = data["jobs"]["update-gitleaksignore"]["steps"]
        names = [s.get("name", "") for s in steps]
        confirm_idx = names.index("Verify Explicit Confirmation")
        head_idx = names.index("Gate 1 - Verify Working Tree (HEAD) Is Clean")
        scan_idx = names.index("Scan Historical Findings and Update .gitleaksignore")
        push_idx = names.index("Commit and Push .gitleaksignore")
        assert confirm_idx < head_idx < scan_idx < push_idx
        assert "gitleaks" in steps[head_idx]["run"]
        assert "dir ." in steps[head_idx]["run"]
        scan_script = steps[scan_idx]["run"]
        assert "LAST_IGNORE_SHA" in scan_script
        assert "-- data/microsoft-learn.json" in scan_script
        assert "Scanning full git history" not in scan_script
        for step in steps:
            run_script = step.get("run", "")
            assert "inputs." not in run_script
