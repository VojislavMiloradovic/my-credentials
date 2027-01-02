"""Unit tests for text normalization, B2 ID stability, claim IDs, and validation."""

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cross_artifact_validator import CrossArtifactValidator
from generate_jsonld import clean_str, compute_claim_id
from text_normalization import (
    find_disallowed_invisible_chars,
    normalize_claim_key_text,
    normalize_text,
    normalize_text_list,
)
from update_aws_skills import generate_badge_id, parse_aws_badges_from_csv


class TestTextNormalization:
    """Verify NFC + context-aware Cf stripping using real provider fixtures."""

    def test_strips_aws_zwj_zwnj_watermark_and_retired_prefix_runs(self):
        raw = (
            "[RETIRED]\u200d\u200d\u200d\u200c\u200d\u200c\u200d\u200d "
            "Building\u200d\u200d\u200c Safe\u200d\u200c and\u200c Responsible "
            "Generative AI" + ("\u200d\u200c" * 300)
        )
        cleaned = normalize_text(raw)
        assert cleaned == "[RETIRED] Building Safe and Responsible Generative AI"
        assert find_disallowed_invisible_chars(cleaned) == []

    def test_preserves_legitimate_non_ascii_symbols_and_scripts(self):
        cases = [
            "AWS 云原生向量数据库的选择与最佳实践 (简体中文)",
            "Knowledge Badge - Developing Applications with Apache Spark™",
            "Using SAS® Viya® Copilot in SAS® Visual Analytics",
            "AI\u2011enhanced K\u201112 institutional concepts",
            "Nano Tips to Build Authority on LinkedIn with Shadé Zahrai & Jasmin Alić",
            "\U0001f6e1\ufe0f Build a Secure Agent with Model Armor and Identity",
        ]
        for sample in cases:
            assert normalize_text(sample) == sample
            assert find_disallowed_invisible_chars(sample) == []

    def test_preserves_valid_emoji_zwj_and_persian_zwnj_contexts(self):
        emoji_zwj = "Builder \U0001f468\u200d\U0001f4bb Lab"
        heart_zwj = "Ship \u2764\ufe0f\u200d\U0001f525 Fast"
        persian = "می\u200cخواهم یاد بگیرم"
        for sample in (emoji_zwj, heart_zwj, persian):
            assert normalize_text(sample) == sample
            assert find_disallowed_invisible_chars(sample) == []

    def test_strips_zwsp_nbsp_bom_bidi_controls_and_replacement_char(self):
        ms_learn = (
            "Ensure business continuity and implement disaster recovery "
            "for SAP solutions on Azure\u200b"
        )
        assert normalize_text(ms_learn) == ms_learn[:-1]

        credly_skill = (
            "Explain Intel® Gaudi® AI accelerators \u200bPerformance and Benchmarks"
        )
        assert (
            normalize_text(credly_skill)
            == "Explain Intel® Gaudi® AI accelerators Performance and Benchmarks"
        )

        linkedin = "Introducing the Implementation Process of\u00a0SAP Engagement Cloud"
        assert (
            normalize_text(linkedin)
            == "Introducing the Implementation Process of SAP Engagement Cloud"
        )

        mixed = "\ufeffA\u202eB\u00adC\u2060D\x00E\ufffdF\u2028G"
        assert normalize_text(mixed) == "ABCDEF G"
        assert normalize_text("Line1\nLine2\tOK", multiline=True) == "Line1\nLine2\tOK"
        assert normalize_text("Line1\nLine2", multiline=False) == "Line1 Line2"

    def test_nfc_composes_decomposed_accents(self):
        decomposed = "Shade\u0301"
        assert normalize_text(decomposed) == "Shadé"

    def test_normalize_text_list_deduplicates_after_cleaning(self):
        raw = [
            "Explain Intel® Gaudi® AI accelerators \u200bPerformance",
            "Explain Intel® Gaudi® AI accelerators Performance",
            "\u200b\u200c\u200d",
            {"name": "Cloud\u00a0Security"},
        ]
        assert normalize_text_list(raw) == [
            "Explain Intel® Gaudi® AI accelerators Performance",
            "Cloud Security",
        ]

    def test_clean_str_strips_invisible_and_markdown_syntax(self):
        raw = "**Amazon\u200d\u200c SageMaker** \\| AI\u200b"
        assert clean_str(raw) == "Amazon SageMaker | AI"


