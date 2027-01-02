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
| Microsoft Learn | `microsoft-learn` | JSON export | `extract_achievements_dedupe_by_id` | `complete`, `index` | `total_xp`, `current_level`, `badges_earned`, `trophies_earned`, `completed_learning_paths`, `completed_modules`, `completed_individual_units` |
| Google Cloud Skills | `google-skills` | API/HTML scrape | `1:1_pass_through` | `complete`, `index` | `total_badges` |
| AWS Skills | `aws-skills` | CSV export | `parse_csv_combine_retired_flags` | `complete`, `index` | `total_activities`, `retired_count` |
| Credly | `credly` | API scrape | `1:1_pass_through` | `complete`, `index` | `total_credentials` |
| LinkedIn | `linkedin-certifications` | CSV export | `1:1_pass_through` | `complete`, `index` | `total_certifications` |
| Google Developer | `google-developer` | RPC API + MHTML | `extract_milestone_badges_dedupe`, `parse_mhtml_codelabs` | `complete`, `index` | `milestone_badges`, `micro_learnings` |

## Transform Types

| Transform | Description | Layers | Platforms |
|-----------|-------------|--------|-----------|
| `1:1_pass_through` | Direct copy, no transformation | L0→L1, L1→L2, L1→L3 | google-skills, credly, linkedin-certifications, microsoft-learn (L1→L2), aws-skills (L1→L2) |
| `extract_achievements_dedupe_by_id` | Extract achievements array, dedupe by ID | L0→L1 | microsoft-learn |
| `combine_streams` | Merge multiple input streams | L1→L2 | google-developer (`complete`) |
| `split_streams` | Split streams for summary index | L1→L2 | google-developer (`index`) |
| `compute_display_metrics` | Compute aggregate display metrics | L0→L3 | microsoft-learn |
| `count_streams_separately` | Count each stream independently | L1→L3 | google-developer |
| `parse_csv_combine_retired_flags` | Parse CSV, combine active/retired | L0→L1 | aws-skills |
| `count_active_and_retired` | Count active and retired separately | L1→L3 | aws-skills |
| `extract_milestone_badges_dedupe` | Extract milestone badges, dedupe | L0→L1 | google-developer |
| `parse_mhtml_codelabs` | Parse MHTML codelabs export | L0→L1 | google-developer |

## Layer Definitions

### L0_raw - Source Exports
Raw exports and scrape inputs from each platform stored in `data/` or fetched from upstream APIs.

### L1_normalized - Validated & Deduplicated
Platform-specific normalization stored in `for_validation/`:
- **Microsoft Learn**: Extract `achievements[]`, dedupe by `id`, combine source and registry retired flags
- **Google Skills**: Direct pass-through of parsed API/HTML badges with registry-based retired marking
- **AWS Skills**: Parse CSV, combine source and registry retired flags with reason and date
- **Credly**: Direct pass-through of scraped API credentials with registry-based retired marking
- **LinkedIn**: Direct pass-through of exported CSV certifications with registry-based retired marking
- **Google Developer**: Split into `public_badges` (RPC milestones) + `detailed_learnings` (MHTML codelabs) streams

**Cross-Platform Unicode Text Normalization (`text_normalization.py`):**
While L0 raw exports in `data/` remain untouched, all L1 pipelines (via Pydantic `@field_validator`s / `normalize_text()` / `normalize_text_list()`) and `generate_jsonld.py` share a single normalization contract before publishing:
- **Unicode NFC (never NFKC)**: Preserves legitimate symbols (`™`, `®`, non-breaking hyphen `‑`), CJK/non-Latin scripts, accented Latin characters, and emoji variation selectors (`U+FE0F`).
- **Context-aware `Cf` stripping**: Unconditionally removes BOM (`U+FEFF`), ZWSP (`U+200B`), soft hyphen (`U+00AD`), word joiner (`U+2060`), bidi controls, **any run of 2+ consecutive `Cf` characters** (such as vendor ZWJ/ZWNJ steganographic watermarks), and stray `U+200C`/`U+200D` outside valid emoji ZWJ sequences or Arabic/Persian/Indic/Sinhala orthographic contexts.
- **Control & whitespace hygiene**: Strips disallowed `Cc` controls (allowing `\n`/`\r`/`\t` only on multiline fields), `Zl`/`Zp` separators, and `U+FFFD`; converts non-ASCII `Zs` spaces (e.g., `U+00A0` NBSP) to ASCII spaces and collapses redundant whitespace on single-line fields.
- **AWS raw-title ID stability**: `update_aws_skills.py` passes the **raw** CSV `Title` to `generate_badge_id()` so existing AWS IDs and `retired_urls.json` entries stay stable, while normalizing display titles **before** stripping `[RETIRED]` / `[RETIRING - YYYY-MM-DD]` prefixes (fixing cases where invisible characters blocked prefix removal). Note that providers whose IDs hash the normalized title (e.g., `linkedin-certifications`) may rotate an ID when a raw title contained NBSP or redundant spaces.

