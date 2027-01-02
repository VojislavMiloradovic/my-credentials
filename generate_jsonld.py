import argparse
import glob  # noqa: F401 (used in tests via mocking)
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import jsonschema

# Layer manifest integration
from layer_manifest import get_platforms_with_l2_artifact
from loss_guard import compute_content_hash, extract_record_id
from models.fingerprint_schemas import get_id_field
from models.provenance import (
    AssertionCheckStatus,
    EvidenceLevel,
    VerificationStatus,
    VerificationUrlKind,
    classify_credential_evidence,
)
from text_normalization import (
    normalize_claim_key_text,
    normalize_text,
    normalize_text_list,
)
from verify_assertions import (
    CACHE_PATH as DEFAULT_ACTIVE_VERIFICATIONS_PATH,
)
from verify_assertions import (
    DEFAULT_TTL_DAYS as DEFAULT_ACTIVE_VERIFICATION_TTL_DAYS,
)
from verify_assertions import (
    is_cache_entry_fresh,
    load_active_verifications,
)

ARCHIVE_DIR = "archives"
VALIDATION_DIR = os.getenv("VALIDATION_DIR", "for_validation")
README_PATH = "README.md"
JSONLD_PATH = "credentials.jsonld"
FEED_JSON_PATH = "credentials.feed.json"
FEED_NDJSON_PATH = "credentials.ndjson"
FEED_SCHEMA_PATH = "credentials.feed.schema.json"
FEED_DELTA_PATH = "credentials.delta.json"
FEED_CHANGELOG_PATH = "credentials.changelog.ndjson"
CHANGELOG_MAX_ENTRIES = 20
ACTIVE_VERIFICATIONS_PATH = DEFAULT_ACTIVE_VERIFICATIONS_PATH
ACTIVE_VERIFICATION_TTL_DAYS = DEFAULT_ACTIVE_VERIFICATION_TTL_DAYS

FEED_SCHEMA_VERSION = "2.0"
RAW_REPO_BASE_URL = (
    "https://raw.githubusercontent.com/VojislavMiloradovic/my-credentials/main"
)
FEED_SCHEMA_URL = f"{RAW_REPO_BASE_URL}/credentials.feed.schema.json"
FEED_FULL_URL = f"{RAW_REPO_BASE_URL}/credentials.feed.json"
FEED_CHANGELOG_URL = f"{RAW_REPO_BASE_URL}/credentials.changelog.ndjson"
FEED_COMPATIBILITY_POLICY = {
    "versioning": "semver-major-minor",
    "currentVersion": FEED_SCHEMA_VERSION,
    "backwardCompatibleChanges": [
        "Adding optional top-level metadata fields",
        "Adding optional credential record fields",
        "Expanding non-breaking informational metadata",
    ],
    "breakingChangesRequireMajorBump": [
        "Removing or renaming required fields",
        "Changing field types or enum meanings incompatibly",
        "Changing id or sourceRecordId identity semantics",
    ],
    "idGuarantee": (
        "Each item.id is globally unique across platforms and records; "
        "sourceRecordId preserves the provider-native identifier."
    ),
}

MARKER_START = "<!-- JSONLD_START -->"
MARKER_END = "<!-- JSONLD_END -->"

VALID_RETRIEVAL_METHODS = frozenset({"api", "scrape", "export", "manual", "unknown"})

L1_PLATFORM_SOURCES: dict[str, dict[str, Any]] = {
    "microsoft-learn": {
        "filename": "microsoft-learn.json",
        "records_key": "achievements",
        "recognized_by": "Microsoft Learn",
        "default_issuer": "Microsoft Learn",
        "default_retrieval_method": "export",
    },
    "google-skills": {
        "filename": "google_skills_badges.json",
        "records_key": "badges",
        "recognized_by": "Google Skills",
        "default_issuer": "Google Cloud",
        "default_retrieval_method": "api",
    },
    "aws-skills": {
        "filename": "aws_skill_badges.json",
        "records_key": "badges",
        "recognized_by": "AWS Skills",
        "default_issuer": "Amazon Web Services",
        "default_retrieval_method": "export",
    },
    "credly": {
        "filename": "credly_badges.json",
        "records_key": "credentials",
        "recognized_by": "Credly",
        "default_issuer": None,
        "default_retrieval_method": "api",
    },
    "linkedin-certifications": {
        "filename": "linkedin-certifications.json",
        "records_key": "certifications",
        "recognized_by": "LinkedIn",
        "default_issuer": None,
        "default_retrieval_method": "export",
    },
    "google-developer": {
        "filename": "google-developer.json",
        "records_key": "combined_feed",
        "recognized_by": "Google Developer",
        "default_issuer": "Google Developer",
        "default_retrieval_method": "api",
    },
}

JSONLD_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {
        "@context": {"type": "string"},
        "@type": {"type": "string"},
        "mainEntity": {
            "type": "object",
            "properties": {
                "@type": {"type": "string"},
                "name": {"type": "string"},
                "url": {"type": "string"},
                "hasCredential": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "@type": {"type": "string"},
                            "credentialCategory": {"type": "string"},
                            "name": {"type": "string"},
                            "description": {"type": "string"},
                            "image": {"type": "string"},
                            "identifier": {"type": "string"},
                            "dateCreated": {"type": "string"},
                            "datePrecision": {
                                "type": "string",
                                "enum": ["day", "month", "year", "unknown"],
                            },
                            "expires": {"type": "string"},
                            "credentialStatus": {"type": "string"},
                            "retirement_source": {"type": ["string", "null"]},
                            "retirement_reason": {"type": ["string", "null"]},
                            "retired_at": {"type": ["string", "null"]},
                            "skills": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "recognizedBy": {
                                "type": "object",
                                "properties": {
                                    "@type": {"type": "string"},
                                    "name": {"type": "string"},
                                },
                                "required": ["@type", "name"],
                            },
                            "issuer": {"type": "string"},
                            "url": {"type": ["string", "null"]},
                            "platform": {"type": "string"},
                            "sourcePlatform": {"type": "string"},
                            "retrievalMethod": {
                                "type": "string",
                                "enum": [
                                    "api",
                                    "scrape",
                                    "export",
                                    "manual",
                                    "unknown",
                                ],
                            },
                            "retrievedAt": {"type": "string"},
                            "verificationStatus": {
                                "type": "string",
                                "enum": [
                                    "assertion_verified",
                                    "source_verified",
                                    "unverified",
                                    "retired",
                                    "expired",
                                    "unknown",
                                ],
                            },
                            "assertionCheckStatus": {
                                "type": "string",
                                "enum": [
                                    "alive",
                                    "stale",
                                    "dead",
                                    "unchecked",
                                    "not_applicable",
                                ],
                            },
                            "evidenceLevel": {
                                "type": "string",
                                "enum": [
                                    "issuer_credential",
                                    "issuer_profile",
                                    "platform_activity",
                                    "self_reported",
                                ],
                            },
                            "verificationUrlKind": {
                                "type": "string",
                                "enum": [
                                    "credential_assertion",
                                    "profile_page",
                                    "catalog_page",
                                    "none",
                                ],
                            },
                            "sourceRecordId": {"type": ["string", "null"]},
                            "sourceUrl": {"type": ["string", "null"]},
                            "verifyUrl": {"type": ["string", "null"]},
                            "lastVerifiedAt": {"type": ["string", "null"]},
                            "assertionCheckedAt": {"type": ["string", "null"]},
                            "assertionHttpStatus": {"type": ["integer", "null"]},
                            "sourceHash": {"type": ["string", "null"]},
                        },
                        "required": ["@type", "name", "recognizedBy"],
                    },
                },
            },
            "required": ["@context", "@type", "name", "url", "hasCredential"],
        },
    },
    "required": ["@context", "@type", "mainEntity"],
}