class TestUnicodeClaimId:
    """Verify compute_claim_id preserves non-ASCII scripts while matching ASCII."""

    def test_ascii_claim_key_matches_legacy_behavior(self):
        assert (
            normalize_claim_key_text("Microsoft Certified: Azure Fundamentals")
            == "microsoft certified azure fundamentals"
        )

    def test_non_ascii_titles_produce_distinct_claim_ids(self):
        c_zh = {
            "issuer": "Amazon Web Services",
            "name": "AWS 云原生向量数据库的选择与最佳实践 (简体中文)",
        }
        c_en = {
            "issuer": "Amazon Web Services",
            "name": "AWS",
        }
        assert compute_claim_id(c_zh) != compute_claim_id(c_en)
        assert (
            normalize_claim_key_text(c_zh["name"])
            == "aws 云原生向量数据库的选择与最佳实践 简体中文"
        )

    def test_zero_width_noise_does_not_change_claim_id(self):
        dirty = {
            "issuer": "Microsoft Learn",
            "name": "Ensure business continuity on Azure\u200b",
        }
        clean = {
            "issuer": "Microsoft Learn",
            "name": "Ensure business continuity on Azure",
        }
        assert compute_claim_id(dirty) == compute_claim_id(clean)


class TestAwsCsvOptionB2:
    """Verify Option B2 keeps raw-title IDs stable while cleaning display fields."""

    def test_raw_title_used_for_id_and_prefixes_stripped_after_cleaning(self, tmp_path):
        raw_title = (
            "[RETIRED]\u200d\u200c\u200d AWS Free Tier: "
            "Introduction to Monitoring Services" + ("\u200c\u200d" * 20)
        )
        retiring_title = (
            "[RETIRING\u200c\u200d -\u200d\u200c 2027-01-07]\u200c\u200d "
            "AWS for SAP - Cost Optimization" + ("\u200d\u200c" * 10)
        )
        csv_path = tmp_path / "aws-training-activity.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fp:
            writer = csv.writer(fp)
            writer.writerow(
                [
                    "Title",
                    "Type",
                    "Status",
                    "Highest Score",
                    "Assigned on",
                    "Enrolled on",
                    "Started on",
                    "Completed on",
                    "Duration",
                    "Level",
                    "Language",
                ]
            )
            writer.writerow(
                [
                    raw_title,
                    "Digital course",
                    "Retired",
                    "0",
                    "-",
                    "October 18, 2026",
                    "October 18, 2026",
                    "October 18, 2026",
                    "10 minutes",
                    "Fundamental",
                    "English",
                ]
            )
            writer.writerow(
                [
                    retiring_title,
                    "Digital course",
                    "Completed",
                    "0",
                    "-",
                    "December 1, 2026",
                    "December 1, 2026",
                    "December 1, 2026",
                    "15 minutes",
                    "Fundamental",
                    "English",
                ]
            )

        badges = parse_aws_badges_from_csv(str(csv_path), "vojislavmiloradovic")
        assert len(badges) == 2

        retired_badge, retiring_badge = badges
        assert retired_badge["id"] == generate_badge_id(raw_title, "2026-10-18")
        assert retired_badge["title"] == (
            "AWS Free Tier: Introduction to Monitoring Services"
        )
        assert retired_badge["skills"] == [retired_badge["title"]]
        assert find_disallowed_invisible_chars(retired_badge["title"]) == []

        assert retiring_badge["id"] == generate_badge_id(retiring_title, "2026-12-01")
        assert retiring_badge["title"] == "AWS for SAP - Cost Optimization"
        assert retiring_badge["skills"] == [retiring_badge["title"]]
        assert find_disallowed_invisible_chars(retiring_badge["title"]) == []


class TestValidatorTextHygiene:
    """Verify CrossArtifactValidator detects invisible characters in strict mode."""

    def test_detects_disallowed_chars_in_ndjson_and_llms_full(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "credentials.ndjson").write_text(
            '{"id":"aws-skills:1","name":"Bad\u200d\u200c Title","skills":["Clean"]}\n',
            encoding="utf-8",
        )
        (tmp_path / "llms-full.txt").write_text(
            "Clean line\nDirty\u200b line\n", encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)

        validator = CrossArtifactValidator(strict=True, warn_mode=False)
        validator.validate_public_text_hygiene()

        results = {r.check_name: r for r in validator.results}
        assert not results["public_text_hygiene_credentials.ndjson"].passed
        assert results["public_text_hygiene_credentials.ndjson"].severity == "error"
        assert not results["public_text_hygiene_llms-full.txt"].passed
        assert results["public_text_hygiene_llms-full.txt"].severity == "error"

    def test_passes_clean_unicode_artifacts(self, tmp_path, monkeypatch):
        (tmp_path / "credentials.ndjson").write_text(
            '{"id":"gdev:1","name":"\U0001f6e1\ufe0f Build a Secure Agent",'
            '"issuer":"Google","skills":["Apache Spark™"]}\n',
            encoding="utf-8",
        )
        (tmp_path / "llms-full.txt").write_text(
            "AWS 云原生向量数据库的选择与最佳实践 (简体中文)\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)

        validator = CrossArtifactValidator(strict=True, warn_mode=False)
        validator.validate_public_text_hygiene()

        assert all(r.passed for r in validator.results)
