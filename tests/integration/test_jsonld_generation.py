"""
Integration tests for JSON-LD generation (generate_jsonld.py).
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from generate_jsonld import (
    MARKER_END,
    MARKER_START,
    _infer_date_precision,
    build_compact_feed_payload,
    build_delta_schema_document,
    build_feed_delta_payload,
    build_feed_schema_document,
    clean_str,
    cleanup_readme,
    compute_feed_content_hash,
    extract_table_data_rows,
    main,
    parse_archive_monoliths,
    to_compact_record,
    validate_delta_payload,
    validate_feed_payload,
    validate_jsonld,
)


class TestJsonLdHelpers:
    """Tests for JSON-LD helper functions."""

    def test_clean_str(self):
        assert clean_str("**Bold**") == "Bold"
        assert clean_str("_Italic_") == "Italic"
        assert clean_str("`Code`") == "Code"
        assert clean_str("Normal") == "Normal"
        assert clean_str("") == ""
        assert clean_str(None) == ""

    def test_extract_table_data_rows(self):
        lines = [
            "| Header 1 | Header 2 |",
            "| :--- | :--- |",
            "| Cell 1 | Cell 2 |",
            "| Cell 3 | Cell 4 |",
            "Not a table",
        ]
        rows = extract_table_data_rows(lines)
        assert len(rows) == 2
        assert rows[0][0] == ["header 1", "header 2"]
        assert rows[0][1] == ["Cell 1", "Cell 2"]
        assert rows[1][1] == ["Cell 3", "Cell 4"]

    def test_extract_table_data_rows_empty(self):
        rows = extract_table_data_rows([])
        assert rows == []

    def test_extract_table_data_rows_no_separator(self):
        lines = [
            "| Header 1 | Header 2 |",
            "| Cell 1 | Cell 2 |",
        ]
        rows = extract_table_data_rows(lines)
        assert rows == []


class TestJsonLdParsing:
    """Tests for archive monolith parsing."""

    def test_parse_archive_monoliths_basic(self, temp_dir):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        monolith = archives_dir / "test-platform-complete.md"
        monolith.write_text("""# Complete Test Platform Archive

This document represents a unified list of 2 records.

## Verified Records Archive