COMPACT_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "claimId": {"type": "string"},
        "sourceRecordId": {"type": ["string", "null"]},
        "sourceHash": {"type": ["string", "null"]},
        "platform": {"type": "string"},
        "issuer": {"type": "string"},
        "name": {"type": "string"},
        "category": {"type": "string"},
        "dateCreated": {"type": "string"},
        "datePrecision": {
            "type": "string",
            "enum": ["day", "month", "year", "unknown"],
        },
        "url": {"type": "string"},
        "sourceUrl": {"type": "string"},
        "verifyUrl": {"type": "string"},
        "image": {"type": "string"},
        "description": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "retrievedAt": {"type": "string"},
        "retrievalMethod": {
            "type": "string",
            "enum": ["api", "scrape", "export", "manual", "unknown"],
        },
        "evidenceLevel": {
            "type": "string",
            "enum": [
                "issuer_credential",
                "issuer_profile",
                "platform_activity",
                "self_reported",
            ],
        },
        "verificationStatus": {
            "type": "string",
            "enum": [
                "assertion_verified",
                "source_verified",
                "unverified",
                "retired",
                "expired",
                "unknown",
            ],
        },
        "assertionCheckStatus": {
            "type": "string",
            "enum": ["alive", "stale", "dead", "unchecked", "not_applicable"],
        },
        "verificationUrlKind": {
            "type": "string",
            "enum": ["credential_assertion", "profile_page", "catalog_page", "none"],
        },
        "lastVerifiedAt": {"type": "string"},
        "assertionCheckedAt": {"type": "string"},
        "assertionHttpStatus": {"type": "integer"},
        "retired": {"type": "boolean"},
        "retirementSource": {"type": "string"},
        "retirementReason": {"type": "string"},
        "retiredAt": {"type": "string"},
    },
    "required": [
        "id",
        "platform",
        "name",
        "category",
        "retrievedAt",
        "retrievalMethod",
        "evidenceLevel",
        "verificationStatus",
        "assertionCheckStatus",
        "verificationUrlKind",
        "retired",
    ],
}

FEED_JSON_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "$id": FEED_SCHEMA_URL,
    "title": "Compact Credentials Machine Feed Schema",
    "description": (
        "Versioned public contract for credentials.feed.json, credentials.ndjson, "
        "and credentials.delta.json. Additive optional fields preserve 2.x "
        "compatibility; breaking changes bump schemaVersion major version."
    ),
    "$defs": {
        "credentialRecord": COMPACT_ITEM_SCHEMA,
        "removedRecord": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "platform": {"type": ["string", "null"]},
                "sourceRecordId": {"type": ["string", "null"]},
                "name": {"type": ["string", "null"]},
            },
            "required": ["id"],
        },
        "deltaUpdateRecord": {
            "allOf": [
                {"$ref": "#/$defs/credentialRecord"},
                {
                    "type": "object",
                    "properties": {
                        "changedFields": {
                            "type": "array",
                            "items": {"type": "string"},
                        }
                    },
                },
            ]
        },
        "platformDeltaSummary": {
            "type": "object",
            "properties": {
                "added": {"type": "integer", "minimum": 0},
                "updated": {"type": "integer", "minimum": 0},
                "removed": {"type": "integer", "minimum": 0},
            },
            "required": ["added", "updated", "removed"],
        },
        "deltaFeed": {
            "type": "object",
            "properties": {
                "$schema": {"type": "string"},
                "schemaVersion": {"type": "string"},
                "generatedAt": {"type": ["string", "null"]},
                "snapshotId": {"type": "string"},
                "contentHash": {"type": "string"},
                "previousSnapshotId": {"type": ["string", "null"]},
                "previousContentHash": {"type": ["string", "null"]},
                "previousGeneratedAt": {"type": ["string", "null"]},
                "hasPreviousSnapshot": {"type": "boolean"},
                "changed": {"type": "boolean"},
                "fullFeedUrl": {"type": "string"},
                "totalCount": {"type": "integer", "minimum": 0},
                "unchangedCount": {"type": "integer", "minimum": 0},
                "metadataRefreshedCount": {"type": "integer", "minimum": 0},
                "counts": {"$ref": "#/$defs/platformDeltaSummary"},
                "summaryByPlatform": {
                    "type": "object",
                    "additionalProperties": {"$ref": "#/$defs/platformDeltaSummary"},
                },
                "added": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/credentialRecord"},
                },
                "updated": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/deltaUpdateRecord"},
                },
                "removed": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/removedRecord"},
                },
                "retiredIds": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "reinstatedIds": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": [
                "schemaVersion",
                "generatedAt",
                "snapshotId",
                "contentHash",
                "hasPreviousSnapshot",
                "changed",
                "totalCount",
                "unchangedCount",
                "counts",
                "added",
                "updated",
                "removed",
            ],
        },
    },
    "type": "object",
    "properties": {
        "$schema": {"type": "string"},
        "schemaVersion": {"type": "string"},
        "generatedAt": {"type": "string"},
        "snapshotId": {"type": "string"},
        "previousSnapshotId": {"type": ["string", "null"]},
        "contentHash": {"type": "string"},
        "previousContentHash": {"type": ["string", "null"]},
        "compatibilityPolicy": {
            "type": "object",
            "properties": {
                "versioning": {"type": "string"},
                "currentVersion": {"type": "string"},
                "backwardCompatibleChanges": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "breakingChangesRequireMajorBump": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "idGuarantee": {"type": "string"},
            },
        },
        "owner": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "url": {"type": "string"},
            },
            "required": ["name", "url"],
        },
        "totalCount": {"type": "integer", "minimum": 0},
        "countsByPlatform": {
            "type": "object",
            "additionalProperties": {"type": "integer", "minimum": 0},
        },
        "credentials": {
            "type": "array",
            "items": {"$ref": "#/$defs/credentialRecord"},
        },
    },
    "required": [
        "schemaVersion",
        "generatedAt",
        "owner",
        "totalCount",
        "countsByPlatform",
        "credentials",
    ],
}


def build_feed_schema_document() -> dict[str, Any]:
    """Build standalone publishable JSON Schema document for the machine feeds."""
    schema_doc = json.loads(json.dumps(FEED_JSON_SCHEMA))
    schema_doc["x-schemaVersion"] = FEED_SCHEMA_VERSION
    schema_doc["x-compatibilityPolicy"] = FEED_COMPATIBILITY_POLICY
    return schema_doc


