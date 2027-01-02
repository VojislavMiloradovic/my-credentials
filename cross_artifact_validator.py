"""
cross_artifact_validator.py
===========================

Cross-artifact semantic validator for the credentials repository.

Compares source snapshots, archives, README totals, JSON-LD totals,
llms.txt, and llms-full.txt for consistency.

Checks:
- Record counts match across all artifacts for each platform
- Platform totals match between README, indexes, llms.txt, JSON-LD
- Retirement status consistency between source, archives, and JSON-LD
- Latest record ordering consistency
- No platform is omitted from any generated artifact

CI fails when:
- Records disappear between artifacts
- Platform counts disagree
- Generated files omit a platform
- Retirement status differs between artifacts
"""

import glob
import hashlib
import json
import logging
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jsonschema

# Layer manifest integration
from layer_manifest import LayerManifest, get_artifact_layer_mapping, load_manifest
from loss_guard import compute_content_hash
from models.fingerprint_schemas import get_id_field
from text_normalization import find_disallowed_invisible_chars

# Logging Setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("cross_artifact_validator")

# Constants
ARCHIVE_DIR = "archives"
README_PATH = "README.md"
JSONLD_PATH = "credentials.jsonld"
FEED_JSON_PATH = "credentials.feed.json"
FEED_NDJSON_PATH = "credentials.ndjson"
FEED_SCHEMA_PATH = "credentials.feed.schema.json"
FEED_DELTA_PATH = "credentials.delta.json"
FEED_CHANGELOG_PATH = "credentials.changelog.ndjson"
LLMS_PATH = "llms.txt"
LLMS_FULL_PATH = "llms-full.txt"
VALIDATION_DIR = "for_validation"

L1_SOURCE_FILES: dict[str, tuple[str, str]] = {
    "microsoft-learn": ("microsoft-learn.json", "achievements"),
    "google-skills": ("google_skills_badges.json", "badges"),
    "aws-skills": ("aws_skill_badges.json", "badges"),
    "credly": ("credly_badges.json", "credentials"),
    "linkedin-certifications": ("linkedin-certifications.json", "certifications"),
    "google-developer": ("google-developer.json", "combined_feed"),
}