| Date Earned | Credential Name | Issuer | Verification Type |
| :---: | :--- | :--- | :---: |
| 2024-01-15 | [Badge 1](https://example.com/1) | Test Issuer | Badge |
| 2024-01-10 | Badge 2 | Test Issuer | Badge |
""")

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["test-platform"],
            ),
        ):
            credentials = parse_archive_monoliths()
            assert len(credentials) == 2
            assert credentials[0]["name"] == "Badge 1"
            assert credentials[0]["url"] == "https://example.com/1"
            assert credentials[1]["name"] == "Badge 2"
            assert "url" not in credentials[1] or credentials[1].get("url") is None

    def test_parse_archive_monoliths_ignores_undeclared_files(self, temp_dir):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        (archives_dir / "rogue-complete.md").write_text(
            "# Rogue Archive\n\n"
            "| Date Earned | Credential Name | Issuer | Verification Type |\n"
            "| :---: | :--- | :--- | :---: |\n"
            "| 2024-01-15 | [Rogue Badge](https://example.com/rogue) | Rogue | Badge |\n",
            encoding="utf-8",
        )

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["microsoft-learn"],
            ),
        ):
            credentials = parse_archive_monoliths()
            assert credentials == []

    def test_parse_archive_monoliths_with_images(self, temp_dir):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        monolith = archives_dir / "test-platform-complete.md"
        monolith.write_text("""# Complete Test Platform Archive

## Verified Records Archive

| Date Earned | Credential Name | Issuer | Verification Type |
| :---: | :--- | :--- | :---: |
| 2024-01-15 | ![Image](https://img.com/1) [Badge 1](https://example.com/1) | Test Issuer | Badge |
""")

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["test-platform"],
            ),
        ):
            credentials = parse_archive_monoliths()
            assert len(credentials) == 1
            assert credentials[0]["image"] == "https://img.com/1"

    def test_parse_archive_monoliths_with_credential_id(self, temp_dir):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        monolith = archives_dir / "test-platform-complete.md"
        monolith.write_text("""# Complete Test Platform Archive

## Verified Records Archive

| Date Earned | Credential Name | Issuer | Verification Type |
| :---: | :--- | :--- | :---: |
| 2024-01-15 | **Badge 1** Credential ID: `ABC123` | Test Issuer | Badge |
""")

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["test-platform"],
            ),
        ):
            credentials = parse_archive_monoliths()
            assert len(credentials) == 1
            assert credentials[0]["identifier"] == "ABC123"

    def test_parse_archive_monoliths_retired(self, temp_dir):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        monolith = archives_dir / "test-platform-complete.md"
        monolith.write_text(
            """# Complete Test Platform Archive

## Verified Records Archive

| Date Earned | Credential Name | Issuer | Verification Type |
| :---: | :--- | :--- | :---: |
| 2024-01-15 | Badge 1 [WARN] *Content retired* | Test Issuer | Badge |
""",
            encoding="utf-8",
        )

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["test-platform"],
            ),
        ):
            credentials = parse_archive_monoliths()
            assert len(credentials) == 1
            assert credentials[0]["credentialStatus"] == "Retired"

    def test_parse_archive_monoliths_no_archive_dir(self, temp_dir):
        with patch("generate_jsonld.ARCHIVE_DIR", str(temp_dir / "nonexistent")):
            credentials = parse_archive_monoliths()
            assert credentials == []


class TestJsonLdValidation:
    """Tests for JSON-LD schema validation."""

    def test_validate_jsonld_valid(self):
        payload = {
            "@context": "https://schema.org",
            "@type": "ProfilePage",
            "mainEntity": {
                "@context": "https://schema.org",
                "@type": "Person",
                "name": "Test",
                "url": "https://example.com",
                "hasCredential": [
                    {
                        "@type": "EducationalOccupationalCredential",
                        "credentialCategory": "Badge",
                        "name": "Test Badge",
                        "recognizedBy": {
                            "@type": "Organization",
                            "name": "Test Issuer",
                        },
                    }
                ],
            },
        }
        # Should not raise
        validate_jsonld(payload)

    def test_validate_jsonld_invalid_missing_context(self):
        payload = {
            "@type": "ProfilePage",
            "mainEntity": {"@type": "Person", "name": "Test", "hasCredential": []},
        }
        with pytest.raises(SystemExit) as exc_info:
            validate_jsonld(payload)
        assert exc_info.value.code == 1


class TestJsonLdCleanup:
    """Tests for README cleanup."""

    def test_cleanup_readme_removes_markers(self, temp_dir):
        readme = temp_dir / "README.md"
        readme.write_text(
            f"Before\n{MARKER_START}\nScript content\n{MARKER_END}\nAfter"
        )

        with patch("generate_jsonld.README_PATH", str(readme)):
            cleanup_readme()

        content = readme.read_text()
        assert "Script content" not in content
        assert "Before" in content
        assert "After" in content

    def test_cleanup_readme_fixes_encoding(self, temp_dir):
        readme = temp_dir / "README.md"
        readme.write_text("Vojislav Miloradović", encoding="utf-8")  # Fixed encoding

        with patch("generate_jsonld.README_PATH", str(readme)):
            cleanup_readme()

        content = readme.read_text(encoding="utf-8")
        assert "Vojislav Miloradović" in content


class TestJsonLdMain:
    """Tests for main JSON-LD and compact feed generation."""

    def test_main_generates_jsonld(self, temp_dir, mock_loss_guard):
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        monolith = archives_dir / "test-platform-complete.md"
        monolith.write_text("""# Complete Test Platform Archive

## Verified Records Archive

| Date Earned | Credential Name | Issuer | Verification Type |
| :---: | :--- | :--- | :---: |
| 2024-01-15 | Badge 1 | Test Issuer | Badge |
""")

        readme = temp_dir / "README.md"
        readme.write_text("Test README")

        with (
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch("generate_jsonld.VALIDATION_DIR", str(temp_dir / "missing_l1")),
            patch(
                "generate_jsonld.get_platforms_with_l2_artifact",
                return_value=["test-platform"],
            ),
            patch("generate_jsonld.README_PATH", str(readme)),
            patch("generate_jsonld.JSONLD_PATH", str(temp_dir / "credentials.jsonld")),
            patch(
                "generate_jsonld.FEED_JSON_PATH",
                str(temp_dir / "credentials.feed.json"),
            ),
            patch(
                "generate_jsonld.FEED_NDJSON_PATH", str(temp_dir / "credentials.ndjson")
            ),
        ):
            main()

            output = temp_dir / "credentials.jsonld"
            assert output.exists()
            data = json.loads(output.read_text(encoding="utf-8"))
            assert data["@context"] == "https://schema.org"
            assert data["@type"] == "ProfilePage"
            assert len(data["mainEntity"]["hasCredential"]) == 1
            assert (temp_dir / "credentials.feed.json").exists()
            assert (temp_dir / "credentials.ndjson").exists()

    def test_main_prefers_l1_normalized_and_emits_compact_feeds(
        self, temp_dir, mock_loss_guard
    ):
        val_dir = temp_dir / "for_validation"
        val_dir.mkdir()
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir()

        # Put sentinel archive that should NOT be used when L1 exists
        (archives_dir / "sentinel-complete.md").write_text(
            "| Date Earned | Credential Name | Issuer | Verification Type |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| 2020-01-01 | Sentinel From Markdown | Markdown | Badge |\n",
            encoding="utf-8",
        )

        # Populate L1 records for credly & aws-skills & microsoft-learn
        (val_dir / "credly_badges.json").write_text(
            json.dumps(
                {
                    "platform": "credly",
                    "retrieved_at": "2026-11-01T10:00:00+00:00",
                    "credentials": [
                        {
                            "id": "credly-abc-123",
                            "title": "AWS Certified DevOps Engineer",
                            "issuer_name": "Amazon Web Services",
                            "type": "Certification",
                            "date": "2026-10-31T02:40:58+00:00",
                            "verify_url": "https://www.credly.com/badges/credly-abc-123/public_url",
                            "image_url": "https://images.credly.com/badge.png",
                            "skills": ["AWS", "DevOps"],
                            "retrieval_method": "api",
                            "retrieved_at": "2026-11-01T09:59:00+00:00",
                            "retired": False,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (val_dir / "aws_skill_badges.json").write_text(
            json.dumps(
                {
                    "platform": "aws-skills",
                    "retrieved_at": "2026-11-01T10:05:00+00:00",
                    "badges": [
                        {
                            "id": "aws-ret-1",
                            "title": "Legacy AWS Course",
                            "issuer_name": "Amazon Web Services",
                            "type": "Course",
                            "date": "2024-05-01",
                            "verify_url": "https://skillbuilder.aws/learn/course/1",
                            "retired": True,
                            "retirement_source": "source_csv",
                            "retirement_reason": "Status=Retired",
                            "retired_at": "2026-09-06",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (val_dir / "microsoft-learn.json").write_text(
            json.dumps(
                {
                    "platform": "microsoft-learn",
                    "achievements": [
                        {
                            "uid": "ms-mod-1",
                            "id": "ms-mod-1",
                            "title": "Implement Azure Storage",
                            "category": "module",
                            "grantedOn": "2026-10-15T12:00:00+00:00",
                            "url": "/training/modules/implement-azure-storage/",
                            "retired": False,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        active_verifications = temp_dir / "active_verifications.json"
        active_verifications.write_text(
            json.dumps(
                {
                    "https://www.credly.com/badges/credly-abc-123/public_url": {
                        "alive": True,
                        "last_verified_at": "2024-06-14T12:00:00+00:00",
                        "http_status": 200,
                        "method": "HEAD",
                    }
                }
            ),
            encoding="utf-8",
        )

        readme = temp_dir / "README.md"
        readme.write_text("Test README", encoding="utf-8")

        jsonld_path = temp_dir / "credentials.jsonld"
        feed_json_path = temp_dir / "credentials.feed.json"
        feed_ndjson_path = temp_dir / "credentials.ndjson"

        with (
            patch("generate_jsonld.VALIDATION_DIR", str(val_dir)),
            patch("generate_jsonld.ARCHIVE_DIR", str(archives_dir)),
            patch("generate_jsonld.README_PATH", str(readme)),
            patch("generate_jsonld.JSONLD_PATH", str(jsonld_path)),
            patch("generate_jsonld.FEED_JSON_PATH", str(feed_json_path)),
            patch("generate_jsonld.FEED_NDJSON_PATH", str(feed_ndjson_path)),
            patch(
                "generate_jsonld.ACTIVE_VERIFICATIONS_PATH",
                str(active_verifications),
            ),
        ):
            main()

        payload = json.loads(jsonld_path.read_text(encoding="utf-8"))
        creds = payload["mainEntity"]["hasCredential"]
        assert len(creds) == 3
        names = {c["name"] for c in creds}
        assert "Sentinel From Markdown" not in names

        by_plat = {c["platform"]: c for c in creds}
        credly_item = by_plat["credly"]
        assert credly_item["sourceRecordId"] == "credly-abc-123"
        assert credly_item["sourceHash"]
        assert credly_item["dateCreated"] == "2026-10-31T02:40:58+00:00"
        assert credly_item["retrievedAt"] == "2026-11-01T09:59:00+00:00"
        assert credly_item["lastVerifiedAt"] == "2024-06-14T12:00:00+00:00"
        assert credly_item["verificationStatus"] == "assertion_verified"
        assert credly_item["assertionCheckStatus"] == "alive"
        assert credly_item["assertionCheckedAt"] == "2024-06-14T12:00:00+00:00"
        assert credly_item["assertionHttpStatus"] == 200
        assert credly_item["skills"] == ["AWS", "DevOps"]
        assert credly_item["issuer"] == "Amazon Web Services"

        aws_item = by_plat["aws-skills"]
        assert aws_item["credentialStatus"] == "Retired"
        assert aws_item["retirement_source"] == "source_csv"
        assert aws_item["retirement_reason"] == "Status=Retired"
        assert aws_item["retired_at"] == "2026-09-06"
        assert aws_item["sourceHash"]

        ms_item = by_plat["microsoft-learn"]
        assert ms_item["url"].startswith(
            "https://learn.microsoft.com/en-us/training/modules/"
        )

        feed_data = json.loads(feed_json_path.read_text(encoding="utf-8"))
        assert feed_data["totalCount"] == 3
        assert feed_data["countsByPlatform"] == {
            "aws-skills": 1,
            "credly": 1,
            "microsoft-learn": 1,
        }
        assert len(feed_data["credentials"]) == 3
        assert all(
            c.get("sourceRecordId") and c.get("sourceHash")
            for c in feed_data["credentials"]
        )

        ndjson_lines = [
            json.loads(line)
            for line in feed_ndjson_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(ndjson_lines) == 3
        assert {item["sourceHash"] for item in ndjson_lines} == {
            c["sourceHash"] for c in creds
        }
        assert [item["id"] for item in feed_data["credentials"]] == [
            item["id"] for item in ndjson_lines
        ]
        assert len({item["id"] for item in feed_data["credentials"]}) == 3
        credly_compact = next(
            i for i in feed_data["credentials"] if i["platform"] == "credly"
        )
        assert credly_compact["id"] == "credly:credly-abc-123"
        assert credly_compact["sourceRecordId"] == "credly-abc-123"
        assert credly_compact["datePrecision"] == "day"

        # Published schema and delta feed exist alongside credentials.feed.json
        schema_path = temp_dir / "credentials.feed.schema.json"
        delta_path = temp_dir / "credentials.delta.json"
        changelog_path = temp_dir / "credentials.changelog.ndjson"
        assert schema_path.exists()
        assert delta_path.exists()
        assert changelog_path.exists()

        import jsonschema

        schema_doc = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.validate(instance=feed_data, schema=schema_doc)
        assert feed_data["snapshotId"].startswith("2.0:")
        assert len(feed_data["contentHash"]) == 64
        assert "compatibilityPolicy" in feed_data

        delta_data = json.loads(delta_path.read_text(encoding="utf-8"))
        assert delta_data["snapshotId"] == feed_data["snapshotId"]
        assert delta_data["contentHash"] == feed_data["contentHash"]
        assert delta_data["hasPreviousSnapshot"] is False
        assert delta_data["counts"] == {"added": 3, "updated": 0, "removed": 0}

    def test_compact_feed_global_id_uniqueness_and_date_precision(self):
        """Compact feed IDs must be globally unique across cross-platform & same-platform duplicates."""
        creds = [
            {
                "platform": "credly",
                "name": "Shared Badge",
                "sourceRecordId": "6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54",
                "sourceHash": "aaaa1111bbbb2222cccc3333dddd4444",
                "dateCreated": "2026-07-15T10:00:00+00:00",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "linkedin-certifications",
                "name": "Shared Badge",
                "sourceRecordId": "6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54",
                "sourceHash": "eeee5555ffff66667777888899990000",
                "dateCreated": "Jul 2026",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "linkedin-certifications",
                "name": "Duplicate CSV Row",
                "sourceRecordId": "stgugigxajbf",
                "sourceHash": "bf61beabebd7f062b609e3df2f36a0d8",
                "dateCreated": "Jul 2026",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "linkedin-certifications",
                "name": "Duplicate CSV Row",
                "sourceRecordId": "stgugigxajbf",
                "sourceHash": "bf61beabebd7f062b609e3df2f36a0d8",
                "dateCreated": "Jul 2026",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "linkedin-certifications",
                "name": "Duplicate CSV Row",
                "sourceRecordId": "stgugigxajbf",
                "sourceHash": "bf61beabebd7f062b609e3df2f36a0d8",
                "dateCreated": "Jul 2026",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "aws-skills",
                "name": "Unknown Date AWS Badge",
                "sourceRecordId": "aws-unknown-1",
                "sourceHash": "1234567890abcdef1234567890abcdef",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
        ]

        feed_payload = build_compact_feed_payload(creds)
        validate_feed_payload(feed_payload)

        items = feed_payload["credentials"]
        ids = [item["id"] for item in items]
        assert len(ids) == len(set(ids)) == 6
        assert ids[0] == "credly:6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54"
        assert ids[1] == "linkedin-certifications:6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54"
        assert ids[2] == "linkedin-certifications:stgugigxajbf"
        assert ids[3] == "linkedin-certifications:stgugigxajbf:bf61beab"
        assert ids[4] == "linkedin-certifications:stgugigxajbf#2"
        assert ids[5] == "aws-skills:aws-unknown-1"

        # sourceRecordId preserved untouched as provider-native identifier
        assert items[0]["sourceRecordId"] == "6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54"
        assert items[1]["sourceRecordId"] == "6629cd5b-ff2d-4fda-bea0-55ca9a4f0b54"
        assert items[3]["sourceRecordId"] == "stgugigxajbf"
        assert items[4]["sourceRecordId"] == "stgugigxajbf"

        # Explicit datePrecision classification
        assert items[0]["datePrecision"] == "day"
        assert items[1]["datePrecision"] == "month"
        assert items[5]["datePrecision"] == "unknown"
        assert "dateCreated" not in items[5]
        assert _infer_date_precision("2026") == "year"

        # validate_feed_payload rejects duplicate IDs
        bad_record = to_compact_record(creds[0])
        bad_payload = {
            "schemaVersion": "1.0",
            "generatedAt": "2026-11-01T00:00:00+00:00",
            "owner": {"name": "Test", "url": "https://example.com"},
            "totalCount": 2,
            "countsByPlatform": {"credly": 2},
            "credentials": [bad_record, dict(bad_record)],
        }
        with pytest.raises(SystemExit):
            validate_feed_payload(bad_payload)

    def test_feed_schema_snapshot_and_incremental_delta(self):
        """Snapshot hashes stay deterministic and delta feed tracks added/updated/removed."""
        import jsonschema

        prev_creds = [
            {
                "platform": "credly",
                "name": "Badge Keep",
                "sourceRecordId": "keep-1",
                "sourceHash": "h-keep",
                "dateCreated": "2026-01-01",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "credly",
                "name": "Badge Update",
                "sourceRecordId": "upd-1",
                "sourceHash": "h-upd-v1",
                "dateCreated": "2026-02-01",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
            {
                "platform": "credly",
                "name": "Badge Remove",
                "sourceRecordId": "rem-1",
                "sourceHash": "h-rem",
                "dateCreated": "2026-03-01",
                "retrievedAt": "2026-11-01T00:00:00+00:00",
            },
        ]
        prev_feed = build_compact_feed_payload(prev_creds)
        schema_doc = build_feed_schema_document()
        delta_schema = build_delta_schema_document(schema_doc)
        jsonschema.validate(instance=prev_feed, schema=schema_doc)

        # Identical items produce identical contentHash even across calls
        prev_feed_2 = build_compact_feed_payload(prev_creds)
        assert prev_feed_2["contentHash"] == prev_feed["contentHash"]
        assert prev_feed_2["snapshotId"] == prev_feed["snapshotId"]

        no_change_delta = build_feed_delta_payload(prev_feed_2, prev_feed)
        assert no_change_delta["changed"] is False
        assert no_change_delta["unchangedCount"] == 3
        assert no_change_delta["metadataRefreshedCount"] == 0
        assert no_change_delta["counts"] == {"added": 0, "updated": 0, "removed": 0}
        assert no_change_delta["summaryByPlatform"] == {}
        jsonschema.validate(instance=no_change_delta, schema=delta_schema)

        # Volatile retrievedAt-only refreshes do not inflate updated[]
        refreshed_creds = [
            {**c, "retrievedAt": "2026-11-05T00:00:00+00:00"} for c in prev_creds
        ]
        refreshed_feed = build_compact_feed_payload(
            refreshed_creds, previous_content_hash=prev_feed["contentHash"]
        )
        refreshed_delta = build_feed_delta_payload(refreshed_feed, prev_feed)
        assert refreshed_delta["changed"] is False
        assert refreshed_delta["unchangedCount"] == 3
        assert refreshed_delta["metadataRefreshedCount"] == 3
        assert refreshed_delta["counts"] == {"added": 0, "updated": 0, "removed": 0}
        assert refreshed_delta["summaryByPlatform"] == {}
        jsonschema.validate(instance=refreshed_delta, schema=delta_schema)

        curr_creds = [
            prev_creds[0],
            {
                "platform": "credly",
                "name": "Badge Update v2",
                "sourceRecordId": "upd-1",
                "sourceHash": "h-upd-v2",
                "dateCreated": "2026-02-01",
                "retrievedAt": "2026-11-02T00:00:00+00:00",
            },
            {
                "platform": "aws-skills",
                "name": "Badge Add",
                "sourceRecordId": "add-1",
                "sourceHash": "h-add",
                "retrievedAt": "2026-11-02T00:00:00+00:00",
            },
        ]
        curr_feed = build_compact_feed_payload(
            curr_creds,
            previous_content_hash=prev_feed["contentHash"],
            previous_snapshot_id=prev_feed["snapshotId"],
        )
        assert curr_feed["schemaVersion"] == "2.0"
        assert curr_feed["previousSnapshotId"] == prev_feed["snapshotId"]
        assert curr_feed["previousContentHash"] == prev_feed["contentHash"]
        assert curr_feed["contentHash"] == compute_feed_content_hash(
            curr_feed["credentials"]
        )
        jsonschema.validate(instance=curr_feed, schema=schema_doc)

        delta = build_feed_delta_payload(curr_feed, prev_feed)
        assert delta["hasPreviousSnapshot"] is True
        assert delta["changed"] is True
        assert delta["previousSnapshotId"] == prev_feed["snapshotId"]
        assert delta["snapshotId"] == curr_feed["snapshotId"]
        assert delta["unchangedCount"] == 1
        assert delta["metadataRefreshedCount"] == 0
        assert delta["counts"] == {"added": 1, "updated": 1, "removed": 1}
        assert delta["summaryByPlatform"] == {
            "aws-skills": {"added": 1, "updated": 0, "removed": 0},
            "credly": {"added": 0, "updated": 1, "removed": 1},
        }
        assert [x["id"] for x in delta["added"]] == ["aws-skills:add-1"]
        assert [x["id"] for x in delta["updated"]] == ["credly:upd-1"]
        assert delta["updated"][0]["changedFields"] == ["name", "sourceHash"]
        assert [x["id"] for x in delta["removed"]] == ["credly:rem-1"]
        assert delta["retiredIds"] == []
        assert delta["reinstatedIds"] == []
        jsonschema.validate(instance=delta, schema=delta_schema)
        validate_delta_payload(delta)

    def test_claim_id_retired_ids_and_bounded_changelog(self, temp_dir):
        """Verify cross-provider claimId linking, retiredIds/reinstatedIds, and bounded changelog."""
        import jsonschema

        from generate_jsonld import (
            build_changelog_entries,
            build_compact_feed_payload,
            build_delta_schema_document,
            build_feed_delta_payload,
            build_feed_schema_document,
            to_compact_record,
        )

        credly_item = to_compact_record(
            {
                "platform": "credly",
                "name": "Data Science with Scala",
                "issuer": "IBM",
                "sourceRecordId": "4525ed58-8c2d-4339-ba5f-a4423dc10878",
                "verifyUrl": "https://www.credly.com/badges/4525ed58-8c2d-4339-ba5f-a4423dc10878/public_url",
            }
        )
        linkedin_item = to_compact_record(
            {
                "platform": "linkedin-certifications",
                "name": "Data Science with Scala",
                "issuer": "IBM",
                "sourceRecordId": "li-1",
                "url": "https://www.credly.com/badges/4525ed58-8c2d-4339-ba5f-a4423dc10878/linked_in_profile",
            }
        )
        assert (
            credly_item["claimId"]
            == "credly-badge:4525ed58-8c2d-4339-ba5f-a4423dc10878"
        )
        assert credly_item["claimId"] == linkedin_item["claimId"]
        assert credly_item["id"] != linkedin_item["id"]

        # Retired / reinstated lifecycle tracking
        f1 = build_compact_feed_payload(
            [
                {"platform": "credly", "name": "A", "sourceRecordId": "1"},
                {
                    "platform": "credly",
                    "name": "B",
                    "sourceRecordId": "2",
                    "credentialStatus": "Retired",
                },
            ]
        )
        f2 = build_compact_feed_payload(
            [
                {
                    "platform": "credly",
                    "name": "A",
                    "sourceRecordId": "1",
                    "credentialStatus": "Retired",
                },
                {"platform": "credly", "name": "B", "sourceRecordId": "2"},
            ],
            previous_content_hash=f1["contentHash"],
            previous_snapshot_id=f1["snapshotId"],
        )
        d = build_feed_delta_payload(f2, f1)
        assert d["retiredIds"] == ["credly:1"]
        assert d["reinstatedIds"] == ["credly:2"]
        delta_schema = build_delta_schema_document(build_feed_schema_document())
        jsonschema.validate(instance=d, schema=delta_schema)

        # Rolling changelog respects max_entries and deduplicates identical consecutive snapshots
        changelog_path = temp_dir / "credentials.changelog.ndjson"
        entries = build_changelog_entries(str(changelog_path), d, max_entries=2)
        assert len(entries) == 1
        changelog_path.write_text(
            "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
        )
        entries_dup = build_changelog_entries(str(changelog_path), d, max_entries=2)
        assert len(entries_dup) == 1

        d2 = dict(
            d, snapshotId="2.0:2222222222222222", previousSnapshotId=d["snapshotId"]
        )
        entries_2 = build_changelog_entries(str(changelog_path), d2, max_entries=2)
        assert len(entries_2) == 2
        changelog_path.write_text(
            "\n".join(json.dumps(e) for e in entries_2) + "\n", encoding="utf-8"
        )
        d3 = dict(
            d, snapshotId="2.0:3333333333333333", previousSnapshotId=d2["snapshotId"]
        )
        entries_3 = build_changelog_entries(str(changelog_path), d3, max_entries=2)
        assert [e["snapshotId"] for e in entries_3] == [
            "2.0:2222222222222222",
            "2.0:3333333333333333",
        ]

        # Prior-major entries are dropped; same-major minor bumps are preserved
        mixed_changelog = temp_dir / "mixed.changelog.ndjson"
        legacy_entry = {
            "schemaVersion": "1.1",
            "snapshotId": "1.1:old0000000000000",
            "previousSnapshotId": None,
            "changed": True,
        }
        minor_entry = dict(
            d,
            schemaVersion="2.1",
            snapshotId="2.1:4444444444444444",
            previousSnapshotId=d["snapshotId"],
        )
        mixed_changelog.write_text(
            "\n".join(json.dumps(e) for e in [legacy_entry, d]) + "\n",
            encoding="utf-8",
        )
        rolled = build_changelog_entries(
            str(mixed_changelog), minor_entry, max_entries=5
        )
        assert [e["snapshotId"] for e in rolled] == [
            d["snapshotId"],
            "2.1:4444444444444444",
        ]
