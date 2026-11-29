# Data Layers Architecture

This document describes the multi-layer data architecture for aggregating professional credentials from 6 platforms into a unified, validated dataset.

## Overview

The pipeline uses a 4-layer architecture with platform-specific transforms declared in `dataset_layers.yaml`:

```
L0_raw (source exports) 
    → L1_normalized (validated/deduplicated) 
    → L2_published (archives/JSON-LD) 
    → L3_display (README/llms.txt metrics)
```

## Platforms

| Platform | Key | L0 Source | L1 Transform | L2 Artifacts | L3 Metrics |
|----------|-----|-----------|--------------|--------------|------------|
| Microsoft Learn | `microsoft-learn` | JSON export | `extract_achievements_dedupe_by_id` | `complete`, `index` | `total_achievements`, `total_xp`, `active_achievements` |
| Google Cloud Skills | `google-skills` | HTML profiles | `1:1_pass_through` | `complete`, `index` | `total_badges`, `by_category` |
| AWS Skills | `aws-skills` | CSV export | `parse_csv_combine_retired_flags` | `complete`, `index` | `total_badges`, `active_badges`, `retired_badges` |
| Credly | `credly` | JSON export | `extract_milestone_badges_dedupe` | `complete`, `index` | `total_badges`, `by_issuer` |
| LinkedIn | `linkedin-certifications` | HTML export | `1:1_pass_through` | `complete`, `index` | `total_certifications` |
| Google Developer | `google-developer` | MHTML codelabs + local learnings | `parse_mhtml_codelabs`, `parse_local_learnings_dedupe` | `complete`, `index`, `codelabs`, `local_learnings` | `total_badges`, `codelabs_count`, `local_learnings_count` |

## Transform Types

| Transform | Description | Layers | Platforms |
|-----------|-------------|--------|-----------|
| `1:1_pass_through` | Direct copy, no transformation | L0→L1, L1→L2, L2→L3 | google-skills, linkedin-certifications |
| `extract_achievements_dedupe_by_id` | Extract achievements array, dedupe by ID | L0→L1 | microsoft-learn |
| `combine_streams` | Merge multiple input streams | L1→L2 | (cross-platform) |
| `split_streams` | Split single stream into multiple | L1→L2 | google-developer |
| `compute_display_metrics` | Compute aggregate display metrics | L0→L3 | microsoft-learn |
| `count_streams_separately` | Count each stream independently | L2→L3 | google-developer |
| `parse_csv_combine_retired_flags` | Parse CSV, combine active/retired | L0→L1 | aws-skills |
| `count_active_and_retired` | Count active and retired separately | L1→L3 | aws-skills |
| `extract_milestone_badges_dedupe` | Extract milestone badges, dedupe | L0→L1 | credly |
| `parse_local_learnings_dedupe` | Parse local learnings, dedupe | L0→L1 | google-developer |
| `parse_mhtml_codelabs` | Parse MHTML codelabs export | L0→L1 | google-developer |

## Layer Definitions

### L0_raw - Source Exports
Raw exports from each platform, stored as-is in `for_validation/` or similar directories.

### L1_normalized - Validated & Deduplicated
Platform-specific normalization:
- **Microsoft Learn**: Extract `achievements[]`, dedupe by `achievement_id`
- **Google Skills**: Direct pass-through of parsed HTML
- **AWS Skills**: Parse CSV, combine `status` into `retired` boolean
- **Credly**: Extract `milestone_badges`, dedupe by `badge_id`
- **LinkedIn**: Direct pass-through of parsed HTML
- **Google Developer**: Split into `codelabs` + `local_learnings` streams, each deduplicated

### L2_published - Archives & Linked Data
- **Archive files**: `{platform}-complete.md` (all records), `{platform}-index.md` (summary)
- **Google Developer**: Additional `{platform}-codelabs-complete.md`, `{platform}-local-learnings-complete.md`
- **Cross-platform (`generate_jsonld.py`)**: Generated directly from normalized L1 records (`for_validation/*.json`) rather than reconstructed from Markdown archive tables:
  - `credentials.jsonld`: Full Schema.org `ProfilePage` / `EducationalOccupationalCredential` graph preserving `sourceRecordId`, deterministic `sourceHash`, full ISO-8601 dates + `datePrecision`, structured issuers/skills, per-record `retrievedAt` / `retrievalMethod`, retirement metadata, `evidenceLevel`, `verificationStatus`, `verificationUrlKind`, and TTL-cached `lastVerifiedAt` (`data/active_verifications.json`).
  - `credentials.feed.json`: Minified compact JSON feed (`schemaVersion: "1.0"`) with globally unique `id` (`<platform>:<sourceRecordId>` with deterministic collision disambiguation), `snapshotId`, SHA-256 `contentHash`, `previousContentHash`, `compatibilityPolicy`, `countsByPlatform`, and lean credential records for token-efficient AI and programmatic ingestion.
  - `credentials.ndjson`: Streaming newline-delimited JSON feed (one compact record per line) for streaming parsers, `jq`, and RAG chunking.
  - `credentials.feed.schema.json`: Versioned Draft-07 JSON Schema and explicit SemVer compatibility policy for external consumers.
  - `credentials.delta.json`: Incremental diff (`added`, `updated`, `removed`, `unchangedCount`) comparing the current snapshot against the prior `credentials.feed.json` keyed by `id` and `contentHash`.