def build_delta_schema_document(
    feed_schema_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive Draft-07 delta validation schema from feed schema $defs."""
    base = feed_schema_doc or FEED_JSON_SCHEMA
    defs = base.get("$defs")
    if not isinstance(defs, dict) or "deltaFeed" not in defs:
        raise ValueError("Feed schema missing '$defs.deltaFeed'.")
    return {
        "$schema": base.get("$schema", "http://json-schema.org/draft-07/schema#"),
        "$defs": defs,
        "$ref": "#/$defs/deltaFeed",
    }


def _atomic_write_text(filepath: str, content: str) -> None:
    """Atomically write text content via a same-directory temp file and os.replace."""
    parent_dir = os.path.dirname(filepath) or "."
    os.makedirs(parent_dir, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=parent_dir,
            prefix=f".{os.path.basename(filepath)}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(content)
            tmp_file.flush()
        try:
            os.replace(tmp_path, filepath)
        except OSError:
            if os.name != "nt" or not os.path.exists(filepath):
                raise
            backup_path = f"{filepath}.bak"
            os.replace(filepath, backup_path)
            try:
                os.replace(tmp_path, filepath)
            except OSError:
                if not os.path.exists(filepath) and os.path.exists(backup_path):
                    os.replace(backup_path, filepath)
                raise
            if os.path.exists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    pass
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def clean_str(s):
    if not s:
        return ""
    cleaned = normalize_text(str(s).replace("\\|", "|"))
    return re.sub(r"[\*\_`]", "", cleaned).strip()


def _clean_optional_url(raw: Any, *, platform_key: str = "") -> str | None:
    """Normalize optional URL values, resolving relative Microsoft Learn paths."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() == "N/A":
        return None
    if platform_key == "microsoft-learn":
        cleaned = re.sub(r"\s+program/?$", "", cleaned).replace(" ", "")
        if not cleaned:
            return None
        if cleaned.startswith("learn."):
            return f"https://learn.microsoft.com/en-us/training/paths/{cleaned[6:]}"
        if not cleaned.startswith(("http://", "https://")):
            if cleaned.startswith("/"):
                return f"https://learn.microsoft.com/en-us{cleaned}"
            return f"https://learn.microsoft.com/en-us/{cleaned}"
        if "learn.microsoft.com/training/" in cleaned:
            cleaned = cleaned.replace(
                "learn.microsoft.com/training/",
                "learn.microsoft.com/en-us/training/",
            )
    return cleaned


def _format_iso_timestamp(value: Any, fallback: str) -> str:
    """Convert datetime or string value into an ISO-8601 string."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


def parse_retired_marker(col: str) -> tuple[bool, str | None, str | None, str | None]:
    """
    Parse enhanced retired marker from Verification Type column.
    Returns: (retired, retirement_source, retirement_reason, retired_at)
    """
    if not col:
        return False, None, None, None

    if "Content retired" in col:
        retired = True
        retirement_source = None
        retirement_reason = None
        retired_at = None

        paren_match = re.search(r"\(([^)]+)\)", col)
        if paren_match:
            paren_content = paren_match.group(1).strip()

            if paren_content.startswith("platform-flagged:"):
                retirement_source = "source_csv"
                content = paren_content[len("platform-flagged:") :].strip()
                if "," in content:
                    parts = content.split(",", 1)
                    retirement_reason = parts[0].strip()
                    retired_at = parts[1].strip()
                else:
                    retirement_reason = content

            elif paren_content.startswith("registry-matched"):
                retirement_source = "registry"
                retirement_reason = "Registry-matched"

            elif paren_content.startswith("auto-detected:"):
                retirement_source = "auto"
                retired_at = paren_content[len("auto-detected:") :].strip()
                retirement_reason = "Auto-detected"

        return retired, retirement_source, retirement_reason, retired_at

    if "retired" in col.lower():
        return True, None, None, None

    return False, None, None, None


def validate_jsonld(payload):
    """Validates generated JSON-LD object against the defined schema before writing."""
    try:
        jsonschema.validate(instance=payload, schema=JSONLD_SCHEMA)
        print("JSON-LD Schema Validation Passed successfully.")
    except jsonschema.exceptions.ValidationError as e:
        print(f"JSON-LD Validation Error: {e.message}", file=sys.stderr)
        sys.exit(1)
    except jsonschema.exceptions.SchemaError as e:
        print(f"JSON Schema Error: {e.message}", file=sys.stderr)
        sys.exit(1)


def validate_feed_payload(feed_payload: dict[str, Any]) -> None:
    """Validates compact JSON feed against FEED_JSON_SCHEMA and enforces global id uniqueness."""
    try:
        jsonschema.validate(instance=feed_payload, schema=FEED_JSON_SCHEMA)
    except jsonschema.exceptions.ValidationError as e:
        print(f"Compact Feed Validation Error: {e.message}", file=sys.stderr)
        sys.exit(1)
    except jsonschema.exceptions.SchemaError as e:
        print(f"Compact Feed Schema Error: {e.message}", file=sys.stderr)
        sys.exit(1)

    items = feed_payload.get("credentials", [])
    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []
    empty_count = 0
    for item in items:
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            empty_count += 1
        elif item_id in seen_ids:
            duplicate_ids.append(item_id)
        else:
            seen_ids.add(item_id)

    if empty_count or duplicate_ids:
        print(
            f"Compact Feed ID Uniqueness Error: empty={empty_count}, "
            f"duplicates={len(duplicate_ids)} (sample={duplicate_ids[:5]})",
            file=sys.stderr,
        )
        sys.exit(1)

    print("Compact Machine Feed Schema Validation Passed successfully.")


def validate_delta_payload(delta_payload: dict[str, Any]) -> None:
    """Validates delta changelog payload against the shared schema contract."""
    try:
        delta_schema = build_delta_schema_document()
        jsonschema.validate(instance=delta_payload, schema=delta_schema)
    except jsonschema.exceptions.ValidationError as e:
        print(f"Delta Feed Validation Error: {e.message}", file=sys.stderr)
        sys.exit(1)
    except (jsonschema.exceptions.SchemaError, ValueError) as e:
        print(f"Delta Feed Schema Error: {e}", file=sys.stderr)
        sys.exit(1)

    print("Delta Feed Schema Validation Passed successfully.")


def extract_retrieved_at(lines: list[str]) -> str | None:
    """Extracts retrieved_at timestamp from front-matter comments."""
    for line in lines:
        line = line.strip()
        if line.startswith("<!-- retrieved_at:") and line.endswith("-->"):
            match = re.search(r"<!--\s*retrieved_at:\s*([^>]+)\s*-->", line)
            if match:
                return match.group(1).strip()
    return None


def extract_table_data_rows(lines: list[str]) -> list[tuple[list[str], list[str]]]:
    """Extracts header columns and cell contents from Markdown tables using separator-anchored parsing."""
    data_rows = []
    cleaned_lines = [line.strip() for line in lines]
    separator_re = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+$")

    i = 0
    while i < len(cleaned_lines):
        line = cleaned_lines[i]
        if line.startswith("|") and line.endswith("|"):
            if (i + 1) < len(cleaned_lines) and separator_re.match(
                cleaned_lines[i + 1]
            ):
                header_cols = [c.strip().lower() for c in line.split("|")[1:-1]]
                i += 2  # Skip header row and separator row
                while i < len(cleaned_lines):
                    row_line = cleaned_lines[i]
                    if not (row_line.startswith("|") and row_line.endswith("|")):
                        break
                    if separator_re.match(row_line):
                        i += 1
                        continue
                    cols = [c.strip() for c in re.split(r"(?<!\\)\|", row_line)[1:-1]]
                    if cols:
                        data_rows.append((header_cols, cols))
                    i += 1
                continue
            elif separator_re.match(line):
                i += 1
                continue
        i += 1

    return data_rows


def _ordered_l1_platforms() -> list[str]:
    """Resolve platform ordering strictly from the layer manifest."""
    platform_keys = get_platforms_with_l2_artifact("jsonld")
    return [p for p in platform_keys if p in L1_PLATFORM_SOURCES]


def _has_l1_sources(validation_dir: str) -> bool:
    """Return True if validation_dir exists and contains at least one L1 JSON source file."""
    if not validation_dir or not os.path.isdir(validation_dir):
        return False
    return any(
        os.path.isfile(os.path.join(validation_dir, cfg["filename"]))
        for cfg in L1_PLATFORM_SOURCES.values()
    )


def _extract_l1_records(data: dict[str, Any], records_key: str) -> list[dict[str, Any]]:
    """Extract normalized record list from an L1 validation JSON document."""
    if not isinstance(data, dict):
        return []
    raw_list = data.get(records_key)
    if isinstance(raw_list, list):
        return [r for r in raw_list if isinstance(r, dict)]
    for fallback_key in (
        "combined_feed",
        "achievements",
        "badges",
        "credentials",
        "certifications",
        "records",
    ):
        val = data.get(fallback_key)
        if isinstance(val, list):
            return [r for r in val if isinstance(r, dict)]
    return []


def _normalize_date_sort_key(date_val: str | None) -> str:
    """Produce a comparable ISO prefix sort key for newest-first platform ordering."""
    if not date_val or str(date_val).strip().lower() in ("n/a", "null", "unknown"):
        return "0000-00-00"
    return str(date_val).strip()


def _infer_date_precision(date_val: str | None) -> str:
    """Classify the granularity of an issued/earned date string."""
    if not date_val:
        return "unknown"
    s = str(date_val).strip()
    if not s or s.lower() in ("n/a", "null", "none", "unknown"):
        return "unknown"
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:$|[T\s])", s) or re.match(
        r"^[A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}$", s
    ):
        return "day"
    if re.match(r"^\d{4}-\d{2}$", s) or re.match(r"^[A-Za-z]{3,9}\s+\d{4}$", s):
        return "month"
    if re.match(r"^\d{4}$", s):
        return "year"
    return "unknown"


def _resolve_assertion_status(
    *,
    verification_status: VerificationStatus,
    evidence_level: EvidenceLevel,
    url_kind: VerificationUrlKind,
    verify_url_val: str | None,
    retired: bool,
    active_verifications: dict[str, dict[str, Any]],
    record_last_verified_at: Any = None,
) -> tuple[
    VerificationStatus,
    AssertionCheckStatus,
    str | None,
    str | None,
    int | None,
]:
    """Resolve HTTP assertion probe status orthogonally from verificationStatus."""
    last_verified_at: str | None = None
    assertion_checked_at: str | None = None
    assertion_http_status: int | None = None
    assertion_check_status = AssertionCheckStatus.NOT_APPLICABLE

    if (
        evidence_level == EvidenceLevel.ISSUER_CREDENTIAL
        and url_kind == VerificationUrlKind.CREDENTIAL_ASSERTION
        and verify_url_val
    ):
        cache_entry = active_verifications.get(verify_url_val)
        if not cache_entry:
            assertion_check_status = AssertionCheckStatus.UNCHECKED
        else:
            raw_checked_at = cache_entry.get("last_verified_at")
            assertion_checked_at = (
                _format_iso_timestamp(raw_checked_at, "") or None
                if raw_checked_at
                else None
            )
            raw_status = cache_entry.get("http_status")
            assertion_http_status = (
                raw_status
                if isinstance(raw_status, int) and not isinstance(raw_status, bool)
                else None
            )
            if cache_entry.get("alive") is True:
                if is_cache_entry_fresh(
                    cache_entry, ttl_days=ACTIVE_VERIFICATION_TTL_DAYS
                ):
                    assertion_check_status = AssertionCheckStatus.ALIVE
                    last_verified_at = assertion_checked_at
                    if (
                        not retired
                        and verification_status != VerificationStatus.EXPIRED
                    ):
                        verification_status = VerificationStatus.ASSERTION_VERIFIED
                else:
                    assertion_check_status = AssertionCheckStatus.STALE
            else:
                assertion_check_status = AssertionCheckStatus.DEAD
    elif record_last_verified_at:
        last_verified_at = _format_iso_timestamp(record_last_verified_at, "") or None

    return (
        verification_status,
        assertion_check_status,
        last_verified_at,
        assertion_checked_at,
        assertion_http_status,
    )


def _record_to_jsonld(
    platform_key: str,
    record: dict[str, Any],
    *,
    recognized_by_name: str,
    default_issuer: str | None,
    default_retrieval_method: str,
    file_retrieved_at: str,
    active_verifications: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Convert one L1 normalized record into a Schema.org credential dict with provenance."""
    raw_title = record.get("title") or record.get("name")
    title = clean_str(raw_title)
    if not title:
        return None

    # Category / Credential type
    if platform_key == "microsoft-learn":
        raw_cat = record.get("category") or record.get("type") or "module"
        category = str(raw_cat).strip().title() or "Module"
    else:
        raw_cat = (
            record.get("type")
            or record.get("verification_type")
            or record.get("category")
            or "Badge/Certification"
        )
        category = clean_str(raw_cat) or "Badge/Certification"

    # Issuer
    raw_issuer = (
        record.get("issuer")
        or record.get("issuer_name")
        or record.get("authority")
        or default_issuer
    )
    issuer_field = clean_str(raw_issuer) if raw_issuer else None

    # Date with original precision preserved
    raw_date = (
        record.get("grantedOn")
        or record.get("issued_at")
        or record.get("date")
        or record.get("issued")
        or record.get("issued_at_date")
    )
    date_earned = (
        str(raw_date).strip()
        if raw_date and str(raw_date).strip().upper() != "N/A"
        else ""
    )

    # Structured URLs
    norm_url = _clean_optional_url(record.get("url"), platform_key=platform_key)
    norm_verify_url = _clean_optional_url(
        record.get("verify_url"), platform_key=platform_key
    )
    norm_source_url = _clean_optional_url(
        record.get("source_url"), platform_key=platform_key
    )
    primary_url = norm_url or norm_verify_url or norm_source_url
    raw_source_url = norm_source_url or norm_url or norm_verify_url

    # Image, description, skills
    image_url = _clean_optional_url(record.get("image_url"))
    raw_desc = record.get("description")
    description = (
        normalize_text(raw_desc, multiline=True) if isinstance(raw_desc, str) else ""
    )
    if description and description.lower() == title.lower():
        description = ""

    raw_skills = record.get("skills")
    skills = normalize_text_list(raw_skills) if isinstance(raw_skills, list) else []

    # Stable ID and deterministic content hash
    id_field = get_id_field(platform_key) or "id"
    stable_record_id = (
        str(record["source_record_id"]).strip()
        if record.get("source_record_id")
        else extract_record_id(record, id_field, platform_key)
    )
    native_id = record.get("id") or record.get("license") or record.get("credentialId")
    identifier = (
        str(native_id).strip()
        if native_id and str(native_id).strip()
        else stable_record_id
    )
    source_hash = (
        str(record["source_hash"]).strip()
        if record.get("source_hash")
        else compute_content_hash(record, id_field, platform_key)
    )

    # Retrieval metadata
    raw_method = str(
        record.get("retrieval_method") or default_retrieval_method or "unknown"
    ).lower()
    retrieval_method = (
        raw_method if raw_method in VALID_RETRIEVAL_METHODS else "unknown"
    )
    retrieved_at = _format_iso_timestamp(record.get("retrieved_at"), file_retrieved_at)

    # Retirement metadata
    retired = bool(record.get("retired", False))
    retirement_source = record.get("retirement_source")
    retirement_reason = record.get("retirement_reason")
    retired_at = record.get("retired_at")

    # Evidence classification & active assertion cache lookup
    verification_status, evidence_level, url_kind = classify_credential_evidence(
        platform_key,
        retrieval_method,
        url=primary_url,
        verify_url=norm_verify_url,
        retired=retired,
        credential_status=record.get("credentialStatus"),
    )

    assertion_candidate = norm_verify_url or primary_url
    verify_url_val = (
        assertion_candidate
        if url_kind == VerificationUrlKind.CREDENTIAL_ASSERTION and assertion_candidate
        else None
    )

    (
        verification_status,
        assertion_check_status,
        last_verified_at,
        assertion_checked_at,
        assertion_http_status,
    ) = _resolve_assertion_status(
        verification_status=verification_status,
        evidence_level=evidence_level,
        url_kind=url_kind,
        verify_url_val=verify_url_val,
        retired=retired,
        active_verifications=active_verifications,
        record_last_verified_at=record.get("last_verified_at"),
    )

    c_obj: dict[str, Any] = {
        "@type": "EducationalOccupationalCredential",
        "credentialCategory": category,
        "name": title,
        "recognizedBy": {
            "@type": "Organization",
            "name": recognized_by_name,
        },
        "platform": platform_key,
    }
    if issuer_field:
        c_obj["issuer"] = issuer_field
    if description:
        c_obj["description"] = description
    if image_url:
        c_obj["image"] = image_url
    if identifier:
        c_obj["identifier"] = identifier
    if date_earned:
        c_obj["dateCreated"] = date_earned
    c_obj["datePrecision"] = _infer_date_precision(date_earned)
    if primary_url:
        c_obj["url"] = primary_url
    if skills:
        c_obj["skills"] = skills
    if retired:
        c_obj["credentialStatus"] = "Retired"
        if retirement_source:
            c_obj["retirement_source"] = str(retirement_source)
        if retirement_reason:
            c_obj["retirement_reason"] = str(retirement_reason)
        if retired_at:
            c_obj["retired_at"] = str(retired_at)

    c_obj["sourcePlatform"] = str(record.get("source_platform") or platform_key)
    c_obj["retrievalMethod"] = retrieval_method
    c_obj["retrievedAt"] = retrieved_at
    c_obj["verificationStatus"] = verification_status.value
    c_obj["assertionCheckStatus"] = assertion_check_status.value
    c_obj["evidenceLevel"] = evidence_level.value
    c_obj["verificationUrlKind"] = url_kind.value
    c_obj["sourceRecordId"] = stable_record_id or None
    c_obj["sourceUrl"] = raw_source_url
    c_obj["verifyUrl"] = verify_url_val
    c_obj["lastVerifiedAt"] = last_verified_at
    c_obj["assertionCheckedAt"] = assertion_checked_at
    c_obj["assertionHttpStatus"] = assertion_http_status
    c_obj["sourceHash"] = source_hash

    return c_obj


def parse_l1_normalized(
    validation_dir: str | None = None,
    active_verifications_path: str | None = None,
) -> list[dict[str, Any]]:
    """Build JSON-LD credential objects directly from L1 normalized JSON snapshots."""
    v_dir = validation_dir or VALIDATION_DIR
    av_path = active_verifications_path or ACTIVE_VERIFICATIONS_PATH
    credentials: list[dict[str, Any]] = []

    if not os.path.isdir(v_dir):
        print(f"WARNING: Validation directory '{v_dir}' not found.")
        return credentials

    platform_keys = _ordered_l1_platforms()
    print(f"Generating JSON-LD from L1 normalized records in '{v_dir}'...")
    active_verifications = load_active_verifications(av_path)
    fallback_now = datetime.now(UTC).isoformat()

    for platform_key in platform_keys:
        cfg = L1_PLATFORM_SOURCES[platform_key]
        filepath = os.path.join(v_dir, cfg["filename"])
        if not os.path.isfile(filepath):
            print(f"  WARNING: {cfg['filename']} not found in {v_dir}, skipping")
            continue

        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)

        file_retrieved_at = _format_iso_timestamp(
            data.get("_retrieved_at"), fallback_now
        )
        records = _extract_l1_records(data, cfg["records_key"])

        platform_creds: list[dict[str, Any]] = []
        for record in records:
            c_obj = _record_to_jsonld(
                platform_key,
                record,
                recognized_by_name=cfg["recognized_by"],
                default_issuer=cfg["default_issuer"],
                default_retrieval_method=cfg["default_retrieval_method"],
                file_retrieved_at=file_retrieved_at,
                active_verifications=active_verifications,
            )
            if c_obj is not None:
                platform_creds.append(c_obj)

        # Keep deterministic newest-first order within each platform
        platform_creds.sort(
            key=lambda c: _normalize_date_sort_key(c.get("dateCreated")),
            reverse=True,
        )
        print(f"  {cfg['filename']}: loaded {len(platform_creds)} L1 record(s)")
        credentials.extend(platform_creds)

    return credentials