### L2_published - Archives & Linked Data
- **Archive files**: `{platform}-complete.md` (all records), `{platform}-index.md` (summary)
- **Cross-platform (`generate_jsonld.py`)**: Generated directly from normalized L1 records (`for_validation/*.json`) rather than reconstructed from Markdown archive tables:
  - `credentials.jsonld`: Full Schema.org `ProfilePage` / `EducationalOccupationalCredential` graph preserving `sourceRecordId`, deterministic `sourceHash`, full ISO-8601 dates + `datePrecision`, structured issuers/skills, per-record `retrievedAt` / `retrievalMethod`, retirement metadata, `evidenceLevel`, `verificationStatus`, `assertionCheckStatus`, `verificationUrlKind`, and TTL-cached `lastVerifiedAt` / `assertionCheckedAt` / `assertionHttpStatus` (`data/active_verifications.json`).
  - `credentials.feed.json`: Minified compact JSON feed (`schemaVersion: "2.0"`) with globally unique `id` (`<platform>:<sourceRecordId>` with deterministic collision disambiguation), optional cross-provider `claimId`, `snapshotId`, `previousSnapshotId`, SHA-256 `contentHash`, `previousContentHash`, `compatibilityPolicy`, `countsByPlatform`, and lean credential records for token-efficient AI and programmatic ingestion.
  - `credentials.ndjson`: Streaming newline-delimited JSON feed (one compact record per line) for streaming parsers, `jq`, and RAG chunking.
  - `credentials.feed.schema.json`: Versioned Draft-07 JSON Schema with shared `#/$defs/credentialRecord` and `#/$defs/deltaFeed` (including `#/$defs/deltaUpdateRecord`, `#/$defs/removedRecord`, and `#/$defs/platformDeltaSummary`) definitions plus explicit SemVer compatibility policy for external consumers.
  - `credentials.delta.json`: Incremental semantic diff (`$schema`, `added`, `updated`, `removed`, `retiredIds`, `reinstatedIds`, `unchangedCount`, `metadataRefreshedCount`, `summaryByPlatform`) comparing the current snapshot against the prior `credentials.feed.json` keyed by `id` and semantic fields. Volatile `retrievedAt`-only refreshes are excluded from `updated[]` and tracked under `metadataRefreshedCount`, while substantive updates include `changedFields`.
  - `credentials.changelog.ndjson`: Bounded rolling NDJSON changelog (up to the latest 20 non-empty `changed: true` delta snapshots) for multi-run incremental catch-up without repository bloat.

### L3_display - Display Metrics
- **README.md**: Human-readable summary with metrics tables and direct structured feed documentation/links
- **llms.txt**: LLM-friendly index with archive links and structured feed references (`credentials.jsonld`, `credentials.feed.json`, `credentials.ndjson`, `credentials.feed.schema.json`, `credentials.delta.json`, `credentials.changelog.ndjson`)
- **llms-full.txt**: Consolidated context referencing all structured feeds, schema contract, delta feed, and rolling changelog
- **Metrics**: Platform-specific counts (total, active, retired, by category, etc.)

## Cross-Artifact Validation