### L3_display - Display Metrics
- **README.md**: Human-readable summary with metrics tables and direct structured feed documentation/links
- **llms.txt**: LLM-friendly index with archive links and structured feed references (`credentials.jsonld`, `credentials.feed.json`, `credentials.ndjson`, `credentials.feed.schema.json`, `credentials.delta.json`)
- **llms-full.txt**: Consolidated context referencing all structured feeds, schema contract, and delta feed
- **Metrics**: Platform-specific counts (total, active, retired, by category, etc.)

## Cross-Artifact Validation

The `cross_artifact_validator.py` validates that record counts flow correctly across layers using **manifest-declared transforms** (not hardcoded tolerances).

### Validation Rules (from manifest)

| Comparison | Transform | Expected Relationship |
|------------|-----------|----------------------|
| L0 → L1 | `extract_achievements_dedupe_by_id` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `parse_csv_combine_retired_flags` | L1 = L0 (rows preserved) |
| L0 → L1 | `extract_milestone_badges_dedupe` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `parse_mhtml_codelabs` / `parse_local_learnings_dedupe` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `1:1_pass_through` | L1 = L0 |
| L1 → L2 | `combine_streams` | L2 = sum(L1 streams) |
| L1 → L2 | `split_streams` | L2 = L1 per stream |
| L2 → L3 | `compute_display_metrics` | L3 derived from L0/L1 |
| L2 → L3 | `count_streams_separately` | L3 = sum(L2 streams) |

### Staged, Fail-Closed Publication Boundary

Both pipeline-level updates and full cross-artifact publication enforce fail-closed atomicity:

1. **Provider Pipeline Transaction (`PublicationTransaction` in `pipeline_base.py`)**:
   - Enriches L1 records with `source_platform`, `source_record_id`, and `source_hash` inside `persist_validation()`.
   - Writes validation JSONs, archive markdown files, `README.md`, baselines, and synced fixtures via same-directory temporary files and `os.replace`, rolling back all targets on failure.
2. **Whole-Portfolio Staging (`publish_staged.py`)**:
   - Copies repository inputs into a repo-local staging directory on the same filesystem, runs the pipeline (or assertion probing) and `generate_jsonld.py` / `generate_llms_txt.py` / `generate_llms_full.py` in staging, validates via `cross_artifact_validator.py --mode strict`, `validate_manifest.py`, and `scripts/verify_baseline.py`, and atomically promotes public artifacts, archives, baselines, and fixtures only after all active checks pass.
   - **Workflow Recovery Compatibility**: CI workflows invoke `publish_staged.py --stage-only` followed by individually commentable validation steps inside `.staging_ci` and `--promote-stage`, so temporarily disabling checks in `.github/workflows/*.yml` to regenerate clean `for_validation/*-baseline.json` files after local corruption remains fully supported.

## Content Fingerprint Schema Architecture

### Overview

The content loss guard uses **provider-specific fingerprint schemas** (defined in `models/fingerprint_schemas.py`) to compute stable content hashes for credential records. This replaces the legacy global `VOLATILE_FIELDS` exclusion approach with a declarative, per-platform schema system.

### Schema-Driven Hashing

Each platform declares a fingerprint schema specifying exactly which fields constitute the "semantic content" of a credential:

```python
FINGERPRINT_SCHEMAS = {
    "microsoft-learn": {
        "fields": ["title", "grantedOn", "category", "verify_url", "retired"],
        "canonical_issuer": "Microsoft",
        "id_field": "id",
    },
    "credly": {
        "fields": ["title", "date", "issuer_name", "type", "verify_url", "retired"],
        "id_field": "id",
    },
    # ... other platforms
}
```

**Fields included in hash** (per platform):