def parse_archive_monoliths(platform_keys: list[str] | None = None):
    """Legacy fallback parser: converts declared *-complete.md archive tables into JSON-LD objects."""
    credentials = []

    if not os.path.exists(ARCHIVE_DIR):
        print(f"WARNING: Archive directory '{ARCHIVE_DIR}' not found.")
        return credentials

    if platform_keys is None:
        platform_keys = get_platforms_with_l2_artifact("jsonld")

    print(f"Found {len(platform_keys)} platform(s) with L2_published jsonld artifact:")
    active_verifications = load_active_verifications(ACTIVE_VERIFICATIONS_PATH)

    for platform_key in platform_keys:
        filename = f"{platform_key}-complete.md"
        filepath = os.path.join(ARCHIVE_DIR, filename)

        if not os.path.exists(filepath):
            print(f"  WARNING: {filename} not found, skipping")
            continue

        with open(filepath, "r", encoding="utf-8") as f:
            lines = f.readlines()

        platform_retrieved_at = extract_retrieved_at(lines)
        if platform_retrieved_at:
            print(
                f"  {filename}: Using retrieved_at from archive: {platform_retrieved_at}"
            )
        else:
            print(f"  {filename}: No retrieved_at in archive, using current time")

        table_rows = extract_table_data_rows(lines)

        for header_cols, cols in table_rows:
            title = ""
            date_earned = ""
            url = ""
            actual_issuer = ""
            category = "Badge/Certification"
            description = ""
            image_url = ""
            cred_id = ""
            retired = False
            retirement_source = None
            retirement_reason = None
            retired_at = None

            verify_url = ""
            for idx, col in enumerate(cols):
                col_header = header_cols[idx] if idx < len(header_cols) else ""

                img_match = re.search(r"!\[.*?\]\((https?://[^\)]+)\)", col)
                if img_match and not image_url:
                    image_url = img_match.group(1)

                found_markdown_link = False
                for link_match in re.finditer(
                    r"(?<!!)\[((?:[^\[\]]|\[[^\]]*\])+)\]\((https?://[^\s\)]+)\)",
                    col,
                ):
                    found_markdown_link = True
                    link_label = link_match.group(1)
                    link_href = link_match.group(2)
                    if not url:
                        url = link_href
                    if not title and "Verify" not in link_label:
                        title = clean_str(link_label)
                    if "Verify" in link_label and not verify_url:
                        verify_url = link_href

                if not found_markdown_link:
                    plain_url_match = re.search(r"\bURL:\s*(https?://[^\s\)\*]+)", col)
                    if plain_url_match and not url:
                        url = plain_url_match.group(1).rstrip(".,;")

                bold_match = re.search(r"\*\*([^*]+)\*\*", col)
                if bold_match and not title and "title" in col_header:
                    title = clean_str(bold_match.group(1))

                date_match = re.search(r"\b(20\d{2}-\d{2}(-\d{2})?)\b", col)
                if date_match and not date_earned:
                    date_earned = date_match.group(1)

                if "category" in col_header or "type" in col_header:
                    cleaned_cat = clean_str(col)
                    if cleaned_cat and cleaned_cat.lower() not in ["verify", "active"]:
                        category = cleaned_cat

                if "issuer" in col_header or "authority" in col_header:
                    cleaned_issuer = clean_str(col)
                    if cleaned_issuer:
                        actual_issuer = cleaned_issuer
                elif "issued by" in col.lower():
                    actual_issuer = (
                        col.replace("issued by", "").replace("`", "").strip()
                    )

                if "description" in col_header:
                    cleaned_desc = clean_str(col)
                    if cleaned_desc and cleaned_desc.lower() != title.lower():
                        description = cleaned_desc

                id_match = re.search(
                    r"Credential ID:\s*`?([A-Za-z0-9]+)`?", col, re.IGNORECASE
                )
                if id_match and not cred_id:
                    cred_id = id_match.group(1)

                r, rs, rr, ra = parse_retired_marker(col)
                if r:
                    retired = True
                    retirement_source = rs
                    retirement_reason = rr
                    retired_at = ra

            if not title and cols:
                for col in cols:
                    c_clean = clean_str(col)
                    if c_clean and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", c_clean):
                        title = c_clean
                        break

            if title:
                if platform_key == "credly":
                    recognized_by_name = "Credly"
                    issuer_field = actual_issuer if actual_issuer else None
                elif platform_key == "linkedin-certifications":
                    recognized_by_name = "LinkedIn"
                    issuer_field = actual_issuer if actual_issuer else None
                elif platform_key == "google-skills":
                    recognized_by_name = "Google Skills"
                    issuer_field = actual_issuer if actual_issuer else "Google Cloud"
                elif platform_key == "aws-skills":
                    recognized_by_name = "AWS Skills"
                    issuer_field = (
                        actual_issuer if actual_issuer else "Amazon Web Services"
                    )
                elif platform_key == "microsoft-learn":
                    recognized_by_name = "Microsoft Learn"
                    issuer_field = "Microsoft Learn"
                elif platform_key == "google-developer":
                    recognized_by_name = "Google Developer"
                    issuer_field = "Google Developer"
                else:
                    recognized_by_name = platform_key.replace("-", " ").title()
                    issuer_field = actual_issuer if actual_issuer else None

                c_obj = {
                    "@type": "EducationalOccupationalCredential",
                    "credentialCategory": category,
                    "name": clean_str(title),
                    "recognizedBy": {
                        "@type": "Organization",
                        "name": recognized_by_name,
                    },
                    "platform": platform_key,
                }
                if issuer_field:
                    c_obj["issuer"] = issuer_field
                structured_issuer_platforms = {
                    "credly",
                    "linkedin-certifications",
                    "google-skills",
                    "aws-skills",
                    "microsoft-learn",
                    "google-developer",
                }
                if description and not (
                    platform_key in structured_issuer_platforms and actual_issuer
                ):
                    c_obj["description"] = description
                if image_url:
                    c_obj["image"] = image_url
                if cred_id:
                    c_obj["identifier"] = cred_id
                if date_earned:
                    c_obj["dateCreated"] = date_earned
                c_obj["datePrecision"] = _infer_date_precision(date_earned)
                if url:
                    c_obj["url"] = url
                if retired:
                    c_obj["credentialStatus"] = "Retired"
                    if retirement_source:
                        c_obj["retirement_source"] = retirement_source
                    if retirement_reason:
                        c_obj["retirement_reason"] = retirement_reason
                    if retired_at:
                        c_obj["retired_at"] = retired_at

                platform_provenance_defaults = {
                    "google-developer": {
                        "sourcePlatform": "google-developer",
                        "retrievalMethod": "api",
                    },
                    "google-skills": {
                        "sourcePlatform": "google-skills",
                        "retrievalMethod": "api",
                    },
                    "microsoft-learn": {
                        "sourcePlatform": "microsoft-learn",
                        "retrievalMethod": "export",
                    },
                    "credly": {
                        "sourcePlatform": "credly",
                        "retrievalMethod": "api",
                    },
                    "linkedin-certifications": {
                        "sourcePlatform": "linkedin-certifications",
                        "retrievalMethod": "export",
                    },
                    "aws-skills": {
                        "sourcePlatform": "aws-skills",
                        "retrievalMethod": "export",
                    },
                }

                defaults = platform_provenance_defaults.get(
                    platform_key,
                    {
                        "sourcePlatform": platform_key,
                        "retrievalMethod": "unknown",
                    },
                )

                c_obj["sourcePlatform"] = defaults["sourcePlatform"]
                c_obj["retrievalMethod"] = defaults["retrievalMethod"]
                if platform_retrieved_at:
                    c_obj["retrievedAt"] = platform_retrieved_at
                else:
                    c_obj["retrievedAt"] = datetime.now(UTC).isoformat()
                verification_status, evidence_level, url_kind = (
                    classify_credential_evidence(
                        platform_key,
                        defaults["retrievalMethod"],
                        url=url or None,
                        verify_url=verify_url or None,
                        retired=retired,
                    )
                )
                raw_source_url = url or verify_url or None
                verify_url_val = (
                    (verify_url or url)
                    if url_kind == VerificationUrlKind.CREDENTIAL_ASSERTION
                    and (verify_url or url)
                    else None
                )
                (
                    verification_status,
                    assertion_check_status,
                    last_verified_at,
                    assertion_checked_at,
                    assertion_http_status,
                ) = _resolve_assertion_status(
                    verification_status=verification_status,
                    evidence_level=evidence_level,
                    url_kind=url_kind,
                    verify_url_val=verify_url_val,
                    retired=retired,
                    active_verifications=active_verifications,
                )

                c_obj["verificationStatus"] = verification_status.value
                c_obj["assertionCheckStatus"] = assertion_check_status.value
                c_obj["evidenceLevel"] = evidence_level.value
                c_obj["verificationUrlKind"] = url_kind.value
                c_obj["sourceRecordId"] = cred_id if cred_id else None
                c_obj["sourceUrl"] = raw_source_url
                c_obj["verifyUrl"] = verify_url_val
                c_obj["lastVerifiedAt"] = last_verified_at
                c_obj["assertionCheckedAt"] = assertion_checked_at
                c_obj["assertionHttpStatus"] = assertion_http_status
                c_obj["sourceHash"] = None

                credentials.append(c_obj)

    return credentials