The `cross_artifact_validator.py` validates that record counts flow correctly across layers using **manifest-declared transforms** (not hardcoded tolerances), alongside strict L1-to-L2 provenance hash parity, published schema conformance (`feed_schema_valid`), snapshot integrity (`feed_snapshot_integrity`), delta parity (`feed_delta_parity`), rolling changelog validity (`feed_changelog_valid`), and **public text hygiene** (`public_text_hygiene_*` via `validate_public_text_hygiene()`, which scans `credentials.ndjson`, `credentials.jsonld`, `credentials.feed.json`, `llms.txt`, and `llms-full.txt` using the exact same `find_disallowed_invisible_chars()` rules from `text_normalization.py` so normalization and validation cannot drift).

### Validation Rules (from manifest)

| Comparison | Transform | Expected Relationship |
|------------|-----------|----------------------|
| L0 → L1 | `extract_achievements_dedupe_by_id` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `parse_csv_combine_retired_flags` | L1 = L0 (rows preserved) |
| L0 → L1 | `extract_milestone_badges_dedupe` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `parse_mhtml_codelabs` | L1 ≤ L0 (deduplication) |
| L0 → L1 | `1:1_pass_through` | L1 = L0 |
| L1 → L2 | `combine_streams` | L2 = sum(L1 streams) |
| L1 → L2 | `split_streams` | L2 = L1 per stream |
| L1 → L3 | `compute_display_metrics` | L3 derived from L0/L1 |
| L1 → L3 | `count_streams_separately` | L3 = sum(L1 streams) |

### Staged, Fail-Closed Publication Boundary
Both pipeline-level updates and full cross-artifact publication enforce fail-closed atomicity:
1. **Provider Pipeline Transaction (`PublicationTransaction` in `pipeline_base.py`)**:
   - Enriches L1 records with `source_platform`, `source_record_id`, and `source_hash` inside `persist_validation()`.
   - Writes validation JSONs, archive markdown files, `README.md`, baselines, and synced fixtures via same-directory temporary files and `os.replace`, rolling back all targets on failure.
2. **Whole-Portfolio Staging & Schema Gate (`publish_staged.py`)**:
   - Copies repository inputs into a repo-local staging directory on the same filesystem, runs the pipeline (or assertion probing) and `generate_jsonld.py` / `generate_llms_txt.py` / `generate_llms_full.py` in staging, validates via `validate_staged_schemas()` (`credentials.feed.json`, `credentials.delta.json`, `credentials.ndjson`, and `credentials.changelog.ndjson` against `credentials.feed.schema.json`), `cross_artifact_validator.py --mode strict`, `validate_manifest.py`, and `scripts/verify_baseline.py`, and atomically promotes public artifacts, archives, baselines, and fixtures only after all active checks pass.
   - `promote_staged_artifacts()` also re-enforces `validate_staged_schemas()` before committing promoted files in two-phase CI runs (`--promote-stage`) unless `--skip-validation` is explicitly passed.
   - **Workflow Recovery Compatibility**: CI workflows invoke `publish_staged.py --stage-only` followed by individually commentable validation steps inside `.staging_ci` and `--promote-stage`, so temporarily disabling checks in `.github/workflows/*.yml` to regenerate clean `for_validation/*-baseline.json` files after local corruption remains fully supported.

## Content Fingerprint Schema Architecture

### Overview
The content loss guard uses **provider-specific fingerprint schemas** (defined in `models/fingerprint_schemas.py`) to compute stable content hashes for credential records. This replaces the legacy global `VOLATILE_FIELDS` exclusion approach with a declarative, per-platform schema system.

### Schema-Driven Hashing
Each platform declares a fingerprint schema specifying exactly which fields constitute the "semantic content" of a credential:

```python
FINGERPRINT_SCHEMAS = {
    "microsoft-learn": {
        "fields": ["title", "grantedOn", "category", "verify_url"],
        "canonical_issuer": "Microsoft",
        "id_field": "id",
    },
    "credly": {
        "fields": ["title", "date", "issuer_name", "type", "verify_url"],
        "id_field": "id",
    },
    # ... other platforms
}
```

**Fields included in hash** (per platform):

| Platform | Fields Hashed |
|----------|---------------|
| microsoft-learn | title, grantedOn, category, verify_url (+ canonical issuer: Microsoft) |
| credly | title, date, issuer_name, type, verify_url |
| aws-skills | title, date, issuer_name, type, verify_url |
| google-skills | title, date, issuer_name, type, verify_url |
| linkedin-certifications | title, issued, authority, verify_url |
| google-developer (public) | title, description, source (+ canonical issuer: Google) |
| google-developer (detailed) | title, description, source (+ canonical issuer: Google) |