| Platform | Fields Hashed |
|----------|---------------|
| microsoft-learn | title, grantedOn, category, verify_url, retired, retirement_source, retirement_reason, retired_at (+ canonical issuer: Microsoft) |
| credly | title, date, issuer_name, type, verify_url, retired, retirement_source, retirement_reason, retired_at |
| aws-skills | title, date, issuer_name, type, verify_url, retired, retirement_source, retirement_reason, retired_at |
| google-skills | title, date, issuer_name, type, verify_url, retired, retirement_source, retirement_reason, retired_at |
| linkedin-certifications | title, issued, authority, verify_url, retired, retirement_source, retirement_reason, retired_at |
| google-developer (public) | title, description, source, retired, retirement_source, retirement_reason, retired_at (+ canonical issuer: Google) |
| google-developer (detailed) | title, description, source, retired, retirement_source, retirement_reason, retired_at (+ canonical issuer: Google) |

### Schema Version Migration

- **Current version**: `2` (defined in `CURRENT_FINGERPRINT_SCHEMA_VERSION`)
- **Migration behavior**: When baseline schema version doesn't match current, `load_baseline()` returns `None`, triggering clean regeneration on next pipeline run
- **Baseline format**: Added `"fingerprint_schema_version": 2` to all baseline JSON files
- **Migration is automatic**: No manual intervention needed; next pipeline run regenerates baselines

### Deprecated: Global VOLATILE_FIELDS

The legacy global `VOLATILE_FIELDS` set has been renamed to `LEGACY_VOLATILE_FIELDS` and is now **deprecated**. It serves only as a fallback for unknown platforms without a defined schema.

| Aspect | Legacy (VOLATILE_FIELDS) | New (Fingerprint Schemas) |
|--------|-------------------------|---------------------------|
| Scope | Global, one-size-fits-all | Per-platform, declarative |
| Fields excluded | ~60 global fields | Only fields NOT in schema |
| Extensibility | Modify global set | Add/modify per-platform schema |
| Semantic clarity | Low (excludes everything) | High (explicitly declares content) |

### Usage in Loss Guard

```python
# Schema-driven mode (preferred)
hash = compute_content_hash(record, id_field, platform="microsoft-learn")

# Fallback (deprecated) - only for unknown platforms
hash = compute_content_hash(record, id_field, platform="unknown")
```

### Retirement Metadata Fields

The following fields are now included in the JSON-LD output for retired credentials:

| Field | Type | Description | Example Values |
|-------|------|-------------|----------------|
| `retirement_source` | string | Source of retirement information | `"source_csv"`, `"registry"`, `"auto"` |
| `retirement_reason` | string | Human-readable reason for retirement | `"Source CSV Status=Retired"`, `"Registry-matched"`, `"Auto-detected"` |
| `retired_at` | string (ISO 8601) | Date when credential was retired | `"2026-09-06"` |

**Retirement Source Values:**
- `"source_csv"` - Retirement detected from source data (e.g., CSV Status column)
- `"registry"` - Retirement from retired_urls.json registry
- `"auto"` - Auto-detected removal from source data

### Evidence-Aware Provenance & Active Verification

Records in `credentials.jsonld` carry standardized provenance classification metadata (`models/provenance.py`), optionally elevated by active HTTP assertion checks (`verify_assertions.py`):

| Field | Type | Values / Format | Description |
|-------|------|-----------------|-------------|
| `evidenceLevel` | string | `"issuer_credential"`, `"issuer_profile"`, `"platform_activity"`, `"self_reported"` | Strength and origin of evidence backing the credential |
| `verificationUrlKind` | string | `"credential_assertion"`, `"profile_page"`, `"catalog_page"`, `"none"` | Semantic role of the attached verification URL |
| `verificationStatus` | string | `"verified"`, `"unverified"`, `"retired"`, `"expired"`, `"unknown"` | Pragmatic status (retirement/expiration take strict precedence) |
| `lastVerifiedAt` | string \| null | ISO-8601 UTC timestamp or `null` | Last time an independent assertion endpoint returned `2xx` |

- **Cache File (`data/active_verifications.json`)**: Maps assertion URLs (`evidenceLevel == "issuer_credential"` and `verificationUrlKind == "credential_assertion"`) to `{ "last_verified_at", "http_status", "alive", "method" }` using a 30-day default TTL.
- **JSON-LD Integration (`generate_jsonld.py`)**: Reads `data/active_verifications.json` on regeneration; when a non-retired, non-expired `credential_assertion` URL has `alive: true` within the 30-day TTL, `generate_jsonld.py` populates `lastVerifiedAt` and elevates `verificationStatus` to `"verified"`.
- **Scheduled Probing (`.github/workflows/verify_assertions.yml`)**: Runs weekly (Sundays `03:00 UTC`) with rate-limited async `HEAD` probes (falling back to `GET` on `{400, 403, 405, 501}`), then regenerates `credentials.jsonld` and runs strict cross-artifact validation.