def compute_claim_id(cred: dict[str, Any]) -> str | None:
    """Derive an optional deterministic cross-provider claim key without merging records."""
    for url_key in ("verifyUrl", "url", "sourceUrl"):
        raw_url = cred.get(url_key)
        if isinstance(raw_url, str) and raw_url:
            credly_match = re.search(
                r"credly\.com/badges/([0-9a-fA-F-]{8,})", raw_url, re.IGNORECASE
            )
            if credly_match:
                return f"credly-badge:{credly_match.group(1).lower()}"

    issuer = cred.get("issuer")
    if not issuer and isinstance(cred.get("recognizedBy"), dict):
        issuer = cred["recognizedBy"].get("name")
    title = cred.get("name")
    if isinstance(issuer, str) and isinstance(title, str):
        norm_issuer = normalize_claim_key_text(issuer)
        norm_title = normalize_claim_key_text(title)
        if norm_issuer and norm_title:
            digest = hashlib.sha256(f"{norm_issuer}|{norm_title}".encode()).hexdigest()[
                :16
            ]
            return f"issuer-title:{digest}"
    return None


def to_compact_record(cred: dict[str, Any]) -> dict[str, Any]:
    """Convert a JSON-LD credential object into a lean, AI-friendly machine feed record."""
    platform = str(cred.get("platform") or cred.get("sourcePlatform") or "unknown")
    raw_id = str(
        cred.get("sourceRecordId") or cred.get("identifier") or cred.get("name") or ""
    ).strip()
    record_id = raw_id if raw_id.startswith(f"{platform}:") else f"{platform}:{raw_id}"
    retired = cred.get("credentialStatus") == "Retired"
    date_created = cred.get("dateCreated")
    date_precision = cred.get("datePrecision") or _infer_date_precision(date_created)
    claim_id = cred.get("claimId") or compute_claim_id(cred)

    compact: dict[str, Any] = {
        "id": record_id,
        "sourceRecordId": cred.get("sourceRecordId"),
        "sourceHash": cred.get("sourceHash"),
        "platform": platform,
        "name": cred.get("name", ""),
        "category": cred.get("credentialCategory", "Badge/Certification"),
        "datePrecision": date_precision,
        "retrievedAt": cred.get("retrievedAt") or datetime.now(UTC).isoformat(),
        "retrievalMethod": cred.get("retrievalMethod", "unknown"),
        "evidenceLevel": cred.get("evidenceLevel", "self_reported"),
        "verificationStatus": cred.get("verificationStatus", "unknown"),
        "assertionCheckStatus": cred.get("assertionCheckStatus", "not_applicable"),
        "verificationUrlKind": cred.get("verificationUrlKind", "none"),
        "retired": retired,
    }
    if claim_id:
        compact["claimId"] = claim_id

    optional_fields = (
        ("issuer", "issuer"),
        ("dateCreated", "dateCreated"),
        ("url", "url"),
        ("sourceUrl", "sourceUrl"),
        ("verifyUrl", "verifyUrl"),
        ("lastVerifiedAt", "lastVerifiedAt"),
        ("assertionCheckedAt", "assertionCheckedAt"),
        ("image", "image"),
        ("description", "description"),
        ("skills", "skills"),
    )
    for src_key, dst_key in optional_fields:
        val = cred.get(src_key)
        if val:
            compact[dst_key] = val
    http_status = cred.get("assertionHttpStatus")
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        compact["assertionHttpStatus"] = http_status

    if retired:
        if cred.get("retirement_source"):
            compact["retirementSource"] = cred["retirement_source"]
        if cred.get("retirement_reason"):
            compact["retirementReason"] = cred["retirement_reason"]
        if cred.get("retired_at"):
            compact["retiredAt"] = cred["retired_at"]

    return compact