### Schema Version Migration
- **Current version**: `3` (defined in `CURRENT_FINGERPRINT_SCHEMA_VERSION`; v3 removed `retired` from semantic content fields because retirement status is applied post-loss-guard as enrichment metadata)
- **Migration behavior**: When baseline schema version doesn't match current, `load_baseline()` returns `None`, triggering clean regeneration on next pipeline run
- **Baseline format**: Stores `"fingerprint_schema_version": 3` in all regenerated baseline JSON files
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

The following fields are included in the JSON-LD and compact feed output for retired credentials:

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
| `verificationStatus` | string | `"assertion_verified"`, `"source_verified"`, `"unverified"`, `"retired"`, `"expired"`, `"unknown"` | Pragmatic status separating fresh HTTP-confirmed assertions (`"assertion_verified"`) from API/scrape retrieval without a fresh passing probe (`"source_verified"`); retirement/expiration take strict precedence |
| `assertionCheckStatus` | string | `"alive"`, `"stale"`, `"dead"`, `"unchecked"`, `"not_applicable"` | Orthogonal HTTP assertion probe status for `credential_assertion` URLs |
| `lastVerifiedAt` | string \| null | ISO-8601 UTC timestamp or `null` | Last time an independent assertion endpoint returned `2xx` within the active TTL |
| `assertionCheckedAt` | string \| null | ISO-8601 UTC timestamp or `null` | Timestamp of the most recent HTTP assertion probe (even when `stale` or `dead`) |
| `assertionHttpStatus` | integer \| null | HTTP status code or `null` | HTTP status returned by the most recent assertion probe, if recorded |

- **Cache File (`data/active_verifications.json`)**: Maps assertion URLs (`evidenceLevel == "issuer_credential"` and `verificationUrlKind == "credential_assertion"`) to `{ "last_verified_at", "http_status", "alive", "method" }` using a 30-day default TTL.
- **JSON-LD Integration (`generate_jsonld.py`)**: Reads `data/active_verifications.json` on regeneration; when a non-retired, non-expired `credential_assertion` URL has `alive: true` within the 30-day TTL, `generate_jsonld.py` sets `assertionCheckStatus: "alive"`, populates `lastVerifiedAt` / `assertionCheckedAt` / `assertionHttpStatus`, and promotes `verificationStatus` to `"assertion_verified"`. Unchecked, stale, or dead API/scrape assertions remain `"source_verified"` with `lastVerifiedAt: null`.
- **Scheduled Probing (`.github/workflows/verify_assertions.yml`)**: Runs weekly (Sundays `03:00 UTC`) with rate-limited async `HEAD` probes (falling back to `GET` on `{400, 403, 404, 405, 501}`), then regenerates `credentials.jsonld` and runs strict cross-artifact validation.

## Manifest Schema

```yaml
version: 1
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
      output_streams: [...]
    L2_published:
      source_layer: "L1_normalized"
      artifacts: [...]
      transforms: {...}
    L3_display:
      source_layer: "L1_normalized"
      metrics: [...]
      artifacts: [...]
```

## Running Validation

```bash
# Validate manifest schema and artifact consistency
uv run python validate_manifest.py

# Full cross-artifact validation (requires pipeline outputs)
uv run python cross_artifact_validator.py --mode strict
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

### Cross-Platform
- `credentials.jsonld` - L1-sourced Schema.org `ProfilePage` / `EducationalOccupationalCredential` graph
- `credentials.feed.json` - Minified compact JSON machine feed (`schemaVersion: "2.0"`, `snapshotId`, `previousSnapshotId`, `contentHash`, `compatibilityPolicy`, `countsByPlatform`, globally unique `id` + optional `claimId` + lean records)
- `credentials.ndjson` - Streaming newline-delimited JSON machine feed (one compact record per line)
- `credentials.feed.schema.json` - Published Draft-07 JSON Schema (`#/$defs/credentialRecord`, `#/$defs/deltaFeed`) and SemVer compatibility contract
- `credentials.delta.json` - Incremental changelog/delta feed (`$schema`, `changed`, `added`, `updated` with `changedFields`, `removed`, `retiredIds`, `reinstatedIds`, `unchangedCount`, `metadataRefreshedCount`, `summaryByPlatform`) against prior snapshot
- `credentials.changelog.ndjson` - Bounded NDJSON rolling changelog (up to 20 recent non-empty delta snapshots) for multi-run catch-up
- `data/active_verifications.json` - Persistent 30-day TTL cache of HTTP assertion probe results
- `README.md` - Human-readable dashboard linking all machine feeds
- `llms.txt` - LLM index with archive links and machine feed references
- `llms-full.txt` - Consolidated context with machine feed references