## Manifest Schema

```yaml
version: "1.0"
platforms:
  platform-key:
    L0_raw:
      source: "path/to/source"
      artifacts: [...]
    L1_normalized:
      source_layer: "L0_raw"
      transform:
        type: "transform_type"
        params: {...}
      output_records: "field_name"
      output_streams: {...}
    L2_published:
      source_layer: "L1_normalized"
      artifacts: [...]
      transforms: {...}
    L3_display:
      source_layer: "L2_published"
      metrics: [...]
      artifacts: [...]
```

## Running Validation

```bash
# Validate manifest schema and artifact consistency
python validate_manifest.py

# Full cross-artifact validation (requires pipeline outputs)
python cross_artifact_validator.py
```

## Adding a New Platform

1. Add platform entry to `dataset_layers.yaml` with all 4 layers
2. Create/update pipeline script in root (e.g., `update_new_platform.py`)
3. Add `_layer_metadata` emission using `generate_layer_metadata()` from `layer_manifest`
4. Update archiver to handle new platform's L2 artifacts
5. Run `validate_manifest.py` to verify
6. Run pipeline to generate artifacts
7. Run `cross_artifact_validator.py` to verify counts

## Pipeline Scripts

All pipeline scripts follow the same pattern:

```python
from layer_manifest import get_platform_layers, generate_layer_metadata


def main():
    # ... fetch and process data ...

    # Emit layer metadata for validation
    platform_layers = get_platform_layers()["platform-key"]
    metadata = generate_layer_metadata(
        "platform-key",
        {
            "L0_raw": l0_count,
            "L1_normalized": l1_count,
            "L2_published": {"complete": l2_count, "index": 1},
            "L3_display": {"total_badges": l3_count},
        },
    )

    output = {
        "records": records,
        "_layer_metadata": metadata,  # For cross_artifact_validator
    }

    with open(output_path, "w") as f:
        json.dump(output, f, indent=2)
```

## Generated Artifacts

### Archives (`archives/`)
- `{platform}-complete.md` - Full record listing
- `{platform}-index.md` - Summary with metrics
- Google Developer: `-codelabs-complete.md`, `-local-learnings-complete.md`

### Cross-Platform
- `credentials.jsonld` - L1-sourced Schema.org `ProfilePage` / `EducationalOccupationalCredential` graph
- `credentials.feed.json` - Minified compact JSON machine feed (`snapshotId`, `contentHash`, `compatibilityPolicy`, `countsByPlatform`, globally unique `id` + lean records)
- `credentials.ndjson` - Streaming newline-delimited JSON machine feed (one compact record per line)
- `credentials.feed.schema.json` - Published Draft-07 JSON Schema and SemVer compatibility contract
- `credentials.delta.json` - Incremental changelog/delta feed (`added`, `updated`, `removed`) against prior snapshot
- `data/active_verifications.json` - Persistent 30-day TTL cache of HTTP assertion probe results
- `README.md` - Human-readable dashboard linking all machine feeds
- `llms.txt` - LLM index with archive links and machine feed references
- `llms-full.txt` - Consolidated context with machine feed references

## Machine Feed Contract & Compatibility Policy

- **Versioning (`schemaVersion`)**: Follows `major.minor` semantics (`"1.0"`). Additive optional top-level or credential properties preserve `1.x` compatibility; removing/renaming required fields, changing field types incompatibly, or altering `id`/`sourceRecordId` identity semantics requires a major version bump (`"2.0"`).
- **Identity Guarantee**: Each item's `id` is globally unique across all platforms and duplicate observations; `sourceRecordId` preserves the untouched provider-native identifier.
- **Incremental Polling**: Consumers can inspect `snapshotId` / `contentHash` in `credentials.delta.json` (and `previousContentHash`) before fetching the full ~8.8 MB `credentials.feed.json`, applying `added`, `updated`, and `removed` entries keyed by `id`.

## Version History

- **v1.0** (2025): Initial 4-layer architecture with 6 platforms, manifest-driven validation
- **v1.1** (2026): Published `credentials.feed.schema.json`, `credentials.delta.json`, deterministic `snapshotId`/`contentHash`, globally unique feed `id`s, and explicit `datePrecision` metadata