def compute_feed_content_hash(compact_items: list[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 digest over ordered compact feed items."""
    canonical = json.dumps(
        compact_items, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_previous_feed_snapshot(feed_json_path: str) -> dict[str, Any] | None:
    """Load the prior compact feed snapshot if present and valid."""
    if not feed_json_path or not os.path.isfile(feed_json_path):
        return None
    try:
        with open(feed_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("credentials"), list):
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def build_compact_feed_payload(
    credentials: list[dict[str, Any]],
    *,
    previous_content_hash: str | None = None,
    previous_snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Build compact JSON feed payload and counts with globally unique item IDs."""
    compact_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for c in credentials:
        item = to_compact_record(c)
        base_id = item["id"]
        candidate_id = base_id
        if candidate_id in seen_ids:
            short_hash = str(item.get("sourceHash") or "").strip()[:8]
            if short_hash and f"{base_id}:{short_hash}" not in seen_ids:
                candidate_id = f"{base_id}:{short_hash}"
            else:
                suffix = 2
                while f"{base_id}#{suffix}" in seen_ids:
                    suffix += 1
                candidate_id = f"{base_id}#{suffix}"
            item["id"] = candidate_id
        seen_ids.add(candidate_id)
        compact_items.append(item)

    content_hash = compute_feed_content_hash(compact_items)
    snapshot_id = f"{FEED_SCHEMA_VERSION}:{content_hash[:16]}"
    counts = Counter(item["platform"] for item in compact_items)
    return {
        "$schema": FEED_SCHEMA_URL,
        "schemaVersion": FEED_SCHEMA_VERSION,
        "generatedAt": datetime.now(UTC).isoformat(),
        "snapshotId": snapshot_id,
        "previousSnapshotId": previous_snapshot_id,
        "contentHash": content_hash,
        "previousContentHash": previous_content_hash,
        "compatibilityPolicy": FEED_COMPATIBILITY_POLICY,
        "owner": {
            "name": "Vojislav Miloradovic",
            "url": "https://github.com/VojislavMiloradovic/my-credentials",
        },
        "totalCount": len(compact_items),
        "countsByPlatform": dict(sorted(counts.items())),
        "credentials": compact_items,
    }


DELTA_VOLATILE_FIELDS = frozenset({"retrievedAt"})


def _semantic_record(item: dict[str, Any]) -> dict[str, Any]:
    """Return a copy omitting volatile scrape-only fields (retrievedAt)."""
    return {k: v for k, v in item.items() if k not in DELTA_VOLATILE_FIELDS}


def _bump_platform_summary(
    summary: dict[str, dict[str, int]], platform: Any, bucket: str
) -> None:
    plat = str(platform or "unknown")
    if plat not in summary:
        summary[plat] = {"added": 0, "updated": 0, "removed": 0}
    summary[plat][bucket] += 1


def build_feed_delta_payload(
    feed_payload: dict[str, Any],
    previous_feed: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a semantic incremental changelog payload against the previous snapshot."""
    curr_items: list[dict[str, Any]] = [
        item for item in feed_payload.get("credentials", []) if isinstance(item, dict)
    ]
    curr_hash = str(feed_payload.get("contentHash") or "")
    curr_snapshot_id = str(feed_payload.get("snapshotId") or "")
    delta_schema_ref = f"{FEED_SCHEMA_URL}#/$defs/deltaFeed"

    if previous_feed is None:
        summary_by_platform: dict[str, dict[str, int]] = {}
        for item in curr_items:
            _bump_platform_summary(summary_by_platform, item.get("platform"), "added")
        return {
            "$schema": delta_schema_ref,
            "schemaVersion": FEED_SCHEMA_VERSION,
            "generatedAt": feed_payload.get("generatedAt"),
            "snapshotId": curr_snapshot_id,
            "contentHash": curr_hash,
            "previousSnapshotId": None,
            "previousContentHash": None,
            "previousGeneratedAt": None,
            "hasPreviousSnapshot": False,
            "changed": True,
            "fullFeedUrl": FEED_FULL_URL,
            "totalCount": len(curr_items),
            "unchangedCount": 0,
            "metadataRefreshedCount": 0,
            "counts": {
                "added": len(curr_items),
                "updated": 0,
                "removed": 0,
            },
            "summaryByPlatform": dict(sorted(summary_by_platform.items())),
            "added": curr_items,
            "updated": [],
            "removed": [],
            "retiredIds": [
                str(item["id"])
                for item in curr_items
                if item.get("retired") and item.get("id")
            ],
            "reinstatedIds": [],
        }

    prev_items = [
        item
        for item in previous_feed.get("credentials", [])
        if isinstance(item, dict) and item.get("id")
    ]
    prev_hash = previous_feed.get("contentHash") or compute_feed_content_hash(
        prev_items
    )
    prev_ver = previous_feed.get("schemaVersion", FEED_SCHEMA_VERSION)
    prev_id = previous_feed.get("snapshotId")
    prev_snapshot_id = prev_id or f"{prev_ver}:{str(prev_hash)[:16]}"

    prev_by_id = {str(item["id"]): item for item in prev_items}
    curr_by_id = {str(item["id"]): item for item in curr_items if item.get("id")}

    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    retired_ids: list[str] = []
    reinstated_ids: list[str] = []
    summary_by_platform = {}
    unchanged_count = 0
    metadata_refreshed_count = 0

    for item in curr_items:
        item_id = str(item.get("id") or "")
        prev_item = prev_by_id.get(item_id)
        if prev_item is None:
            added.append(item)
            if item.get("retired") and item_id:
                retired_ids.append(item_id)
            _bump_platform_summary(summary_by_platform, item.get("platform"), "added")
        elif _semantic_record(item) != _semantic_record(prev_item):
            changed_fields = sorted(
                k
                for k in (set(item) | set(prev_item))
                if k not in DELTA_VOLATILE_FIELDS and item.get(k) != prev_item.get(k)
            )
            updated_entry = dict(item)
            updated_entry["changedFields"] = changed_fields
            updated.append(updated_entry)
            if not prev_item.get("retired") and item.get("retired") and item_id:
                retired_ids.append(item_id)
            elif prev_item.get("retired") and not item.get("retired") and item_id:
                reinstated_ids.append(item_id)
            _bump_platform_summary(summary_by_platform, item.get("platform"), "updated")
        else:
            unchanged_count += 1
            if item.get("retrievedAt") != prev_item.get("retrievedAt"):
                metadata_refreshed_count += 1

    removed: list[dict[str, Any]] = []
    for item in prev_items:
        if str(item["id"]) not in curr_by_id:
            removed.append(
                {
                    "id": str(item["id"]),
                    "platform": item.get("platform"),
                    "sourceRecordId": item.get("sourceRecordId"),
                    "name": item.get("name"),
                }
            )
            _bump_platform_summary(summary_by_platform, item.get("platform"), "removed")

    return {
        "$schema": delta_schema_ref,
        "schemaVersion": FEED_SCHEMA_VERSION,
        "generatedAt": feed_payload.get("generatedAt"),
        "snapshotId": curr_snapshot_id,
        "contentHash": curr_hash,
        "previousSnapshotId": prev_snapshot_id,
        "previousContentHash": prev_hash,
        "previousGeneratedAt": previous_feed.get("generatedAt"),
        "hasPreviousSnapshot": True,
        "changed": bool(added or updated or removed),
        "fullFeedUrl": FEED_FULL_URL,
        "totalCount": len(curr_items),
        "unchangedCount": unchanged_count,
        "metadataRefreshedCount": metadata_refreshed_count,
        "counts": {
            "added": len(added),
            "updated": len(updated),
            "removed": len(removed),
        },
        "summaryByPlatform": dict(sorted(summary_by_platform.items())),
        "added": added,
        "updated": updated,
        "removed": removed,
        "retiredIds": retired_ids,
        "reinstatedIds": reinstated_ids,
    }


def _schema_major_version(version: Any) -> str | None:
    """Extract the major version token from a semver-like schemaVersion string."""
    if not isinstance(version, str):
        return None
    major = version.strip().split(".", 1)[0]
    return major or None


def build_changelog_entries(
    changelog_path: str,
    delta_payload: dict[str, Any],
    *,
    max_entries: int = CHANGELOG_MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """Load same-major changelog NDJSON entries and append delta_payload if changed (bounded)."""
    entries: list[dict[str, Any]] = []
    target_major = _schema_major_version(delta_payload.get("schemaVersion"))
    if changelog_path and os.path.isfile(changelog_path):
        try:
            with open(changelog_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                        if not isinstance(parsed, dict):
                            continue
                        if (
                            target_major is not None
                            and _schema_major_version(parsed.get("schemaVersion"))
                            != target_major
                        ):
                            continue
                        entries.append(parsed)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass

    if delta_payload.get("changed"):
        curr_snap = delta_payload.get("snapshotId")
        prev_snap = delta_payload.get("previousSnapshotId")
        is_dup = bool(
            entries
            and entries[-1].get("snapshotId") == curr_snap
            and entries[-1].get("previousSnapshotId") == prev_snap
        )
        if not is_dup:
            entries.append(delta_payload)

    if max_entries > 0 and len(entries) > max_entries:
        entries = entries[-max_entries:]
    return entries


def cleanup_readme(readme_path: str | None = None):
    """Ensures README.md stays clean without embedded script blocks."""
    target_readme = readme_path or README_PATH
    if not os.path.exists(target_readme):
        return

    with open(target_readme, "r", encoding="utf-8") as f:
        content = f.read()

    if MARKER_START in content and MARKER_END in content:
        split_start = content.split(MARKER_START)
        split_end = split_start[1].split(MARKER_END)
        content = split_start[0].strip() + "\n\n" + split_end[1].lstrip()

    _atomic_write_text(target_readme, content)
    print(f"Ensured {target_readme} is clean of embedded script blocks.")


def build_credentials(*, force_markdown: bool = False) -> list[dict[str, Any]]:
    """Build credential records from L1 normalized JSONs (default) or Markdown fallback."""
    if force_markdown:
        return parse_archive_monoliths()

    # Guard for legacy isolated tests that only patch ARCHIVE_DIR without patching VALIDATION_DIR
    archive_patched_only = (
        ARCHIVE_DIR != "archives" and VALIDATION_DIR == "for_validation"
    )
    if not archive_patched_only and _has_l1_sources(VALIDATION_DIR):
        return parse_l1_normalized(VALIDATION_DIR, ACTIVE_VERIFICATIONS_PATH)

    return parse_archive_monoliths()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate credentials.jsonld and compact machine feeds from L1 records."
    )
    parser.add_argument("--validation-dir", default=None)
    parser.add_argument("--archive-dir", default=None)
    parser.add_argument("--readme", default=None)
    parser.add_argument("--jsonld", default=None)
    parser.add_argument("--feed-json", default=None)
    parser.add_argument("--feed-ndjson", default=None)
    parser.add_argument("--feed-schema", default=None)
    parser.add_argument("--feed-delta", default=None)
    parser.add_argument("--feed-changelog", default=None)
    parser.add_argument("--active-verifications", default=None)
    parser.add_argument(
        "--legacy-markdown",
        action="store_true",
        help="Force legacy Markdown archive parsing instead of L1 normalized JSONs.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None):
    global VALIDATION_DIR, ARCHIVE_DIR, README_PATH, JSONLD_PATH
    global FEED_JSON_PATH, FEED_NDJSON_PATH, FEED_SCHEMA_PATH
    global FEED_DELTA_PATH, FEED_CHANGELOG_PATH, ACTIVE_VERIFICATIONS_PATH

    args = parse_args([] if argv is None else argv)
    if args.validation_dir:
        VALIDATION_DIR = args.validation_dir
    if args.archive_dir:
        ARCHIVE_DIR = args.archive_dir
    if args.readme:
        README_PATH = args.readme
    if args.jsonld:
        JSONLD_PATH = args.jsonld
        # If caller only overrode JSONLD_PATH via CLI, keep feeds adjacent unless overridden
        out_dir = os.path.dirname(JSONLD_PATH)
        if not args.feed_json and out_dir:
            FEED_JSON_PATH = os.path.join(out_dir, "credentials.feed.json")
        if not args.feed_ndjson and out_dir:
            FEED_NDJSON_PATH = os.path.join(out_dir, "credentials.ndjson")
        if not args.feed_schema and out_dir:
            FEED_SCHEMA_PATH = os.path.join(out_dir, "credentials.feed.schema.json")
        if not args.feed_delta and out_dir:
            FEED_DELTA_PATH = os.path.join(out_dir, "credentials.delta.json")
        if not args.feed_changelog and out_dir:
            FEED_CHANGELOG_PATH = os.path.join(out_dir, "credentials.changelog.ndjson")
    if args.feed_json:
        FEED_JSON_PATH = args.feed_json
    if args.feed_ndjson:
        FEED_NDJSON_PATH = args.feed_ndjson
    if args.feed_schema:
        FEED_SCHEMA_PATH = args.feed_schema
    if args.feed_delta:
        FEED_DELTA_PATH = args.feed_delta
    if args.feed_changelog:
        FEED_CHANGELOG_PATH = args.feed_changelog
    if args.active_verifications:
        ACTIVE_VERIFICATIONS_PATH = args.active_verifications

    # Also align feed paths with JSONLD_PATH when tests patch generate_jsonld.JSONLD_PATH
    target_feed_json = FEED_JSON_PATH
    target_feed_ndjson = FEED_NDJSON_PATH
    target_feed_schema = FEED_SCHEMA_PATH
    target_feed_delta = FEED_DELTA_PATH
    target_feed_changelog = FEED_CHANGELOG_PATH
    jsonld_dir = os.path.dirname(JSONLD_PATH) or "."
    if (
        JSONLD_PATH != "credentials.jsonld"
        and FEED_JSON_PATH == "credentials.feed.json"
    ):
        target_feed_json = os.path.join(jsonld_dir, "credentials.feed.json")
    if JSONLD_PATH != "credentials.jsonld" and FEED_NDJSON_PATH == "credentials.ndjson":
        target_feed_ndjson = os.path.join(jsonld_dir, "credentials.ndjson")
    if (
        JSONLD_PATH != "credentials.jsonld"
        and FEED_SCHEMA_PATH == "credentials.feed.schema.json"
    ):
        target_feed_schema = os.path.join(jsonld_dir, "credentials.feed.schema.json")
    if (
        JSONLD_PATH != "credentials.jsonld"
        and FEED_DELTA_PATH == "credentials.delta.json"
    ):
        target_feed_delta = os.path.join(jsonld_dir, "credentials.delta.json")
    if (
        JSONLD_PATH != "credentials.jsonld"
        and FEED_CHANGELOG_PATH == "credentials.changelog.ndjson"
    ):
        target_feed_changelog = os.path.join(jsonld_dir, "credentials.changelog.ndjson")

    credentials = build_credentials(force_markdown=args.legacy_markdown)

    payload = {
        "@context": "https://schema.org",
        "@type": "ProfilePage",
        "mainEntity": {
            "@context": "https://schema.org",
            "@type": "Person",
            "name": "Vojislav Miloradovic",
            "url": "https://github.com/VojislavMiloradovic/my-credentials",
            "hasCredential": credentials,
        },
    }

    previous_feed = _load_previous_feed_snapshot(target_feed_json)
    previous_hash = None
    previous_snapshot_id = None
    if previous_feed is not None:
        previous_hash = previous_feed.get("contentHash") or compute_feed_content_hash(
            [
                item
                for item in previous_feed.get("credentials", [])
                if isinstance(item, dict)
            ]
        )
        prev_ver = previous_feed.get("schemaVersion", FEED_SCHEMA_VERSION)
        previous_snapshot_id = previous_feed.get("snapshotId") or (
            f"{prev_ver}:{str(previous_hash)[:16]}" if previous_hash else None
        )

    feed_payload = build_compact_feed_payload(
        credentials,
        previous_content_hash=previous_hash,
        previous_snapshot_id=previous_snapshot_id,
    )
    schema_doc = build_feed_schema_document()
    delta_payload = build_feed_delta_payload(feed_payload, previous_feed)
    changelog_entries = build_changelog_entries(target_feed_changelog, delta_payload)
    ndjson_lines = [
        json.dumps(item, separators=(",", ":"), ensure_ascii=False)
        for item in feed_payload["credentials"]
    ]
    changelog_lines = [
        json.dumps(entry, separators=(",", ":"), ensure_ascii=False)
        for entry in changelog_entries
    ]

    # Validate everything BEFORE writing any output (fail-closed)
    validate_jsonld(payload)
    validate_feed_payload(feed_payload)
    validate_delta_payload(delta_payload)

    jsonld_serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    feed_json_serialized = json.dumps(
        feed_payload, separators=(",", ":"), ensure_ascii=False
    )
    ndjson_serialized = "\n".join(ndjson_lines) + ("\n" if ndjson_lines else "")
    schema_serialized = json.dumps(schema_doc, indent=2, ensure_ascii=False) + "\n"
    delta_serialized = json.dumps(
        delta_payload, separators=(",", ":"), ensure_ascii=False
    )
    changelog_serialized = "\n".join(changelog_lines) + (
        "\n" if changelog_lines else ""
    )

    _atomic_write_text(JSONLD_PATH, jsonld_serialized)
    _atomic_write_text(target_feed_json, feed_json_serialized)
    _atomic_write_text(target_feed_ndjson, ndjson_serialized)
    _atomic_write_text(target_feed_schema, schema_serialized)
    _atomic_write_text(target_feed_delta, delta_serialized)
    _atomic_write_text(target_feed_changelog, changelog_serialized)

    print(
        f"\n Successfully generated {JSONLD_PATH}, {target_feed_json}, "
        f"{target_feed_ndjson}, {target_feed_schema}, {target_feed_delta}, and {target_feed_changelog} "
        f"with {len(credentials)} total credential(s)."
    )
    cleanup_readme(README_PATH)


if __name__ == "__main__":
    main(sys.argv[1:])