def _parse_comparable_dt(value: Any) -> datetime | None:
    """Parse ISO-8601 date/datetime into timezone-aware UTC datetime for safe comparison."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw or raw.upper() == "N/A":
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


# Map platform keys to validation file names (they don't always match platform_key + *.json)
VALIDATION_FILES = {
    "microsoft-learn": ["microsoft-learn.json", "microsoft-learn-baseline.json"],
    "google-skills": ["google_skills_badges.json", "google-skills-baseline.json"],
    "aws-skills": ["aws_skill_badges.json", "aws-skills-baseline.json"],
    "credly": ["credly_badges.json", "credly-baseline.json"],
    "linkedin-certifications": [
        "linkedin-certifications.json",
        "linkedin-certifications-baseline.json",
    ],
    "google-developer": ["google-developer.json"],
}

# Platform configurations
PLATFORMS = {
    "microsoft-learn": {
        "name": "Microsoft Learn",
        "index_file": "microsoft-learn-index.md",
        "complete_file": "microsoft-learn-complete.md",
        "readme_marker_start": "<!-- MS_LEARN_START -->",
        "readme_marker_end": "<!-- MS_LEARN_END -->",
        "count_keys": [
            "ms_learn_units",
            "ms_learn_achievements",
            "ms_learn_badges",
            "ms_learn_xp",
        ],
        "index_total_pattern": r"\*\*Total Records Archived:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"Completed Individual Units.*?:\*\*\s*([\d,]+)",
            r"Total Experience Points.*?:\*\*\s*([\d,]+)",
            r"Badges Earned.*?:\*\*\s*([\d,]+)",
        ],
    },
    "google-skills": {
        "name": "Google Skills",
        "index_file": "google-skills-index.md",
        "complete_file": "google-skills-complete.md",
        "readme_marker_start": "<!-- GOOGLE_SKILLS_START -->",
        "readme_marker_end": "<!-- GOOGLE_SKILLS_END -->",
        "count_keys": ["gcp_badges"],
        "index_total_pattern": r"\*\*Total Records Archived:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"Total Portfolio Credentials.*?:\*\*\s*([\d,]+)",
        ],
    },
    "aws-skills": {
        "name": "AWS Skills",
        "index_file": "aws-skills-index.md",
        "complete_file": "aws-skills-complete.md",
        "readme_marker_start": "<!-- AWS_SKILLS_START -->",
        "readme_marker_end": "<!-- AWS_SKILLS_END -->",
        "count_keys": ["aws_activities"],
        "index_total_pattern": r"\*\*Total Records Archived:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"Total Portfolio Credentials.*?:\*\*\s*([\d,]+)",
        ],
    },
    "credly": {
        "name": "Credly",
        "index_file": "credly-index.md",
        "complete_file": "credly-complete.md",
        "readme_marker_start": "<!-- CREDLY_BADGES_START -->",
        "readme_marker_end": "<!-- CREDLY_BADGES_END -->",
        "count_keys": ["credly_credentials"],
        "index_total_pattern": r"\*\*Total Records Archived:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"Total Portfolio Credentials.*?:\*\*\s*([\d,]+)",
        ],
    },
    "linkedin-certifications": {
        "name": "LinkedIn",
        "index_file": "linkedin-certifications-index.md",
        "complete_file": "linkedin-certifications-complete.md",
        "readme_marker_start": "<!-- LINKEDIN_START -->",
        "readme_marker_end": "<!-- LINKEDIN_END -->",
        "count_keys": ["linkedin_certs"],
        "index_total_pattern": r"\*\*Total Records Archived:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"Total External Certifications Verified.*?\|\s*([\d,]+)",
        ],
    },
    "google-developer": {
        "name": "Google Developer",
        "index_file": "google-developer-index.md",
        "complete_file": "google-developer-complete.md",
        "readme_marker_start": "<!-- GOOGLE_DEVELOPER_START -->",
        "readme_marker_end": "<!-- GOOGLE_DEVELOPER_END -->",
        "count_keys": ["gdev_badges", "gdev_activities"],
        "index_total_pattern": r"\*\*Total (?:Public Badges|Detailed Activities).*?:\*\*\s*([\d,]+)",
        "readme_patterns": [
            r"\*\*Total Milestones & Milestone Badges\*\*\s*\|\s*([\d,]+)",
            r"\*\*Total Codelabs & Learning Activities\*\*\s*\|\s*([\d,]+)",
            r"Total Milestones.*?:\*\*\s*([\d,]+)",
            r"Total Codelabs.*?:\*\*\s*([\d,]+)",
        ],
    },
}


@dataclass
class ValidationResult:
    """Result of a single validation check."""

    check_name: str
    platform: str | None
    passed: bool
    expected: Any = None
    actual: Any = None
    message: str = ""
    severity: str = "error"  # "error" or "warning"

    def to_dict(self) -> dict:
        return {
            "check": self.check_name,
            "platform": self.platform,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "message": self.message,
            "severity": self.severity,
        }


@dataclass
class PlatformCounts:
    """Aggregated counts for a platform from various sources."""

    platform: str
    source_records: int = 0  # L0_raw
    l1_normalized_records: int = 0  # L1_normalized (from for_validation)
    archive_complete_records: int = 0  # L2_published
    index_total: int = 0  # L2_published (index)
    readme_count: int = 0  # L3_display
    jsonld_count: int = 0  # L2_published
    llms_txt_count: int = 0  # L3_display
    llms_full_count: int = 0  # inclusion boolean
    retired_in_source: int = 0
    retired_in_archive: int = 0
    retired_in_jsonld: int = 0
    latest_record_date_source: str | None = None
    latest_record_date_archive: str | None = None
    latest_record_date_jsonld: str | None = None
    # Provenance tracking
    provenance_source_platform: str | None = None
    provenance_retrieval_method: str | None = None
    provenance_retrieved_at: str | None = None
    provenance_verification_status: str | None = None
    provenance_evidence_level: str | None = None
    provenance_verification_url_kind: str | None = None
    provenance_source_record_id: str | None = None
    provenance_source_url: str | None = None
    provenance_verify_url: str | None = None
    provenance_last_verified_at: str | None = None
    provenance_assertion_check_status: str | None = None
    provenance_source_hash: str | None = None


class CrossArtifactValidator:
    """Main validator class for cross-artifact consistency."""

    def __init__(self, strict: bool = True, warn_mode: bool = False):
        self.strict = strict
        self.warn_mode = warn_mode
        self.results: list[ValidationResult] = []
        self.platform_data: dict[str, PlatformCounts] = {}
        # Load layer manifest
        try:
            self.manifest: LayerManifest = load_manifest()
            self.artifact_layer_map = get_artifact_layer_mapping()
        except Exception as e:
            logger.warning(f"Could not load layer manifest: {e}")
            self.manifest = None
            self.artifact_layer_map = {}

    def add_result(self, result: ValidationResult) -> None:
        """Add a validation result."""
        self.results.append(result)
        status = (
            "[OK] PASS"
            if result.passed
            else ("[WARN] WARN" if result.severity == "warning" else "[FAIL] FAIL")
        )
        platform_str = f"[{result.platform}] " if result.platform else ""
        logger.info(f"{status} {platform_str}{result.check_name}: {result.message}")
        if (
            not result.passed
            and result.expected is not None
            and result.actual is not None
        ):
            logger.info(f"   Expected: {result.expected}, Actual: {result.actual}")

    def _read_file_safe(self, filepath: str) -> str | None:
        """Safely read a file, return None if not found."""
        try:
            if os.path.exists(filepath):
                with open(filepath, "r", encoding="utf-8") as f:
                    return f.read()
        except Exception as e:
            logger.warning(f"Failed to read {filepath}: {e}")
        return None

    def _parse_int(self, s: str | None) -> int:
        """Parse integer from string, handling commas and unavailable."""
        if not s or s == "[unavailable]":
            return 0
        try:
            return int(str(s).replace(",", ""))
        except (ValueError, TypeError):
            return 0

    def validate_source_snapshots(self) -> None:
        """Validate source snapshot files in for_validation/."""
        logger.info("[SEARCH] Validating source snapshots...")

        for platform_key in PLATFORMS:
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )

            # Get validation file names for this platform
            validation_filenames = VALIDATION_FILES.get(platform_key, [])
            files = [
                os.path.join(VALIDATION_DIR, fname)
                for fname in validation_filenames
                if os.path.exists(os.path.join(VALIDATION_DIR, fname))
            ]

            total_records = 0
            l1_normalized_records = 0
            retired_count = 0
            latest_date = None

            # Get L1 output specification from manifest
            l1_output_records = None
            l1_output_streams = None
            if self.manifest and platform_key in self.manifest.platforms:
                l1_def = self.manifest.platforms[platform_key].L1_normalized
                l1_output_records = l1_def.output_records
                l1_output_streams = l1_def.output_streams

            for filepath in files:
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        data = json.load(f)

                    # Extract all records for source_records (L0_raw)
                    # Priority: combined_feed (deduplicated) > individual keys
                    all_records = []
                    if isinstance(data, dict):
                        # Priority 1: combined_feed (deduplicated union) - use ONLY this if present
                        if "combined_feed" in data and isinstance(
                            data["combined_feed"], list
                        ):
                            all_records = data["combined_feed"]
                        else:
                            # Fallback: sum individual keys (for platforms without combined_feed)
                            for key in (
                                "badges",
                                "achievements",
                                "learning_paths",
                                "certifications",
                                "public_badges",
                                "detailed_learnings",
                                "verifiable_credentials",
                                "user_creds",
                                "userCredentials",
                                "credentials",
                            ):
                                if key in data and isinstance(data[key], list):
                                    all_records.extend(data[key])
                            if (
                                not all_records
                                and "records" in data
                                and isinstance(data["records"], list)
                            ):
                                all_records = data["records"]
                    elif isinstance(data, list):
                        all_records = data

                    for record in all_records:
                        if isinstance(record, dict):
                            total_records += 1
                            if record.get("retired") is True:
                                retired_count += 1
                            date_str = (
                                record.get("date")
                                or record.get("issued_at")
                                or record.get("earned_at")
                            )
                            if date_str:
                                dt = _parse_comparable_dt(date_str)
                                if dt and (latest_date is None or dt > latest_date):
                                    latest_date = dt

                    # Extract L1_normalized records based on manifest
                    # Priority: combined_feed (deduplicated) > output_records > sum of output_streams
                    if isinstance(data, dict) and "combined_feed" in data:
                        l1_records = data["combined_feed"]
                        if isinstance(l1_records, list):
                            l1_normalized_records = len(
                                [r for r in l1_records if isinstance(r, dict)]
                            )
                    elif (
                        l1_output_records
                        and isinstance(data, dict)
                        and l1_output_records in data
                    ):
                        l1_records = data[l1_output_records]
                        if isinstance(l1_records, list):
                            l1_normalized_records = len(
                                [r for r in l1_records if isinstance(r, dict)]
                            )
                    elif l1_output_streams and isinstance(data, dict):
                        for stream in l1_output_streams:
                            if stream in data and isinstance(data[stream], list):
                                l1_normalized_records += len(
                                    [r for r in data[stream] if isinstance(r, dict)]
                                )

                except Exception as e:
                    logger.warning(f"Failed to parse {filepath}: {e}")

            counts.source_records = total_records
            counts.l1_normalized_records = (
                l1_normalized_records if l1_normalized_records > 0 else total_records
            )
            counts.retired_in_source = retired_count
            counts.latest_record_date_source = (
                latest_date.isoformat() if latest_date else None
            )

            # If no validation files exist for this platform, skip the check
            # This allows pipelines to regenerate missing for_validation files
            if not files:
                logger.info(
                    f"[{platform_key}] No source snapshot files found in {VALIDATION_DIR} -- "
                    f"skipping source_snapshot_exists check (allows regeneration)"
                )
                # Don't add a failed result; just continue
                continue

            self.add_result(
                ValidationResult(
                    check_name="source_snapshot_exists",
                    platform=platform_key,
                    passed=total_records > 0,
                    expected="> 0",
                    actual=total_records,
                    message=f"Source snapshot has {total_records} records ({retired_count} retired)",
                    severity="warning",
                )
            )

    def validate_archive_complete(self) -> None:
        """Validate monolithic complete archive files."""
        logger.info("[SEARCH] Validating archive complete files...")

        for platform_key, config in PLATFORMS.items():
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )

            filepath = os.path.join(ARCHIVE_DIR, config["complete_file"])
            content = self._read_file_safe(filepath)

            if not content:
                self.add_result(
                    ValidationResult(
                        check_name="archive_complete_exists",
                        platform=platform_key,
                        passed=False,
                        expected="file exists",
                        actual="missing",
                        message=f"Complete archive file missing: {filepath}",
                    )
                )
                continue

            # Count table data rows
            table_rows = 0
            retired_count = 0
            latest_date = None

            lines = content.splitlines()
            in_table = False
            separator_re = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+$")

            for i, line in enumerate(lines):
                line = line.strip()
                if line.startswith("|") and line.endswith("|"):
                    if (
                        not in_table
                        and i + 1 < len(lines)
                        and separator_re.match(lines[i + 1].strip())
                    ):
                        in_table = True
                        continue
                    elif in_table and separator_re.match(line):
                        continue
                    elif in_table:
                        table_rows += 1
                        # Check for retired marker
                        if (
                            "retired" in line.lower()
                            or "content retired" in line.lower()
                        ):
                            retired_count += 1
                        # Extract date
                        date_match = re.search(r"\b(20\d{2}-\d{2}(-\d{2})?)\b", line)
                        if date_match:
                            dt = _parse_comparable_dt(date_match.group(1))
                            if dt and (latest_date is None or dt > latest_date):
                                latest_date = dt

            counts.archive_complete_records = table_rows
            counts.retired_in_archive = retired_count
            counts.latest_record_date_archive = (
                latest_date.isoformat() if latest_date else None
            )

            self.add_result(
                ValidationResult(
                    check_name="archive_complete_parsed",
                    platform=platform_key,
                    passed=table_rows > 0,
                    expected="> 0",
                    actual=table_rows,
                    message=f"Complete archive has {table_rows} records ({retired_count} retired)",
                )
            )

    def validate_index_files(self) -> None:
        """Validate platform index files."""
        logger.info("[SEARCH] Validating platform index files...")

        for platform_key, config in PLATFORMS.items():
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )

            filepath = os.path.join(ARCHIVE_DIR, config["index_file"])
            content = self._read_file_safe(filepath)

            if not content:
                self.add_result(
                    ValidationResult(
                        check_name="index_file_exists",
                        platform=platform_key,
                        passed=False,
                        expected="file exists",
                        actual="missing",
                        message=f"Index file missing: {filepath}",
                    )
                )
                continue

            # Extract total from index - handle markdown bold
            pattern = config.get(
                "index_total_pattern", r"\*\*Total Records Archived:\*\*\s*([\d,]+)"
            )
            match = re.search(pattern, content, re.IGNORECASE)
            total = self._parse_int(match.group(1)) if match else 0

            counts.index_total = total

            self.add_result(
                ValidationResult(
                    check_name="index_total_parsed",
                    platform=platform_key,
                    passed=total > 0,
                    expected="> 0",
                    actual=total,
                    message=f"Index reports {total} total records",
                )
            )

    def validate_readme(self) -> None:
        """Validate README.md marker sections for consistency."""
        logger.info("[SEARCH] Validating README.md...")

        content = self._read_file_safe(README_PATH)
        if not content:
            logger.error("README.md not found!")
            return

        for platform_key, config in PLATFORMS.items():
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )

            start_marker = config["readme_marker_start"]
            end_marker = config["readme_marker_end"]

            if start_marker not in content or end_marker not in content:
                self.add_result(
                    ValidationResult(
                        check_name="readme_markers_present",
                        platform=platform_key,
                        passed=False,
                        expected="markers present",
                        actual="missing",
                        message=f"README markers missing for {config['name']}",
                    )
                )
                continue

            # Extract content between markers
            block = content.split(start_marker)[1].split(end_marker)[0]

            # Try to extract count from the block using platform-specific patterns
            total = 0
            readme_patterns = config.get("readme_patterns", [])
            for pattern in readme_patterns:
                match = re.search(pattern, block, re.IGNORECASE)
                if match:
                    total = self._parse_int(match.group(1))
                    break

            counts.readme_count = total

            self.add_result(
                ValidationResult(
                    check_name="readme_count_parsed",
                    platform=platform_key,
                    passed=total > 0,
                    expected="> 0",
                    actual=total,
                    message=f"README reports {total} records",
                )
            )

    def validate_jsonld(self) -> None:
        """Validate JSON-LD credentials file."""
        logger.info("[SEARCH] Validating JSON-LD...")

        content = self._read_file_safe(JSONLD_PATH)
        if not content:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message="JSON-LD file missing",
                )
            )
            return

        try:
            data = json.loads(content)
            credentials = data.get("mainEntity", {}).get("hasCredential", [])

            # Count by platform using the explicit platform field, fallback to issuer detection
            platform_counts = {k: 0 for k in PLATFORMS}
            platform_retired = {k: 0 for k in PLATFORMS}
            platform_latest = {k: None for k in PLATFORMS}

            for cred in credentials:
                # Prefer explicit platform field from JSON-LD
                platform_key = cred.get("platform")

                # Fallback to issuer-based detection for backward compatibility
                if not platform_key:
                    issuer = cred.get("recognizedBy", {}).get("name", "").lower()
                    if "microsoft" in issuer or "learn" in issuer:
                        platform_key = "microsoft-learn"
                    elif "google cloud" in issuer or "google skills" in issuer:
                        platform_key = "google-skills"
                    elif "amazon web services" in issuer or "aws" in issuer:
                        platform_key = "aws-skills"
                    elif "credly" in issuer:
                        platform_key = "credly"
                    elif "linkedin" in issuer:
                        platform_key = "linkedin-certifications"
                    elif "google developer" in issuer:
                        platform_key = "google-developer"

                if platform_key:
                    platform_counts[platform_key] += 1
                    if cred.get("credentialStatus") == "Retired":
                        platform_retired[platform_key] += 1

                    date_str = cred.get("dateCreated")
                    if date_str:
                        dt = _parse_comparable_dt(date_str)
                        if dt and (
                            platform_latest[platform_key] is None
                            or dt > platform_latest[platform_key]
                        ):
                            platform_latest[platform_key] = dt

            for platform_key in PLATFORMS:
                counts = self.platform_data.setdefault(
                    platform_key, PlatformCounts(platform=platform_key)
                )
                counts.jsonld_count = platform_counts.get(platform_key, 0)
                counts.retired_in_jsonld = platform_retired.get(platform_key, 0)
                counts.latest_record_date_jsonld = (
                    platform_latest[platform_key].isoformat()
                    if platform_latest.get(platform_key)
                    else None
                )

                self.add_result(
                    ValidationResult(
                        check_name="jsonld_count",
                        platform=platform_key,
                        passed=counts.jsonld_count > 0,
                        expected="> 0",
                        actual=counts.jsonld_count,
                        message=f"JSON-LD has {counts.jsonld_count} credentials ({counts.retired_in_jsonld} retired)",
                    )
                )

                plat_creds = [
                    c
                    for c in credentials
                    if (
                        c.get("platform")
                        or self._infer_platform(
                            c.get("recognizedBy", {}).get("name", "")
                        )
                    )
                    == platform_key
                ]
                if plat_creds:
                    missing_ids = sum(
                        1 for c in plat_creds if not c.get("sourceRecordId")
                    )
                    missing_hashes = sum(
                        1 for c in plat_creds if not c.get("sourceHash")
                    )
                    self.add_result(
                        ValidationResult(
                            check_name="jsonld_provenance_ids_and_hashes",
                            platform=platform_key,
                            passed=(missing_ids == 0 and missing_hashes == 0),
                            expected="0 missing sourceRecordId/sourceHash",
                            actual=f"missing_id={missing_ids}, missing_hash={missing_hashes}",
                            message=(
                                "All JSON-LD records carry non-null sourceRecordId and sourceHash"
                                if (missing_ids == 0 and missing_hashes == 0)
                                else f"JSON-LD provenance missing sourceRecordId ({missing_ids}) or sourceHash ({missing_hashes})"
                            ),
                            severity="error" if not self.warn_mode else "warning",
                        )
                    )

            # Validate companion compact machine feeds and L1 -> JSON-LD sourceHash parity
            if self._should_check_companion(
                JSONLD_PATH,
                "credentials.jsonld",
                FEED_JSON_PATH,
                "credentials.feed.json",
            ) or self._should_check_companion(
                JSONLD_PATH,
                "credentials.jsonld",
                FEED_NDJSON_PATH,
                "credentials.ndjson",
            ):
                self._validate_machine_feeds(credentials)

            if self._should_check_companion(
                JSONLD_PATH, "credentials.jsonld", VALIDATION_DIR, "for_validation"
            ):
                self._validate_l1_jsonld_parity(credentials)

        except json.JSONDecodeError as e:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_valid",
                    platform=None,
                    passed=False,
                    expected="valid JSON",
                    actual=f"parse error: {e}",
                    message="JSON-LD is not valid JSON",
                )
            )

    @staticmethod
    def _infer_platform(issuer_name: str) -> str:
        """Infer platform key from recognizedBy organization name."""
        issuer = (issuer_name or "").lower()
        if "microsoft" in issuer or "learn" in issuer:
            return "microsoft-learn"
        if "google cloud" in issuer or "google skills" in issuer:
            return "google-skills"
        if "amazon web services" in issuer or "aws" in issuer:
            return "aws-skills"
        if "credly" in issuer:
            return "credly"
        if "linkedin" in issuer:
            return "linkedin-certifications"
        if "google developer" in issuer:
            return "google-developer"
        return ""

    @staticmethod
    def _resolve_companion_path(
        primary_path: str, configured_path: str, default_name: str
    ) -> str:
        """Resolve sibling companion path when tests override only the primary path."""
        if configured_path != default_name:
            return configured_path
        if primary_path != os.path.basename(primary_path):
            return os.path.join(os.path.dirname(primary_path) or ".", default_name)
        return configured_path

    @staticmethod
    def _should_check_companion(
        primary_path: str,
        primary_default: str,
        companion_path: str,
        companion_default: str,
    ) -> bool:
        """Check companions in real/staged runs or when explicitly overridden/colocated in tests."""
        if primary_path == primary_default:
            return True
        if companion_path != companion_default:
            return True
        sibling = os.path.join(
            os.path.dirname(primary_path) or ".", os.path.basename(companion_default)
        )
        return os.path.exists(sibling)

    def _validate_machine_feeds(self, jsonld_credentials: list[dict[str, Any]]) -> None:
        """Validate credentials.feed.json and credentials.ndjson parity with JSON-LD."""
        severity = "error" if not self.warn_mode else "warning"
        expected_total = len(jsonld_credentials)
        expected_by_platform = Counter(
            str(
                c.get("platform")
                or self._infer_platform(c.get("recognizedBy", {}).get("name", ""))
                or "unknown"
            )
            for c in jsonld_credentials
        )
        expected_identity = Counter(
            (
                str(c.get("platform") or ""),
                str(c.get("sourceRecordId") or ""),
                str(c.get("sourceHash") or ""),
            )
            for c in jsonld_credentials
        )

        feed_json_path = self._resolve_companion_path(
            JSONLD_PATH, FEED_JSON_PATH, "credentials.feed.json"
        )
        feed_ndjson_path = self._resolve_companion_path(
            JSONLD_PATH, FEED_NDJSON_PATH, "credentials.ndjson"
        )
        feed_schema_path = self._resolve_companion_path(
            JSONLD_PATH, FEED_SCHEMA_PATH, "credentials.feed.schema.json"
        )
        feed_delta_path = self._resolve_companion_path(
            JSONLD_PATH, FEED_DELTA_PATH, "credentials.delta.json"
        )
        feed_changelog_path = self._resolve_companion_path(
            JSONLD_PATH, FEED_CHANGELOG_PATH, "credentials.changelog.ndjson"
        )

        # 1. Validate credentials.feed.json
        feed_data: Any = None
        feed_creds: list[dict[str, Any]] = []
        feed_content = self._read_file_safe(feed_json_path)
        if feed_content is None:
            self.add_result(
                ValidationResult(
                    check_name="feed_json_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message=f"Compact JSON feed missing: {feed_json_path}",
                    severity=severity,
                )
            )
        else:
            try:
                feed_data = json.loads(feed_content)
                feed_creds = (
                    feed_data.get("credentials", [])
                    if isinstance(feed_data, dict)
                    else []
                )
                declared_total = (
                    feed_data.get("totalCount") if isinstance(feed_data, dict) else None
                )
                counts_ok = (
                    isinstance(feed_data, dict)
                    and isinstance(feed_creds, list)
                    and declared_total == expected_total
                    and len(feed_creds) == expected_total
                )
                self.add_result(
                    ValidationResult(
                        check_name="feed_json_count_parity",
                        platform=None,
                        passed=counts_ok,
                        expected=expected_total,
                        actual=f"totalCount={declared_total}, items={len(feed_creds) if isinstance(feed_creds, list) else 'invalid'}",
                        message=f"credentials.feed.json matches JSON-LD count ({expected_total})",
                        severity=severity,
                    )
                )

                declared_plat = (
                    feed_data.get("countsByPlatform", {})
                    if isinstance(feed_data, dict)
                    else {}
                )
                actual_feed_plat = Counter(
                    str(item.get("platform") or "unknown")
                    for item in feed_creds
                    if isinstance(item, dict)
                )
                plat_ok = (
                    dict(declared_plat) == dict(sorted(expected_by_platform.items()))
                    and actual_feed_plat == expected_by_platform
                )
                self.add_result(
                    ValidationResult(
                        check_name="feed_json_platform_parity",
                        platform=None,
                        passed=plat_ok,
                        expected=dict(sorted(expected_by_platform.items())),
                        actual=dict(declared_plat)
                        if isinstance(declared_plat, dict)
                        else declared_plat,
                        message="credentials.feed.json per-platform counts match JSON-LD",
                        severity=severity,
                    )
                )

                missing_prov = sum(
                    1
                    for item in feed_creds
                    if not isinstance(item, dict)
                    or not item.get("id")
                    or not item.get("sourceRecordId")
                    or not item.get("sourceHash")
                )
                feed_identity = Counter(
                    (
                        str(item.get("platform") or ""),
                        str(item.get("sourceRecordId") or ""),
                        str(item.get("sourceHash") or ""),
                    )
                    for item in feed_creds
                    if isinstance(item, dict)
                )
                self.add_result(
                    ValidationResult(
                        check_name="feed_json_provenance_parity",
                        platform=None,
                        passed=(
                            missing_prov == 0 and feed_identity == expected_identity
                        ),
                        expected="all items have id/sourceRecordId/sourceHash matching JSON-LD",
                        actual=f"missing_provenance={missing_prov}, identity_match={feed_identity == expected_identity}",
                        message="credentials.feed.json provenance & identity match JSON-LD",
                        severity=severity,
                    )
                )
                feed_id_counts = Counter(
                    str(item.get("id") or "").strip()
                    for item in feed_creds
                    if isinstance(item, dict)
                )
                empty_feed_ids = feed_id_counts.get("", 0)
                dup_feed_ids = {k: v for k, v in feed_id_counts.items() if k and v > 1}
                self.add_result(
                    ValidationResult(
                        check_name="feed_json_unique_ids",
                        platform=None,
                        passed=(empty_feed_ids == 0 and len(dup_feed_ids) == 0),
                        expected="0 empty ids and 0 duplicate id groups",
                        actual=f"empty={empty_feed_ids}, duplicate_groups={len(dup_feed_ids)}",
                        message=(
                            f"credentials.feed.json has {len(feed_creds)} globally unique ids"
                            if empty_feed_ids == 0 and len(dup_feed_ids) == 0
                            else f"credentials.feed.json id collision detected (duplicate_groups={len(dup_feed_ids)}, sample={list(dup_feed_ids)[:3]})"
                        ),
                        severity=severity,
                    )
                )
            except json.JSONDecodeError as e:
                self.add_result(
                    ValidationResult(
                        check_name="feed_json_valid",
                        platform=None,
                        passed=False,
                        expected="valid JSON",
                        actual=f"parse error: {e}",
                        message=f"credentials.feed.json is not valid JSON: {e}",
                        severity=severity,
                    )
                )

        # 2. Validate credentials.ndjson
        ndjson_content = self._read_file_safe(feed_ndjson_path)
        if ndjson_content is None:
            self.add_result(
                ValidationResult(
                    check_name="feed_ndjson_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message=f"Streaming NDJSON feed missing: {feed_ndjson_path}",
                    severity=severity,
                )
            )
        else:
            ndjson_records: list[dict[str, Any]] = []
            parse_errors = 0
            for raw_line in ndjson_content.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed_line = json.loads(line)
                    if isinstance(parsed_line, dict):
                        ndjson_records.append(parsed_line)
                    else:
                        parse_errors += 1
                except json.JSONDecodeError:
                    parse_errors += 1

            self.add_result(
                ValidationResult(
                    check_name="feed_ndjson_valid",
                    platform=None,
                    passed=parse_errors == 0,
                    expected="0 line parse errors",
                    actual=parse_errors,
                    message=f"credentials.ndjson line JSON validity (errors={parse_errors})",
                    severity=severity,
                )
            )

            ndjson_identity = Counter(
                (
                    str(item.get("platform") or ""),
                    str(item.get("sourceRecordId") or ""),
                    str(item.get("sourceHash") or ""),
                )
                for item in ndjson_records
            )
            ndjson_plat = Counter(
                str(item.get("platform") or "unknown") for item in ndjson_records
            )
            ndjson_ok = (
                len(ndjson_records) == expected_total
                and ndjson_plat == expected_by_platform
                and ndjson_identity == expected_identity
            )
            self.add_result(
                ValidationResult(
                    check_name="feed_ndjson_parity",
                    platform=None,
                    passed=ndjson_ok,
                    expected=expected_total,
                    actual=len(ndjson_records),
                    message=f"credentials.ndjson has {len(ndjson_records)} records matching JSON-LD",
                    severity=severity,
                )
            )
            ndjson_id_counts = Counter(
                str(item.get("id") or "").strip() for item in ndjson_records
            )
            empty_ndjson_ids = ndjson_id_counts.get("", 0)
            dup_ndjson_ids = {k: v for k, v in ndjson_id_counts.items() if k and v > 1}
            self.add_result(
                ValidationResult(
                    check_name="feed_ndjson_unique_ids",
                    platform=None,
                    passed=(empty_ndjson_ids == 0 and len(dup_ndjson_ids) == 0),
                    expected="0 empty ids and 0 duplicate id groups",
                    actual=f"empty={empty_ndjson_ids}, duplicate_groups={len(dup_ndjson_ids)}",
                    message=(
                        f"credentials.ndjson has {len(ndjson_records)} globally unique ids"
                        if empty_ndjson_ids == 0 and len(dup_ndjson_ids) == 0
                        else f"credentials.ndjson id collision detected (duplicate_groups={len(dup_ndjson_ids)}, sample={list(dup_ndjson_ids)[:3]})"
                    ),
                    severity=severity,
                )
            )

        # 3. Validate published feed schema & snapshot integrity
        schema_content = self._read_file_safe(feed_schema_path)
        schema_obj: dict[str, Any] | None = None
        if schema_content is None:
            self.add_result(
                ValidationResult(
                    check_name="feed_schema_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message=f"Feed JSON Schema file missing: {feed_schema_path}",
                    severity=severity,
                )
            )
        else:
            schema_valid = False
            schema_detail = "valid"
            try:
                parsed_schema = json.loads(schema_content)
                if not isinstance(parsed_schema, dict):
                    schema_detail = "schema root is not an object"
                else:
                    schema_obj = parsed_schema
                    if isinstance(feed_data, dict):
                        jsonschema.validate(instance=feed_data, schema=schema_obj)
                    schema_valid = True
            except (
                json.JSONDecodeError,
                jsonschema.exceptions.ValidationError,
                jsonschema.exceptions.SchemaError,
            ) as e:
                schema_detail = str(e)

            self.add_result(
                ValidationResult(
                    check_name="feed_schema_valid",
                    platform=None,
                    passed=schema_valid,
                    expected="valid JSON Schema matching credentials.feed.json",
                    actual=schema_detail,
                    message=(
                        "credentials.feed.json validates against published credentials.feed.schema.json"
                        if schema_valid
                        else f"Schema validation failed: {schema_detail}"
                    ),
                    severity=severity,
                )
            )

        # 4. Validate snapshot hash and credentials.delta.json parity
        expected_content_hash = None
        if isinstance(feed_data, dict) and isinstance(feed_creds, list):
            canonical_items = json.dumps(
                feed_creds, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            expected_content_hash = hashlib.sha256(
                canonical_items.encode("utf-8")
            ).hexdigest()
            declared_hash = str(feed_data.get("contentHash") or "")
            declared_snapshot = str(feed_data.get("snapshotId") or "")
            has_policy = isinstance(feed_data.get("compatibilityPolicy"), dict)
            snapshot_ok = (
                declared_hash == expected_content_hash
                and declared_snapshot.endswith(expected_content_hash[:16])
                and has_policy
            )
            self.add_result(
                ValidationResult(
                    check_name="feed_snapshot_integrity",
                    platform=None,
                    passed=snapshot_ok,
                    expected=f"contentHash={expected_content_hash[:16]}... with compatibilityPolicy",
                    actual=f"snapshotId={declared_snapshot}, contentHash={declared_hash[:16]}..., hasPolicy={has_policy}",
                    message=(
                        f"credentials.feed.json snapshotId ({declared_snapshot}) and contentHash verified"
                        if snapshot_ok
                        else "credentials.feed.json snapshotId/contentHash/compatibilityPolicy mismatch or missing"
                    ),
                    severity=severity,
                )
            )

        delta_content = self._read_file_safe(feed_delta_path)
        if delta_content is None:
            self.add_result(
                ValidationResult(
                    check_name="feed_delta_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message=f"Delta feed missing: {feed_delta_path}",
                    severity=severity,
                )
            )
        else:
            delta_ok = False
            delta_detail = "ok"
            try:
                delta_data = json.loads(delta_content)
                if not isinstance(delta_data, dict):
                    delta_detail = "delta root is not an object"
                else:
                    schema_ok = True
                    schema_err = ""
                    if (
                        isinstance(schema_obj, dict)
                        and isinstance(schema_obj.get("$defs"), dict)
                        and "deltaFeed" in schema_obj["$defs"]
                    ):
                        delta_schema = {
                            "$schema": schema_obj.get(
                                "$schema",
                                "http://json-schema.org/draft-07/schema#",
                            ),
                            "$defs": schema_obj["$defs"],
                            "$ref": "#/$defs/deltaFeed",
                        }
                        try:
                            jsonschema.validate(
                                instance=delta_data, schema=delta_schema
                            )
                        except (
                            jsonschema.exceptions.ValidationError,
                            jsonschema.exceptions.SchemaError,
                        ) as e:
                            schema_ok = False
                            schema_err = str(e.message)

                    added = delta_data.get("added", [])
                    updated = delta_data.get("updated", [])
                    removed = delta_data.get("removed", [])
                    counts_obj = delta_data.get("counts", {})
                    unchanged_cnt = delta_data.get("unchangedCount")
                    feed_ids_set = {
                        str(item.get("id") or "")
                        for item in feed_creds
                        if isinstance(item, dict) and item.get("id")
                    }
                    added_ids = {
                        str(x.get("id") or "")
                        for x in added
                        if isinstance(x, dict) and x.get("id")
                    }
                    updated_ids = {
                        str(x.get("id") or "")
                        for x in updated
                        if isinstance(x, dict) and x.get("id")
                    }
                    removed_ids = {
                        str(x.get("id") or "")
                        for x in removed
                        if isinstance(x, dict) and x.get("id")
                    }
                    sets_disjoint = (
                        added_ids.isdisjoint(updated_ids)
                        and added_ids.isdisjoint(removed_ids)
                        and updated_ids.isdisjoint(removed_ids)
                    )
                    in_feed_added = added_ids.issubset(feed_ids_set)
                    in_feed_updated = updated_ids.issubset(feed_ids_set)
                    present_in_feed = in_feed_added and in_feed_updated
                    delta_total = (
                        unchanged_cnt + len(added) + len(updated)
                        if isinstance(unchanged_cnt, int)
                        else -1
                    )
                    counts_match = (
                        isinstance(counts_obj, dict)
                        and counts_obj.get("added") == len(added)
                        and counts_obj.get("updated") == len(updated)
                        and counts_obj.get("removed") == len(removed)
                        and delta_total == len(feed_creds)
                    )
                    summary_ok = True
                    summary_obj = delta_data.get("summaryByPlatform")
                    if summary_obj is not None:
                        expected_summary: dict[str, dict[str, int]] = {}
                        for bucket, entries in (
                            ("added", added),
                            ("updated", updated),
                            ("removed", removed),
                        ):
                            for entry in entries:
                                if not isinstance(entry, dict):
                                    continue
                                plat = str(entry.get("platform") or "unknown")
                                if plat not in expected_summary:
                                    expected_summary[plat] = {
                                        "added": 0,
                                        "updated": 0,
                                        "removed": 0,
                                    }
                                expected_summary[plat][bucket] += 1
                        summary_ok = summary_obj == dict(
                            sorted(expected_summary.items())
                        )

                    feed_hash = (
                        feed_data.get("contentHash")
                        if isinstance(feed_data, dict)
                        else None
                    )
                    feed_snap = (
                        feed_data.get("snapshotId")
                        if isinstance(feed_data, dict)
                        else None
                    )
                    hash_match = (
                        isinstance(feed_data, dict)
                        and delta_data.get("contentHash") == feed_hash
                        and delta_data.get("snapshotId") == feed_snap
                        and delta_data.get("totalCount") == len(feed_creds)
                    )
                    delta_ok = (
                        schema_ok
                        and sets_disjoint
                        and present_in_feed
                        and counts_match
                        and summary_ok
                        and hash_match
                    )
                    if not delta_ok:
                        delta_detail = (
                            f"schema={schema_ok}, disjoint={sets_disjoint}, "
                            f"in_feed={present_in_feed}, counts={counts_match}, "
                            f"summary={summary_ok}, hash={hash_match}"
                        )
                        if schema_err:
                            delta_detail += f" ({schema_err})"
            except json.JSONDecodeError as e:
                delta_detail = f"parse error: {e}"

            self.add_result(
                ValidationResult(
                    check_name="feed_delta_parity",
                    platform=None,
                    passed=delta_ok,
                    expected="valid credentials.delta.json matching feed snapshot and counts",
                    actual=delta_detail,
                    message=(
                        "credentials.delta.json matches feed snapshot and counts"
                        if delta_ok
                        else f"credentials.delta.json validation failed: {delta_detail}"
                    ),
                    severity=severity,
                )
            )

        changelog_content = self._read_file_safe(feed_changelog_path)
        if changelog_content is None:
            self.add_result(
                ValidationResult(
                    check_name="feed_changelog_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message=f"Rolling changelog missing: {feed_changelog_path}",
                    severity=severity,
                )
            )
        else:
            changelog_ok = True
            changelog_entries: list[dict[str, Any]] = []
            changelog_err = "ok"
            delta_schema_for_log = (
                {
                    "$schema": schema_obj.get(
                        "$schema", "http://json-schema.org/draft-07/schema#"
                    ),
                    "$defs": schema_obj["$defs"],
                    "$ref": "#/$defs/deltaFeed",
                }
                if isinstance(schema_obj, dict)
                and isinstance(schema_obj.get("$defs"), dict)
                and "deltaFeed" in schema_obj["$defs"]
                else None
            )
            for idx, raw_line in enumerate(changelog_content.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict):
                        changelog_ok = False
                        changelog_err = f"line {idx} is not an object"
                        break
                    if delta_schema_for_log is not None:
                        jsonschema.validate(instance=entry, schema=delta_schema_for_log)
                    changelog_entries.append(entry)
                except (
                    json.JSONDecodeError,
                    jsonschema.exceptions.ValidationError,
                    jsonschema.exceptions.SchemaError,
                ) as e:
                    changelog_ok = False
                    changelog_err = f"line {idx}: {e}"
                    break

            if changelog_ok and len(changelog_entries) > 20:
                changelog_ok = False
                changelog_err = (
                    f"changelog has {len(changelog_entries)} entries (max 20)"
                )

            if (
                changelog_ok
                and isinstance(feed_data, dict)
                and delta_content is not None
            ):
                try:
                    parsed_delta = json.loads(delta_content)
                    if isinstance(parsed_delta, dict) and parsed_delta.get("changed"):
                        if not changelog_entries:
                            changelog_ok = False
                            changelog_err = (
                                "credentials.changelog.ndjson is empty despite "
                                "changed=true delta"
                            )
                        elif changelog_entries[-1].get(
                            "snapshotId"
                        ) != parsed_delta.get("snapshotId"):
                            changelog_ok = False
                            changelog_err = "latest changelog snapshotId != credentials.delta.json snapshotId"
                except json.JSONDecodeError:
                    pass

            self.add_result(
                ValidationResult(
                    check_name="feed_changelog_valid",
                    platform=None,
                    passed=changelog_ok,
                    expected="valid NDJSON delta entries matching #/$defs/deltaFeed",
                    actual=changelog_err,
                    message=(
                        f"credentials.changelog.ndjson valid ({len(changelog_entries)} snapshot entries)"
                        if changelog_ok
                        else f"credentials.changelog.ndjson validation failed: {changelog_err}"
                    ),
                    severity=severity,
                )
            )

    def _validate_l1_jsonld_parity(
        self, jsonld_credentials: list[dict[str, Any]]
    ) -> None:
        """Verify L1 normalized records in for_validation/ match JSON-LD counts and sourceHashes."""
        severity = "error" if not self.warn_mode else "warning"
        val_dir = self._resolve_companion_path(
            JSONLD_PATH, VALIDATION_DIR, "for_validation"
        )
        if not os.path.isdir(val_dir):
            return

        for platform_key in PLATFORMS:
            source_spec = L1_SOURCE_FILES.get(platform_key)
            if not source_spec:
                continue
            fname, records_key = source_spec
            fpath = os.path.join(val_dir, fname)
            if not os.path.exists(fpath):
                continue

            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    l1_data = json.load(f)
            except Exception as e:
                self.add_result(
                    ValidationResult(
                        check_name="l1_jsonld_source_hash_parity",
                        platform=platform_key,
                        passed=False,
                        expected="valid L1 JSON",
                        actual=str(e),
                        message=f"Failed to read L1 file {fpath}: {e}",
                        severity=severity,
                    )
                )
                continue

            raw_list = l1_data.get(records_key) if isinstance(l1_data, dict) else None
            if not isinstance(raw_list, list):
                continue

            id_field = get_id_field(platform_key) or "id"
            l1_hashes: Counter[str] = Counter()
            for rec in raw_list:
                if not isinstance(rec, dict):
                    continue
                if not (rec.get("title") or rec.get("name")):
                    continue
                rec_hash = (
                    str(rec["source_hash"]).strip()
                    if rec.get("source_hash")
                    else compute_content_hash(rec, id_field, platform_key)
                )
                l1_hashes[rec_hash] += 1

            jsonld_hashes = Counter(
                str(c.get("sourceHash") or "")
                for c in jsonld_credentials
                if (
                    c.get("platform")
                    or self._infer_platform(c.get("recognizedBy", {}).get("name", ""))
                )
                == platform_key
            )

            passed = l1_hashes == jsonld_hashes
            self.add_result(
                ValidationResult(
                    check_name="l1_jsonld_source_hash_parity",
                    platform=platform_key,
                    passed=passed,
                    expected=sum(l1_hashes.values()),
                    actual=sum(jsonld_hashes.values()),
                    message=(
                        f"L1->JSON-LD sourceHash parity verified ({sum(jsonld_hashes.values())} records)"
                        if passed
                        else f"L1->JSON-LD sourceHash mismatch (l1={sum(l1_hashes.values())}, jsonld={sum(jsonld_hashes.values())})"
                    ),
                    severity=severity,
                )
            )

    def _validate_jsonld_provenance(
        self, platform_key: str, credentials: list[dict], counts: PlatformCounts
    ) -> None:
        """Validate provenance metadata in JSON-LD credentials."""
        # Check that required non-nullable provenance fields are present
        required_provenance_fields = [
            "sourcePlatform",
            "retrievalMethod",
            "retrievedAt",
            "verificationStatus",
            "assertionCheckStatus",
            "evidenceLevel",
            "verificationUrlKind",
        ]

        missing_fields = 0
        for cred in credentials:
            for field in required_provenance_fields:
                if cred.get(field) is None:
                    missing_fields += 1

        if missing_fields > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_completeness",
                    platform=platform_key,
                    passed=missing_fields == 0,
                    expected="All provenance fields present",
                    actual=f"{missing_fields} fields missing",
                    message=f"JSON-LD credentials missing {missing_fields} provenance fields",
                    severity="warning",
                )
            )

        # Validate sourcePlatform matches platform
        platform_mismatch = 0
        for cred in credentials:
            if cred.get("sourcePlatform") != platform_key:
                platform_mismatch += 1

        if platform_mismatch > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_platform_match",
                    platform=platform_key,
                    passed=platform_mismatch == 0,
                    expected=f"sourcePlatform == {platform_key}",
                    actual=f"{platform_mismatch} mismatches",
                    message=f"JSON-LD sourcePlatform mismatch: {platform_mismatch} credentials have wrong platform",
                    severity="warning",
                )
            )

        # Validate retrievalMethod is one of expected values
        invalid_retrieval_method = 0
        valid_methods = ["api", "scrape", "export", "manual", "unknown"]
        for cred in credentials:
            if cred.get("retrievalMethod") not in valid_methods:
                invalid_retrieval_method += 1

        if invalid_retrieval_method > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_retrieval_method",
                    platform=platform_key,
                    passed=invalid_retrieval_method == 0,
                    expected=f"retrievalMethod in {valid_methods}",
                    actual=f"{invalid_retrieval_method} invalid",
                    message=f"JSON-LD invalid retrievalMethod: {invalid_retrieval_method} credentials",
                    severity="warning",
                )
            )

        # Validate verificationStatus is one of expected values
        invalid_verification_status = 0
        valid_statuses = [
            "assertion_verified",
            "source_verified",
            "unverified",
            "retired",
            "expired",
            "unknown",
        ]
        for cred in credentials:
            if cred.get("verificationStatus") not in valid_statuses:
                invalid_verification_status += 1

        if invalid_verification_status > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_verification_status",
                    platform=platform_key,
                    passed=invalid_verification_status == 0,
                    expected=f"verificationStatus in {valid_statuses}",
                    actual=f"{invalid_verification_status} invalid",
                    message=f"JSON-LD invalid verificationStatus: {invalid_verification_status} credentials",
                    severity="warning",
                )
            )

        # Validate assertionCheckStatus is one of expected values
        valid_assertion_statuses = [
            "alive",
            "stale",
            "dead",
            "unchecked",
            "not_applicable",
        ]
        invalid_assertion_status = sum(
            1
            for cred in credentials
            if cred.get("assertionCheckStatus") not in valid_assertion_statuses
        )
        if invalid_assertion_status > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_assertion_check_status",
                    platform=platform_key,
                    passed=False,
                    expected=f"assertionCheckStatus in {valid_assertion_statuses}",
                    actual=f"{invalid_assertion_status} invalid",
                    message=f"JSON-LD invalid assertionCheckStatus: {invalid_assertion_status} credentials",
                    severity="warning",
                )
            )

        # Validate semantic consistency between verificationStatus, assertionCheckStatus, and lastVerifiedAt
        inconsistent_assertions = 0
        for cred in credentials:
            v_status = cred.get("verificationStatus")
            a_status = cred.get("assertionCheckStatus")
            last_verified = cred.get("lastVerifiedAt")
            if (
                v_status == "assertion_verified"
                and (a_status != "alive" or not last_verified)
            ) or (v_status == "source_verified" and a_status == "alive"):
                inconsistent_assertions += 1
        if inconsistent_assertions > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_assertion_consistency",
                    platform=platform_key,
                    passed=False,
                    expected="assertion_verified requires alive+lastVerifiedAt; source_verified excludes alive",
                    actual=f"{inconsistent_assertions} inconsistent",
                    message=(
                        "JSON-LD verificationStatus/assertionCheckStatus mismatch: "
                        f"{inconsistent_assertions} credentials"
                    ),
                    severity="warning",
                )
            )

        # Validate evidenceLevel and verificationUrlKind
        valid_evidence_levels = [
            "issuer_credential",
            "issuer_profile",
            "platform_activity",
            "self_reported",
        ]
        invalid_evidence_level = sum(
            1
            for cred in credentials
            if cred.get("evidenceLevel") not in valid_evidence_levels
        )
        if invalid_evidence_level > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_evidence_level",
                    platform=platform_key,
                    passed=False,
                    expected=f"evidenceLevel in {valid_evidence_levels}",
                    actual=f"{invalid_evidence_level} invalid",
                    message=f"JSON-LD invalid evidenceLevel: {invalid_evidence_level} credentials",
                    severity="warning",
                )
            )

        valid_url_kinds = [
            "credential_assertion",
            "profile_page",
            "catalog_page",
            "none",
        ]
        invalid_url_kind = sum(
            1
            for cred in credentials
            if cred.get("verificationUrlKind") not in valid_url_kinds
        )
        if invalid_url_kind > 0:
            self.add_result(
                ValidationResult(
                    check_name="jsonld_provenance_verification_url_kind",
                    platform=platform_key,
                    passed=False,
                    expected=f"verificationUrlKind in {valid_url_kinds}",
                    actual=f"{invalid_url_kind} invalid",
                    message=f"JSON-LD invalid verificationUrlKind: {invalid_url_kind} credentials",
                    severity="warning",
                )
            )

        # Validate retirement metadata fields
        self._validate_retirement_metadata(platform_key, credentials)

        # Store provenance metadata in counts for cross-artifact comparison
        # Filter credentials for this platform
        platform_credentials = [
            c
            for c in credentials
            if (
                c.get("platform")
                or self._infer_platform(c.get("recognizedBy", {}).get("name", ""))
            )
            == platform_key
        ]
        if platform_credentials:
            cred = platform_credentials[0]
            counts.provenance_source_platform = cred.get("sourcePlatform")
            counts.provenance_retrieval_method = cred.get("retrievalMethod")
            counts.provenance_retrieved_at = cred.get("retrievedAt")
            counts.provenance_verification_status = cred.get("verificationStatus")
            counts.provenance_evidence_level = cred.get("evidenceLevel")
            counts.provenance_verification_url_kind = cred.get("verificationUrlKind")
            counts.provenance_source_record_id = cred.get("sourceRecordId")
            counts.provenance_source_url = cred.get("sourceUrl")
            counts.provenance_verify_url = cred.get("verifyUrl")
            counts.provenance_last_verified_at = cred.get("lastVerifiedAt")
            counts.provenance_assertion_check_status = cred.get("assertionCheckStatus")
            counts.provenance_source_hash = cred.get("sourceHash")

    def _validate_retirement_metadata(
        self, platform_key: str, credentials: list[dict]
    ) -> None:
        """Validate retirement metadata fields in JSON-LD credentials."""
        # Filter credentials for this platform
        platform_credentials = [
            c
            for c in credentials
            if (
                c.get("platform")
                or self._infer_platform(c.get("recognizedBy", {}).get("name", ""))
            )
            == platform_key
        ]

        if not platform_credentials:
            return

        valid_sources = {"source_csv", "registry", "auto"}

        for cred in platform_credentials:
            if not (
                cred.get("retired", False) or cred.get("credentialStatus") == "Retired"
            ):
                continue

            # Validate retirement_source
            retirement_source = cred.get("retirement_source")
            if retirement_source is not None and retirement_source not in valid_sources:
                self.add_result(
                    ValidationResult(
                        check_name="jsonld_retirement_source_valid",
                        platform=platform_key,
                        passed=False,
                        expected=f"retirement_source in {valid_sources}",
                        actual=retirement_source,
                        message=f"JSON-LD invalid retirement_source: {retirement_source}",
                        severity="warning",
                    )
                )

            # Validate retired_at date format (ISO 8601 YYYY-MM-DD)
            retired_at = cred.get("retired_at")
            if retired_at is not None:
                try:
                    datetime.fromisoformat(retired_at)
                except (ValueError, TypeError):
                    self.add_result(
                        ValidationResult(
                            check_name="jsonld_retired_at_format",
                            platform=platform_key,
                            passed=False,
                            expected="ISO 8601 date (YYYY-MM-DD)",
                            actual=retired_at,
                            message=f"JSON-LD invalid retired_at format: {retired_at}",
                            severity="warning",
                        )
                    )

            # Validate retirement_reason is present for source_csv
            retirement_source = cred.get("retirement_source")
            retirement_reason = cred.get("retirement_reason")
            if retirement_source == "source_csv" and not retirement_reason:
                self.add_result(
                    ValidationResult(
                        check_name="jsonld_retirement_reason_present",
                        platform=platform_key,
                        passed=False,
                        expected="retirement_reason present for source_csv",
                        actual="missing",
                        message="JSON-LD missing retirement_reason for source_csv retirement",
                        severity="warning",
                    )
                )

    def validate_llms_txt(self) -> None:
        """Validate llms.txt portfolio counts."""
        logger.info("[SEARCH] Validating llms.txt...")

        content = self._read_file_safe(LLMS_PATH)
        if not content:
            self.add_result(
                ValidationResult(
                    check_name="llms_txt_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message="llms.txt missing",
                )
            )
            return

        # Extract counts from llms.txt
        patterns = {
            "microsoft-learn": [
                r"Microsoft Learn.*?(\d[\d,]*)\s*completed units",
                r"Microsoft Learn.*?(\d[\d,]*)\s*total achievements",
            ],
            "google-skills": [r"Google Cloud Skills.*?(\d[\d,]*)\s*badges"],
            "aws-skills": [r"AWS Skill Builder.*?(\d[\d,]*)\s*completed"],
            "credly": [r"Credly.*?(\d[\d,]*)\s*credentials"],
            "linkedin-certifications": [r"LinkedIn.*?(\d[\d,]*)\s*certifications"],
            "google-developer": [r"Google Developer.*?(\d[\d,]*)\s*milestone badges"],
        }

        for platform_key in PLATFORMS:
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )
            platform_patterns = patterns.get(platform_key, [])

            total = 0
            for pattern in platform_patterns:
                match = re.search(pattern, content, re.IGNORECASE)
                if match:
                    total = self._parse_int(match.group(1))
                    break

            counts.llms_txt_count = total

            self.add_result(
                ValidationResult(
                    check_name="llms_txt_count",
                    platform=platform_key,
                    passed=total > 0,
                    expected="> 0",
                    actual=total,
                    message=f"llms.txt reports {total} records",
                )
            )

        if self._should_check_companion(
            LLMS_PATH, "llms.txt", FEED_JSON_PATH, "credentials.feed.json"
        ):
            required_refs = (
                "credentials.jsonld",
                "credentials.feed.json",
                "credentials.ndjson",
            )
            missing_refs = [ref for ref in required_refs if ref not in content]
            self.add_result(
                ValidationResult(
                    check_name="llms_txt_structured_feeds_referenced",
                    platform=None,
                    passed=len(missing_refs) == 0,
                    expected=list(required_refs),
                    actual="all present" if not missing_refs else missing_refs,
                    message=(
                        "llms.txt references all structured feeds"
                        if not missing_refs
                        else f"llms.txt missing structured feed references: {missing_refs}"
                    ),
                    severity="error" if not self.warn_mode else "warning",
                )
            )

    def validate_llms_full(self) -> None:
        """Validate llms-full.txt contains all platforms."""
        logger.info("[SEARCH] Validating llms-full.txt...")

        content = self._read_file_safe(LLMS_FULL_PATH)
        if not content:
            self.add_result(
                ValidationResult(
                    check_name="llms_full_exists",
                    platform=None,
                    passed=False,
                    expected="file exists",
                    actual="missing",
                    message="llms-full.txt missing",
                )
            )
            return

        # Check each platform's complete archive is included
        for platform_key, config in PLATFORMS.items():
            counts = self.platform_data.setdefault(
                platform_key, PlatformCounts(platform=platform_key)
            )
            complete_file = config["complete_file"]

            # Check if the complete file is referenced in llms-full.txt
            included = (
                complete_file in content or f"archives/{complete_file}" in content
            )

            # Also count records if we can find them
            # llms-full.txt embeds the full content, so we can count table rows
            # But for simplicity, just check inclusion
            counts.llms_full_count = 1 if included else 0

            self.add_result(
                ValidationResult(
                    check_name="llms_full_includes_platform",
                    platform=platform_key,
                    passed=included,
                    expected="included",
                    actual="included" if included else "missing",
                    message=f"llms-full.txt {'includes' if included else 'MISSING'} {complete_file}",
                )
            )

        if self._should_check_companion(
            LLMS_FULL_PATH, "llms-full.txt", FEED_JSON_PATH, "credentials.feed.json"
        ):
            required_refs = (
                "credentials.jsonld",
                "credentials.feed.json",
                "credentials.ndjson",
            )
            missing_refs = [ref for ref in required_refs if ref not in content]
            self.add_result(
                ValidationResult(
                    check_name="llms_full_structured_feeds_referenced",
                    platform=None,
                    passed=len(missing_refs) == 0,
                    expected=list(required_refs),
                    actual="all present" if not missing_refs else missing_refs,
                    message=(
                        "llms-full.txt references all structured feeds"
                        if not missing_refs
                        else f"llms-full.txt missing structured feed references: {missing_refs}"
                    ),
                    severity="error" if not self.warn_mode else "warning",
                )
            )

    def _get_declared_transforms(self, platform_key: str) -> dict[str, tuple[str, str]]:
        """Get declared layer transforms from manifest for a platform.
        Returns mapping of (source_layer -> target_layer) -> transform_type.
        """
        if not self.manifest or platform_key not in self.manifest.platforms:
            return {}
        platform = self.manifest.platforms[platform_key]
        transforms = {}

        # L0 -> L1
        if platform.L1_normalized.transform:
            transforms[("L0_raw", "L1_normalized")] = (
                platform.L1_normalized.transform.type
            )
        elif platform.L1_normalized.transforms:
            for stream, tf in platform.L1_normalized.transforms.items():
                transforms[("L0_raw", f"L1_normalized:{stream}")] = tf.type

        # L1 -> L2
        if platform.L2_published.transform:
            transforms[("L1_normalized", "L2_published")] = (
                platform.L2_published.transform.type
            )
        elif platform.L2_published.transforms:
            for artifact, tf in platform.L2_published.transforms.items():
                transforms[("L1_normalized", f"L2_published:{artifact}")] = tf.type

        # L1 -> L3
        if platform.L3_display.transform:
            transforms[("L1_normalized", "L3_display")] = (
                platform.L3_display.transform.type
            )
        elif platform.L3_display.transforms:
            for artifact, tf in platform.L3_display.transforms.items():
                transforms[("L1_normalized", f"L3_display:{artifact}")] = tf.type

        return transforms

    def _get_artifact_to_layer_mapping(self, platform_key: str) -> dict[str, str]:
        """Map artifact name -> layer name for a platform from manifest."""
        if not self.manifest or platform_key not in self.manifest.platforms:
            return {}
        platform = self.manifest.platforms[platform_key]
        mapping = {}
        for layer_name in ("L2_published", "L3_display"):
            layer_def = getattr(platform, layer_name)
            for artifact in layer_def.artifacts:
                mapping[artifact] = layer_name
        return mapping

    def _get_layer_to_artifacts_mapping(
        self, platform_key: str
    ) -> dict[str, list[str]]:
        """Map layer name -> list of artifacts for a platform from manifest."""
        if not self.manifest or platform_key not in self.manifest.platforms:
            return {}
        platform = self.manifest.platforms[platform_key]
        mapping = {}
        for layer_name in ("L2_published", "L3_display"):
            layer_def = getattr(platform, layer_name)
            if layer_def.artifacts:
                mapping[layer_name] = layer_def.artifacts
        return mapping

    def _get_source_layer_for_artifact(
        self, platform_key: str, artifact: str
    ) -> str | None:
        """Get the source layer that produces a given artifact for a platform."""
        if not self.manifest or platform_key not in self.manifest.platforms:
            return None
        platform = self.manifest.platforms[platform_key]

        # Check L2_published
        if artifact in platform.L2_published.artifacts:
            return "L2_published"

        # Check L3_display
        if artifact in platform.L3_display.artifacts:
            return "L3_display"

        return None

    def _artifacts_for_layer(self, platform_key: str, layer: str) -> list[str]:
        """Get list of artifacts for a given platform and layer."""
        manifest = self.layer_manifest
        if not manifest:
            return []

        platform = manifest.platforms.get(platform_key)
        if not platform:
            return []

        layer_obj = getattr(platform, layer, None)
        if not layer_obj:
            return []

        return list(layer_obj.artifacts.keys())

    def _counts_for_layer(self, platform_key: str, layer: str) -> int:
        """Get record count for a specific layer from platform_data."""
        counts = self.platform_data.get(platform_key)
        if not counts:
            return 0

        # Map layer names to PlatformCounts attributes
        layer_map = {
            "L0_raw": "source_records",
            "L1_normalized": "l1_normalized_records",
            "L2_published": "archive_complete_records",
            "L3_display": "readme_count",
        }
        attr = layer_map.get(layer)
        return getattr(counts, attr, 0) if attr else 0

    def validate_cross_artifact_consistency(self) -> None:
        """Cross-compare counts across all artifacts using declared layer transforms."""
        logger.info("[SEARCH] Validating cross-artifact consistency...")

        # Map comparison source names to actual PlatformCounts attributes
        attr_map = {
            "source": "source_records",
            "archive_complete": "archive_complete_records",
            "index": "index_total",
            "readme": "readme_count",
            "jsonld": "jsonld_count",
            "llms_txt": "llms_txt_count",
            # "llms_full": "llms_full_count",  # Boolean, not a count
        }

        for platform_key, config in PLATFORMS.items():
            counts = self.platform_data.get(platform_key)
            if not counts:
                continue

            # Get declared transforms from manifest
            declared = self._get_declared_transforms(platform_key)

            # Build dynamic attr_map based on manifest artifacts
            attr_map = self._build_attr_map(platform_key)

            # Build comparisons based on manifest - only compare artifacts with SAME transform
            comparisons = []

            # Check L2_published artifacts: only compare those using the same transform
            l2_transforms = {}
            for (src, tgt), ttype in declared.items():
                tgt_base = tgt.split(":")[0]
                tgt_artifact = tgt.split(":")[1] if ":" in tgt else None
                if tgt_base == "L2_published" and tgt_artifact:
                    l2_transforms[tgt_artifact] = ttype

            # Group artifacts by transform type
            l2_by_transform = {}
            for artifact, ttype in l2_transforms.items():
                if ttype not in l2_by_transform:
                    l2_by_transform[ttype] = []
                l2_by_transform[ttype].append(artifact)

            # Only add comparisons for artifacts with SAME transform
            for ttype, artifacts in l2_by_transform.items():
                if len(artifacts) >= 2:
                    for i, art1 in enumerate(artifacts):
                        for art2 in artifacts[i + 1 :]:
                            comparisons.append(
                                (
                                    art1,
                                    art2,
                                    0,
                                    f"{art1} vs {art2} (L2_published, {ttype})",
                                )
                            )

            # Check L3_display artifacts
            l3_transforms = {}
            for (src, tgt), ttype in declared.items():
                tgt_base = tgt.split(":")[0]
                tgt_artifact = tgt.split(":")[1] if ":" in tgt else None
                if tgt_base == "L3_display" and tgt_artifact:
                    l3_transforms[tgt_artifact] = ttype

            l3_by_transform = {}
            for artifact, ttype in l3_transforms.items():
                if ttype not in l3_by_transform:
                    l3_by_transform[ttype] = []
                l3_by_transform[ttype].append(artifact)

            for ttype, artifacts in l3_by_transform.items():
                if len(artifacts) >= 2:
                    for i, art1 in enumerate(artifacts):
                        for art2 in artifacts[i + 1 :]:
                            comparisons.append(
                                (
                                    art1,
                                    art2,
                                    0,
                                    f"{art1} vs {art2} (L3_display, {ttype})",
                                )
                            )

            # If no specific artifact transforms found, fall back to layer-wide transforms
            if not comparisons:
                # Check for layer-wide transforms
                l2_layer_transform = declared.get(("L1_normalized", "L2_published"))
                l3_layer_transform = declared.get(("L1_normalized", "L3_display"))

                if l2_layer_transform:
                    # All L2 artifacts use same layer-wide transform
                    l2_artifacts = self._artifacts_for_layer(
                        platform_key, "L2_published"
                    )
                    if len(l2_artifacts) >= 2:
                        for i, art1 in enumerate(l2_artifacts):
                            for art2 in l2_artifacts[i + 1 :]:
                                comparisons.append(
                                    (
                                        art1,
                                        art2,
                                        0,
                                        f"{art1} vs {art2} (L2_published, {l2_layer_transform})",
                                    )
                                )

                if l3_layer_transform:
                    l3_artifacts = self._artifacts_for_layer(platform_key, "L3_display")
                    if len(l3_artifacts) >= 2:
                        for i, art1 in enumerate(l3_artifacts):
                            for art2 in l3_artifacts[i + 1 :]:
                                comparisons.append(
                                    (
                                        art1,
                                        art2,
                                        0,
                                        f"{art1} vs {art2} (L3_display, {l3_layer_transform})",
                                    )
                                )

            # If no declared transforms, fall back to layer-based comparisons using manifest
            if not comparisons:
                # Use manifest artifact lists for L2 and L3 to build comparisons
                l2_artifacts = self._artifacts_for_layer(platform_key, "L2_published")
                l3_artifacts = self._artifacts_for_layer(platform_key, "L3_display")

                # Compare all L2 artifacts against each other (expect 1:1 match within same layer)
                if len(l2_artifacts) >= 2:
                    for i, art1 in enumerate(l2_artifacts):
                        for art2 in l2_artifacts[i + 1 :]:
                            comparisons.append(
                                (
                                    art1,
                                    art2,
                                    0,
                                    f"{art1} vs {art2} (L2_published, 1:1_pass_through)",
                                )
                            )

                # Compare all L3 artifacts against each other
                if len(l3_artifacts) >= 2:
                    for i, art1 in enumerate(l3_artifacts):
                        for art2 in l3_artifacts[i + 1 :]:
                            comparisons.append(
                                (
                                    art1,
                                    art2,
                                    0,
                                    f"{art1} vs {art2} (L3_display, 1:1_pass_through)",
                                )
                            )

                # If manifest doesn't provide artifacts, use minimal defaults
                if not comparisons:
                    comparisons = [
                        (
                            "archive_complete",
                            "index",
                            0,
                            "Archive complete vs Index total",
                        ),
                        (
                            "archive_complete",
                            "jsonld",
                            0,
                            "Archive complete vs JSON-LD",
                        ),
                        ("readme", "llms_txt", 0, "README vs llms.txt"),
                    ]

            for source1, source2, tolerance_pct, description in comparisons:
                attr1 = attr_map.get(source1)
                attr2 = attr_map.get(source2)

                if not attr1 or not attr2:
                    continue

                val1 = getattr(counts, attr1, 0)
                val2 = getattr(counts, attr2, 0)

                if val1 <= 0 or val2 <= 0:
                    self.add_result(
                        ValidationResult(
                            check_name=f"count_consistency_{source1}_vs_{source2}",
                            platform=platform_key,
                            passed=True,
                            message=f"{description}: Skipped (one source has 0 or missing data: {source1}={val1}, {source2}={val2})",
                            severity="warning",
                        )
                    )
                    continue

                if tolerance_pct == 0:
                    passed = val1 == val2
                else:
                    diff_pct = abs(val1 - val2) / max(val1, val2) * 100
                    passed = diff_pct <= tolerance_pct

                severity = (
                    "error"
                    if not passed and not self.warn_mode
                    else ("warning" if not passed else "error")
                )
                self.add_result(
                    ValidationResult(
                        check_name=f"count_consistency_{source1}_vs_{source2}",
                        platform=platform_key,
                        passed=passed,
                        expected=f"{val2} (+/-{tolerance_pct}%)"
                        if tolerance_pct > 0
                        else val2,
                        actual=val1,
                        message=f"{description}: {source1}={val1} vs {source2}={val2} {'[OK]' if passed else '[FAIL] MISMATCH'}",
                        severity=severity,
                    )
                )

            # Declared transformation verification
            for (src_layer, tgt_layer), transform_type in declared.items():
                src_count = self._counts_for_layer(platform_key, src_layer)
                tgt_count = self._counts_for_layer(
                    platform_key, tgt_layer.split(":")[0]
                )

                if src_count > 0 and tgt_count > 0:
                    # Verify transform expectations
                    expected_equal = transform_type in (
                        "1:1_pass_through",
                        "combine_streams",
                        "split_streams",
                    )
                    passed = (
                        (src_count == tgt_count) if expected_equal else True
                    )  # Other transforms may change count

                    self.add_result(
                        ValidationResult(
                            check_name=f"declared_transform_{src_layer}_to_{tgt_layer}",
                            platform=platform_key,
                            passed=passed,
                            expected=f"{src_count} (transform: {transform_type})",
                            actual=tgt_count,
                            message=f"Declared transform {src_layer} -> {tgt_layer} ({transform_type}): {src_count} -> {tgt_count} {'[OK]' if passed else '[FAIL] MISMATCH'}",
                            severity="error"
                            if not passed and not self.warn_mode
                            else ("warning" if not passed else "error"),
                        )
                    )

            # Undeclared discrepancy detection
            # Compare all artifact pairs and flag any not explained by manifest
            artifact_sources = {
                "archive_complete": "archive_complete_records",
                "index": "index_total",
                "jsonld": "jsonld_count",
                "readme": "readme_count",
                "llms_txt": "llms_txt_count",
            }

            # Get artifact -> layer mapping from manifest
            artifact_to_layer = self._get_artifact_to_layer_mapping(platform_key)

            # Check each pair
            artifact_names = list(artifact_sources.keys())
            for i, art1 in enumerate(artifact_names):
                for art2 in artifact_names[i + 1 :]:
                    # Get source layers for both artifacts
                    layer1 = artifact_to_layer.get(art1)
                    layer2 = artifact_to_layer.get(art2)

                    if not layer1 or not layer2:
                        # If we can't determine layers from manifest, skip (fallback to legacy)
                        continue

                    # Check if this discrepancy is explained by manifest
                    explained = False

                    if layer1 == layer2:
                        # Same layer: check if they use the same transform
                        # Get transforms for this layer
                        transforms_for_layer = {}
                        for (src, tgt), ttype in declared.items():
                            tgt_base = tgt.split(":")[0]
                            if tgt_base == layer1:
                                # This transform produces layer1 artifacts
                                # Check which specific artifact it produces
                                tgt_artifact = tgt.split(":")[1] if ":" in tgt else None
                                if tgt_artifact:
                                    transforms_for_layer[tgt_artifact] = ttype

                        ttype1 = transforms_for_layer.get(art1)
                        ttype2 = transforms_for_layer.get(art2)

                        if ttype1 and ttype2 and ttype1 == ttype2:
                            # Same layer, same transform -> should match
                            explained = True
                        elif ttype1 and ttype2:
                            # Same layer, different transforms (e.g., combine_streams vs split_streams)
                            # This is expected to differ - explained by manifest
                            explained = True
                        elif not ttype1 and not ttype2:
                            # No specific transforms declared for these artifacts in this layer
                            # Default to 1:1_pass_through expectation
                            pass  # Not explained, will be checked
                    else:
                        # Different layers: check if the discrepancy is explained by manifest
                        # Get source layers for both artifacts' layers
                        if (
                            not self.manifest
                            or platform_key not in self.manifest.platforms
                        ):
                            pass
                        else:
                            platform = self.manifest.platforms[platform_key]

                            # Get the source_layer for each layer
                            layer1_def = getattr(platform, layer1, None)
                            layer2_def = getattr(platform, layer2, None)

                            source_layer1 = (
                                layer1_def.source_layer if layer1_def else None
                            )
                            source_layer2 = (
                                layer2_def.source_layer if layer2_def else None
                            )

                            # If both layers come from different source layers, discrepancy is explained
                            if (
                                source_layer1
                                and source_layer2
                                and source_layer1 != source_layer2
                            ):
                                explained = True
                            # Or if they come from same source layer but have declared transforms
                            elif (
                                source_layer1
                                and source_layer2
                                and source_layer1 == source_layer2
                            ):
                                # Check if both layers have declared transforms from the shared source layer
                                # (either artifact-specific or layer-wide)
                                layer1_has_transform = False
                                layer2_has_transform = False

                                for (src, tgt), ttype in declared.items():
                                    src_base = src.split(":")[0]
                                    if src_base == source_layer1:
                                        tgt_base = tgt.split(":")[0]
                                        if tgt_base == layer1:
                                            layer1_has_transform = True
                                        if tgt_base == layer2:
                                            layer2_has_transform = True

                                # If both layers have declared transforms from same source - explained
                                if layer1_has_transform and layer2_has_transform:
                                    explained = True

                    if not explained:
                        val1 = getattr(counts, artifact_sources[art1], 0)
                        val2 = getattr(counts, artifact_sources[art2], 0)
                        if val1 > 0 and val2 > 0 and val1 != val2:
                            self.add_result(
                                ValidationResult(
                                    check_name=f"undeclared_discrepancy_{art1}_vs_{art2}",
                                    platform=platform_key,
                                    passed=False,
                                    expected=val2,
                                    actual=val1,
                                    message=f"Undeclared discrepancy: {art1}={val1} vs {art2}={val2} (not explained by manifest)",
                                    severity="error"
                                    if not self.warn_mode
                                    else "warning",
                                )
                            )

            # llms-full inclusion check
            if counts.llms_full_count > 0:
                self.add_result(
                    ValidationResult(
                        check_name="llms_full_includes_platform",
                        platform=platform_key,
                        passed=True,
                        expected="included",
                        actual="included",
                        message=f"llms-full.txt includes {config['complete_file']}",
                    )
                )
            else:
                self.add_result(
                    ValidationResult(
                        check_name="llms_full_includes_platform",
                        platform=platform_key,
                        passed=False,
                        expected="included",
                        actual="missing",
                        message=f"llms-full.txt MISSING {config['complete_file']}",
                    )
                )

            # Retirement consistency
            if counts.retired_in_archive > 0 and counts.retired_in_jsonld > 0:
                passed = counts.retired_in_archive == counts.retired_in_jsonld
                self.add_result(
                    ValidationResult(
                        check_name="retired_consistency_archive_vs_jsonld",
                        platform=platform_key,
                        passed=passed,
                        expected=counts.retired_in_jsonld,
                        actual=counts.retired_in_archive,
                        message=f"Retired count: archive={counts.retired_in_archive} vs jsonld={counts.retired_in_jsonld} {'[OK]' if passed else '[FAIL] MISMATCH'}",
                        severity="warning",
                    )
                )
            elif counts.retired_in_archive > 0 or counts.retired_in_jsonld > 0:
                self.add_result(
                    ValidationResult(
                        check_name="retired_consistency_archive_vs_jsonld",
                        platform=platform_key,
                        passed=True,
                        message=f"Retired count: Only one source has data (archive={counts.retired_in_archive}, jsonld={counts.retired_in_jsonld})",
                        severity="warning",
                    )
                )

    def _artifacts_for_layer(self, platform_key: str, layer: str) -> list[str]:
        """Get artifact names that consume a given layer for a platform."""
        if not self.manifest or platform_key not in self.manifest.platforms:
            return []
        platform = self.manifest.platforms[platform_key]
        layer_def = getattr(platform, layer, None)
        if layer_def:
            return layer_def.artifacts
        return []

    def _build_attr_map(self, platform_key: str) -> dict[str, str]:
        """Build dynamic attribute mapping for artifacts based on manifest."""
        base_map = {
            "source": "source_records",
            "archive_complete": "archive_complete_records",
            "index": "index_total",
            "readme": "readme_count",
            "jsonld": "jsonld_count",
            "llms_txt": "llms_txt_count",
        }

        # Add manifest-specific artifacts
        if self.manifest and platform_key in self.manifest.platforms:
            platform = self.manifest.platforms[platform_key]

            # L1_normalized artifacts
            if hasattr(platform, "L1_normalized") and platform.L1_normalized:
                for artifact in platform.L1_normalized.artifacts:
                    if artifact not in base_map:
                        # These map to l1_normalized_records for now
                        base_map[artifact] = "l1_normalized_records"

            # L2_published artifacts
            if hasattr(platform, "L2_published") and platform.L2_published:
                for artifact in platform.L2_published.artifacts:
                    if artifact not in base_map:
                        # These map to archive_complete_records or index_total depending on type
                        if "archive" in artifact:
                            base_map[artifact] = "archive_complete_records"
                        elif "index" in artifact:
                            base_map[artifact] = "index_total"
                        elif "jsonld" in artifact:
                            base_map[artifact] = "jsonld_count"
                        else:
                            base_map[artifact] = "archive_complete_records"

            # L3_display artifacts
            if hasattr(platform, "L3_display") and platform.L3_display:
                for artifact in platform.L3_display.artifacts:
                    if artifact not in base_map:
                        if "readme" in artifact:
                            base_map[artifact] = "readme_count"
                        elif "llms_txt" in artifact:
                            base_map[artifact] = "llms_txt_count"
                        else:
                            base_map[artifact] = "readme_count"

        return base_map

    def validate_platform_coverage(self) -> None:
        """Ensure all platforms appear in all generated artifacts."""
        logger.info("[SEARCH] Validating platform coverage across artifacts...")

        # For file-based artifacts, check filenames
        file_artifacts = {
            "archive_complete": [
                f for f in glob.glob(os.path.join(ARCHIVE_DIR, "*-complete.md"))
            ],
            "index": [f for f in glob.glob(os.path.join(ARCHIVE_DIR, "*-index.md"))],
        }

        # For content-based artifacts, check content
        content_artifacts = {
            "jsonld": JSONLD_PATH,
            "llms_txt": LLMS_PATH,
            "llms_full": LLMS_FULL_PATH,
        }

        expected_platforms = set(PLATFORMS.keys())

        # Check file-based artifacts
        for artifact_name, files in file_artifacts.items():
            found_platforms = set()
            for f in files:
                basename = os.path.basename(f)
                for platform_key in expected_platforms:
                    if platform_key in basename:
                        found_platforms.add(platform_key)

            missing = expected_platforms - found_platforms

            self.add_result(
                ValidationResult(
                    check_name=f"platform_coverage_{artifact_name}",
                    platform=None,
                    passed=len(missing) == 0,
                    expected=sorted(expected_platforms),
                    actual=sorted(found_platforms),
                    message=f"{artifact_name} covers {len(found_platforms)}/{len(expected_platforms)} platforms"
                    + (f" - MISSING: {', '.join(sorted(missing))}" if missing else ""),
                )
            )

        # Check content-based artifacts
        for artifact_name, filepath in content_artifacts.items():
            if not os.path.exists(filepath):
                self.add_result(
                    ValidationResult(
                        check_name=f"platform_coverage_{artifact_name}",
                        platform=None,
                        passed=False,
                        expected=f"{len(expected_platforms)} platforms",
                        actual=0,
                        message=f"{artifact_name} file missing",
                    )
                )
                continue

            content = self._read_file_safe(filepath)
            if not content:
                self.add_result(
                    ValidationResult(
                        check_name=f"platform_coverage_{artifact_name}",
                        platform=None,
                        passed=False,
                        expected=f"{len(expected_platforms)} platforms",
                        actual=0,
                        message=f"{artifact_name} file empty or unreadable",
                    )
                )
                continue

            # Check for platform mentions in content
            found_platforms = set()
            platform_indicators = {
                "microsoft-learn": ["microsoft-learn", "Microsoft Learn", "Microsoft"],
                "google-skills": [
                    "google-skills",
                    "Google Cloud Skills",
                    "Google Skills",
                    "Google Cloud",
                    "Google Cloud Security",
                ],
                "aws-skills": [
                    "aws-skills",
                    "AWS Skill",
                    "AWS Skills",
                    "Amazon Web Services",
                    "Amazon Web Services (AWS)",
                    "Amazon Web Services Training and Certification",
                ],
                "credly": [
                    "credly",
                    "Credly",
                    "Acronis",
                    "AttackIQ",
                    "Isovalent",
                    "Celonis",
                    "Datadog",
                    "Dremio",
                    "IBM",
                    "Intel",
                    "MongoDB",
                    "NVIDIA",
                    "OPSWAT",
                    "Okta",
                    "Oracle",
                    "Pendo",
                    "SAP",
                    "SAS",
                    "The Linux Foundation",
                    "ZEDEDA",
                    "Zendesk",
                ],
                "linkedin-certifications": [
                    "linkedin-certifications",
                    "LinkedIn",
                    "Linkedin",
                ],
                "google-developer": ["google-developer", "Google Developer"],
            }

            for platform_key, indicators in platform_indicators.items():
                for indicator in indicators:
                    if indicator in content:
                        found_platforms.add(platform_key)
                        break

            missing = expected_platforms - found_platforms

            self.add_result(
                ValidationResult(
                    check_name=f"platform_coverage_{artifact_name}",
                    platform=None,
                    passed=len(missing) == 0,
                    expected=sorted(expected_platforms),
                    actual=sorted(found_platforms),
                    message=f"{artifact_name} covers {len(found_platforms)}/{len(expected_platforms)} platforms"
                    + (f" - MISSING: {', '.join(sorted(missing))}" if missing else ""),
                )
            )

    def validate_latest_record_ordering(self) -> None:
        """Validate latest record dates are consistent and reasonable."""
        logger.info("[SEARCH] Validating latest record ordering...")

        for platform_key in PLATFORMS:
            counts = self.platform_data.get(platform_key)
            if not counts:
                continue

            dates = {
                "source": counts.latest_record_date_source,
                "archive": counts.latest_record_date_archive,
                "jsonld": counts.latest_record_date_jsonld,
            }

            non_none = {k: v for k, v in dates.items() if v}
            if len(non_none) < 2:
                continue

            # Parse dates (normalize naive vs timezone-aware ISO dates to UTC)
            parsed = {}
            for k, v in non_none.items():
                dt = _parse_comparable_dt(v)
                if dt is not None:
                    parsed[k] = dt

            if len(parsed) < 2:
                continue

            # Check if dates are within reasonable range (e.g., within 30 days)
            date_values = list(parsed.values())
            max_date = max(date_values)
            min_date = min(date_values)
            diff_days = (max_date - min_date).days

            passed = diff_days <= 30
            self.add_result(
                ValidationResult(
                    check_name="latest_record_date_consistency",
                    platform=platform_key,
                    passed=passed,
                    expected="within 30 days",
                    actual=f"{diff_days} days",
                    message=f"Latest record dates span {diff_days} days across artifacts ({min_date.date()} to {max_date.date()})",
                    severity="warning",
                )
            )

    @staticmethod
    def _scan_record_text_hygiene(
        records: list[dict[str, Any]],
    ) -> tuple[int, dict[str, int], list[str]]:
        """Check public text fields on credential objects for disallowed characters."""
        affected_records = 0
        codepoints: dict[str, int] = {}
        samples: list[str] = []

        for rec in records:
            if not isinstance(rec, dict):
                continue
            rec_issues: list[tuple[str, str]] = []
            for field_name, multiline in (
                ("name", False),
                ("title", False),
                ("issuer", False),
                ("description", True),
            ):
                val = rec.get(field_name)
                if isinstance(val, str) and val:
                    for _, cp, _ in find_disallowed_invisible_chars(
                        val, multiline=multiline
                    ):
                        rec_issues.append((field_name, cp))
            skills = rec.get("skills")
            if isinstance(skills, list):
                for skill in skills:
                    if isinstance(skill, str) and skill:
                        for _, cp, _ in find_disallowed_invisible_chars(skill):
                            rec_issues.append(("skills", cp))

            if rec_issues:
                affected_records += 1
                for _, cp in rec_issues:
                    codepoints[cp] = codepoints.get(cp, 0) + 1
                if len(samples) < 5:
                    rec_id = rec.get("id") or rec.get("identifier") or "?"
                    fields = sorted({f for f, _ in rec_issues})
                    samples.append(f"{rec_id} ({','.join(fields)})")

        return affected_records, codepoints, samples

    def validate_public_text_hygiene(self) -> None:
        """Fail validation if published artifacts contain disallowed invisible chars."""
        severity = "error" if (self.strict and not self.warn_mode) else "warning"

        # Structured artifacts
        json_targets: list[tuple[str, list[dict[str, Any]]]] = []
        ndjson_content = self._read_file_safe("credentials.ndjson")
        if ndjson_content is not None:
            ndjson_records = []
            for line in ndjson_content.splitlines():
                if not line.strip():
                    continue
                try:
                    ndjson_records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            json_targets.append(("credentials.ndjson", ndjson_records))

        jsonld_content = self._read_file_safe("credentials.jsonld")
        if jsonld_content is not None:
            try:
                doc = json.loads(jsonld_content)
                creds = doc.get("hasCredential") or doc.get("@graph") or []
                if isinstance(creds, list):
                    json_targets.append(("credentials.jsonld", creds))
            except json.JSONDecodeError:
                pass

        feed_content = self._read_file_safe("credentials.feed.json")
        if feed_content is not None:
            try:
                doc = json.loads(feed_content)
                creds = doc.get("credentials") or []
                if isinstance(creds, list):
                    json_targets.append(("credentials.feed.json", creds))
            except json.JSONDecodeError:
                pass

        for label, records in json_targets:
            affected, codepoints, samples = self._scan_record_text_hygiene(records)
            if affected == 0:
                self.add_result(
                    ValidationResult(
                        check_name=f"public_text_hygiene_{label}",
                        platform=None,
                        passed=True,
                        message=(
                            f"{label} contains no disallowed invisible/control "
                            "characters in public text fields"
                        ),
                        severity=severity,
                    )
                )
            else:
                top_cps = ", ".join(
                    f"{cp}x{cnt}"
                    for cp, cnt in sorted(
                        codepoints.items(), key=lambda item: item[1], reverse=True
                    )[:5]
                )
                sample_str = ", ".join(samples)
                self.add_result(
                    ValidationResult(
                        check_name=f"public_text_hygiene_{label}",
                        platform=None,
                        passed=False,
                        expected=0,
                        actual=affected,
                        message=(
                            f"{label} has {affected} record(s) with disallowed "
                            f"invisible/control characters ({top_cps}); "
                            f"samples: {sample_str}"
                        ),
                        severity=severity,
                    )
                )

        # Plain-text LLM artifacts
        for txt_label in ("llms.txt", "llms-full.txt"):
            txt_content = self._read_file_safe(txt_label)
            if txt_content is None:
                continue
            issues = find_disallowed_invisible_chars(txt_content, multiline=True)
            if not issues:
                self.add_result(
                    ValidationResult(
                        check_name=f"public_text_hygiene_{txt_label}",
                        platform=None,
                        passed=True,
                        message=(
                            f"{txt_label} contains no disallowed invisible/control "
                            "characters"
                        ),
                        severity=severity,
                    )
                )
            else:
                cp_counts: dict[str, int] = {}
                for _, cp, _ in issues:
                    cp_counts[cp] = cp_counts.get(cp, 0) + 1
                top_cps = ", ".join(
                    f"{cp}x{cnt}"
                    for cp, cnt in sorted(
                        cp_counts.items(), key=lambda item: item[1], reverse=True
                    )[:5]
                )
                self.add_result(
                    ValidationResult(
                        check_name=f"public_text_hygiene_{txt_label}",
                        platform=None,
                        passed=False,
                        expected=0,
                        actual=len(issues),
                        message=(
                            f"{txt_label} contains {len(issues)} disallowed "
                            f"invisible/control character(s) ({top_cps})"
                        ),
                        severity=severity,
                    )
                )

    def run_all(self) -> bool:
        """Run all validation checks."""
        logger.info("=" * 60)
        logger.info("[ANALYZE] Starting Cross-Artifact Semantic Validation")
        logger.info("=" * 60)

        self.validate_source_snapshots()
        self.validate_archive_complete()
        self.validate_index_files()
        self.validate_readme()
        self.validate_jsonld()
        self.validate_llms_txt()
        self.validate_llms_full()
        self.validate_cross_artifact_consistency()
        self.validate_platform_coverage()
        self.validate_latest_record_ordering()
        self.validate_public_text_hygiene()

        # Summary
        logger.info("=" * 60)
        logger.info("[STATS] Validation Summary")
        logger.info("=" * 60)

        passed = sum(1 for r in self.results if r.passed)
        failed = sum(1 for r in self.results if not r.passed and r.severity == "error")
        warnings = sum(
            1 for r in self.results if not r.passed and r.severity == "warning"
        )
        total = len(self.results)

        logger.info(f"Total checks: {total}")
        logger.info(f"Passed: {passed}")
        logger.info(f"Failed (errors): {failed}")
        logger.info(f"Warnings: {warnings}")

        if failed > 0:
            logger.error(
                "[FAIL] VALIDATION FAILED - Cross-artifact inconsistencies detected"
            )
            return False
        elif warnings > 0:
            logger.warning("[WARN] VALIDATION PASSED WITH WARNINGS")
            return True
        else:
            logger.info("[OK] ALL VALIDATIONS PASSED")
            return True

    def generate_report(self, output_path: str = "cross_artifact_report.json") -> None:
        """Generate JSON report of validation results."""
        report = {
            "timestamp": datetime.now(UTC).isoformat(),
            "summary": {
                "total": len(self.results),
                "passed": sum(1 for r in self.results if r.passed),
                "failed": sum(
                    1 for r in self.results if not r.passed and r.severity == "error"
                ),
                "warnings": sum(
                    1 for r in self.results if not r.passed and r.severity == "warning"
                ),
            },
            "platforms": {},
            "results": [r.to_dict() for r in self.results],
        }

        for platform_key, counts in self.platform_data.items():
            report["platforms"][platform_key] = {
                "source_records": counts.source_records,
                "archive_complete_records": counts.archive_complete_records,
                "index_total": counts.index_total,
                "readme_count": counts.readme_count,
                "jsonld_count": counts.jsonld_count,
                "llms_txt_count": counts.llms_txt_count,
                "llms_full_count": counts.llms_full_count,
                "retired_in_source": counts.retired_in_source,
                "retired_in_archive": counts.retired_in_archive,
                "retired_in_jsonld": counts.retired_in_jsonld,
                "latest_record_date_source": counts.latest_record_date_source,
                "latest_record_date_archive": counts.latest_record_date_archive,
                "latest_record_date_jsonld": counts.latest_record_date_jsonld,
            }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)

        logger.info(f"[FILE] Report written to {output_path}")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Cross-artifact semantic validator")
    parser.add_argument(
        "--mode",
        choices=["strict", "warn"],
        default="strict",
        help="Validation mode: strict (fail on errors) or warn (treat errors as warnings)",
    )
    parser.add_argument(
        "--report", default="cross_artifact_report.json", help="Output report path"
    )
    parser.add_argument(
        "--root-dir",
        default=None,
        help="Optional repository/staging directory root to validate inside",
    )

    args = parser.parse_args()
    report_path = args.report
    if args.root_dir:
        report_path = os.path.abspath(report_path)
        os.chdir(args.root_dir)

    validator = CrossArtifactValidator(
        strict=(args.mode == "strict"), warn_mode=(args.mode == "warn")
    )
    success = validator.run_all()
    validator.generate_report(report_path)

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