## Machine Feed Contract & Compatibility Policy

- **Versioning (`schemaVersion`)**: Follows `major.minor` semantics (`"2.0"`). Additive optional top-level or credential properties preserve `2.x` compatibility; removing/renaming required fields, changing field types incompatibly, or altering `id`/`sourceRecordId` identity semantics requires a major version bump (`"3.0"`).
- **Identity & Linking Guarantee**: Each item's `id` is globally unique across all platforms and duplicate observations; `sourceRecordId` preserves the untouched provider-native identifier; optional `claimId` links cross-provider observations of the same achievement without auto-merging records. `compute_claim_id()` uses `normalize_claim_key_text()` (NFC + `casefold()`, preserving Unicode alphanumerics and combining marks) so ASCII titles retain exact legacy parity while non-ASCII titles (e.g., CJK, Cyrillic, Arabic, accented Latin) produce distinct claim keys instead of collapsing.
- **Incremental Polling**: Consumers can inspect `changed`, `snapshotId`, `previousSnapshotId`, `contentHash`, `metadataRefreshedCount`, `retiredIds`, `reinstatedIds`, and `summaryByPlatform` in `credentials.delta.json` (plus `previousContentHash`) or catch up across missed runs via `credentials.changelog.ndjson` before fetching the full `credentials.feed.json`, applying only substantive `added`, `updated` (with `changedFields`), and `removed` entries keyed by `id` while ignoring volatile `retrievedAt`-only refreshes.

## Version History

- **v1.0** (2025): Initial 4-layer architecture with 6 platforms, manifest-driven validation
- **v1.1** (2026): Published `credentials.feed.schema.json`, `credentials.delta.json`, deterministic `snapshotId`/`contentHash`, globally unique feed `id`s, and explicit `datePrecision` metadata
- **v1.2** (2026): Added automated pre-promotion JSON Schema validation in `publish_staged.py` (`validate_staged_schemas`) using shared `#/$defs/credentialRecord` and `#/$defs/deltaFeed` definitions, plus semantic delta optimization (`metadataRefreshedCount`, volatile `retrievedAt` suppression, `changedFields`, and `summaryByPlatform`)
- **v1.3** (2026): Bumped compact feed contract to `schemaVersion: "1.1"` with `previousSnapshotId` on `credentials.feed.json`, optional cross-provider `claimId` linking, explicit `retiredIds`/`reinstatedIds` lifecycle lists in `credentials.delta.json`, and bounded rolling `credentials.changelog.ndjson` (20-snapshot ring buffer)
- **v2.0** (2026): Breaking provenance contract bump (`schemaVersion: "2.0"`) splitting `verificationStatus: "verified"` into `"assertion_verified"` (fresh HTTP `2xx` probe) vs `"source_verified"` (API/scrape retrieval without fresh passing probe), adding required `assertionCheckStatus` (`alive | stale | dead | unchecked | not_applicable`) plus `assertionCheckedAt` and `assertionHttpStatus`, and adding `404` to `verify_assertions.py` `HEAD -> GET` fallback
- **v2.1** (2027): Added reusable L1 Unicode text normalization (`text_normalization.py` using NFC + context-aware `Cf` stripping while leaving L0 exports untouched), AWS raw-title ID stability with pre-prefix normalization, Unicode-aware `compute_claim_id()` hashing (`normalize_claim_key_text()`), and strict `validate_public_text_hygiene()` checks in `cross_artifact_validator.py`
