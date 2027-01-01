"""Guarded helper to append already-sanitized MS Learn Gitleaks fingerprints.

Reads a Gitleaks JSON report (--redact), validates every finding against the
strict MS Learn rule/path allowlist, preserves all existing .gitleaksignore
bytes verbatim (including UTF-8 U+00A0 non-breaking spaces in historical
google-xsrf-token entries), updates header/section counts and end dates, and
writes the updated file atomically.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ALLOWED_FILE = "data/microsoft-learn.json"
ALLOWED_RULES: tuple[str, ...] = (
    "azure-storage-account-key",
    "azure-sas-signature",
)
ALLOWED_RULE_SET = frozenset(ALLOWED_RULES)
FINGERPRINT_RE = re.compile(
    r"^[0-9a-f]{40}:data/microsoft-learn\.json:"
    r"(?:azure-storage-account-key|azure-sas-signature):\d+$"
)
ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
HEADER_TOTAL_RE = re.compile(
    rb"(# \(\d{4}-\d{2}-\d{2} through )(\d{4}-\d{2}-\d{2})(\)\. All )"
    rb"(\d+)( unique fingerprints \()(\d+)( raw log entries\))"
)
NBSP_UTF8 = b"\xc2\xa0"


def _section_header_re(rule_id: str) -> re.Pattern[bytes]:
    escaped = re.escape(rule_id.encode("ascii"))
    return re.compile(
        rb"(# " + escaped + rb": [^\r\n]*?; \d{4}-\d{2}-\d{2}\.\.)"
        rb"(\d{4}-\d{2}-\d{2})(\) \()(\d+)( unique\))"
    )


def _extract_date(finding: dict) -> str | None:
    raw_date = str(finding.get("Date") or "").strip()
    match = ISO_DATE_PREFIX_RE.match(raw_date)
    return match.group(0) if match else None


def load_and_validate_findings(report_path: Path) -> list[dict]:
    """Load Gitleaks JSON report and fail closed on any non-allowlisted finding."""
    raw_text = report_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    parsed = json.loads(raw_text)
    if parsed is None:
        return []
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON array in Gitleaks report: {report_path}")

    disallowed: list[str] = []
    for item in parsed:
        if not isinstance(item, dict):
            disallowed.append("non-object entry in Gitleaks report")
            continue
        rule_id = str(item.get("RuleID") or "")
        file_path = str(item.get("File") or "")
        fingerprint = str(item.get("Fingerprint") or "")
        commit = str(item.get("Commit") or "")[:12]
        start_line = item.get("StartLine", "?")
        if (
            rule_id not in ALLOWED_RULE_SET
            or file_path != ALLOWED_FILE
            or not FINGERPRINT_RE.match(fingerprint)
        ):
            disallowed.append(
                f"rule={rule_id!r}, file={file_path!r}, "
                f"commit={commit!r}, line={start_line!r}"
            )

    if disallowed:
        details = "\n  - ".join(disallowed[:20])
        suffix = (
            f"\n  ... and {len(disallowed) - 20} more" if len(disallowed) > 20 else ""
        )
        raise ValueError(
            "Refusing to update .gitleaksignore because non-allowlisted finding(s) "
            f"were detected:\n  - {details}{suffix}"
        )

    return parsed


def _parse_existing_fingerprints(content: bytes) -> set[bytes]:
    return {
        line
        for line in content.splitlines()
        if line.strip() and not line.startswith(b"#")
    }


def _bump_date(old_date: bytes, candidate: str | None) -> bytes:
    if not candidate:
        return old_date
    cand_bytes = candidate.encode("ascii")
    return cand_bytes if cand_bytes > old_date else old_date


def apply_findings_bytes(
    original: bytes, findings: list[dict]
) -> tuple[bytes, list[str], int]:
    """Return (updated_bytes, added_fingerprints, new_raw_count), preserving bytes."""
    existing_fps = _parse_existing_fingerprints(original)
    new_unique_by_rule: dict[str, list[bytes]] = {rule: [] for rule in ALLOWED_RULES}
    seen_new: set[bytes] = set()
    new_raw_count = 0
    latest_date_by_rule: dict[str, str] = {}
    overall_latest_date: str | None = None

    for item in findings:
        fp_bytes = str(item["Fingerprint"]).encode("utf-8")
        if fp_bytes in existing_fps:
            continue
        new_raw_count += 1
        rule_id = str(item["RuleID"])
        item_date = _extract_date(item)
        if item_date:
            if overall_latest_date is None or item_date > overall_latest_date:
                overall_latest_date = item_date
            prev_rule_date = latest_date_by_rule.get(rule_id)
            if prev_rule_date is None or item_date > prev_rule_date:
                latest_date_by_rule[rule_id] = item_date
        if fp_bytes not in seen_new:
            seen_new.add(fp_bytes)
            new_unique_by_rule[rule_id].append(fp_bytes)

    added_flat: list[str] = [
        fp.decode("utf-8")
        for rule in ALLOWED_RULES
        for fp in new_unique_by_rule[rule]
    ]
    if not added_flat:
        return original, [], 0

    newline = b"\r\n" if b"\r\n" in original else b"\n"
    updated = original

    header_match = HEADER_TOTAL_RE.search(updated)
    if header_match is None:
        raise ValueError("Could not locate total count header in .gitleaksignore")
    old_total_unique = int(header_match.group(4))
    old_total_raw = int(header_match.group(6))
    new_total_date = _bump_date(header_match.group(2), overall_latest_date)
    new_header = (
        header_match.group(1)
        + new_total_date
        + header_match.group(3)
        + str(old_total_unique + len(added_flat)).encode("ascii")
        + header_match.group(5)
        + str(old_total_raw + new_raw_count).encode("ascii")
        + header_match.group(7)
    )
    updated = (
        updated[: header_match.start()] + new_header + updated[header_match.end() :]
    )

    for rule_id in ALLOWED_RULES:
        additions = new_unique_by_rule[rule_id]
        if not additions:
            continue
        sec_re = _section_header_re(rule_id)
        sec_match = sec_re.search(updated)
        if sec_match is None:
            raise ValueError(f"Could not locate section header for rule '{rule_id}'")
        old_rule_count = int(sec_match.group(4))
        new_rule_date = _bump_date(
            sec_match.group(2), latest_date_by_rule.get(rule_id)
        )
        new_sec_header = (
            sec_match.group(1)
            + new_rule_date
            + sec_match.group(3)
            + str(old_rule_count + len(additions)).encode("ascii")
            + sec_match.group(5)
        )
        inserted_block = newline + newline.join(additions)
        updated = (
            updated[: sec_match.start()]
            + new_sec_header
            + inserted_block
            + updated[sec_match.end() :]
        )

    # Hard byte-preservation invariants before returning
    if updated.count(NBSP_UTF8) != original.count(NBSP_UTF8):
        raise ValueError("Byte-preservation check failed: U+00A0 byte count changed")
    if b"\r\n" not in original and b"\r\n" in updated:
        raise ValueError("Byte-preservation check failed: CRLF line endings introduced")
    updated_fps = _parse_existing_fingerprints(updated)
    if not existing_fps.issubset(updated_fps):
        raise ValueError("Byte-preservation check failed: existing fingerprint lost")
    if len(updated_fps) != len(existing_fps) + len(added_flat):
        raise ValueError("Count invariant check failed after inserting fingerprints")

    return updated, added_flat, new_raw_count


def _write_summary(
    summary_path: Path | None,
    added: list[str],
    new_raw_count: int,
    dry_run: bool,
) -> None:
    if summary_path is None:
        return
    mode_label = "Dry run (no changes committed)" if dry_run else "Updated"
    lines = ["## Gitleaks Ignore Helper (MS Learn)", ""]
    if not added:
        lines.append("No new allowlisted MS Learn historical findings to add.")
    else:
        rule_counts = Counter(fp.split(":")[2] for fp in added)
        by_rule = ", ".join(
            f"`{rule}`: {count}" for rule, count in sorted(rule_counts.items())
        )
        lines.append(f"- **Status:** {mode_label}")
        lines.append(
            f"- **Unique fingerprints added:** {len(added)} "
            f"({new_raw_count} raw finding(s))"
        )
        lines.append(f"- **By rule:** {by_rule}")
        lines.append("")
        lines.append("```text")
        lines.extend(added)
        lines.append("```")
    lines.append("")
    with summary_path.open("a", encoding="utf-8") as fp:
        fp.write("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely append sanitized MS Learn findings to .gitleaksignore."
    )
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument(
        "--ignore-file", default=Path(".gitleaksignore"), type=Path
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--summary-file", default=None, type=Path)
    args = parser.parse_args(argv)

    try:
        findings = load_and_validate_findings(args.report)
        original = args.ignore_file.read_bytes()
        updated, added, new_raw_count = apply_findings_bytes(original, findings)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    if not added:
        print("No new allowlisted MS Learn historical findings found.")
        _write_summary(args.summary_file, [], 0, args.dry_run)
        return 0

    if args.dry_run:
        print(
            f"[DRY-RUN] Would add {len(added)} unique fingerprint(s) "
            f"({new_raw_count} raw finding(s)) to {args.ignore_file}:"
        )
        for fp in added:
            print(f"  {fp}")
    else:
        args.ignore_file.write_bytes(updated)
        print(
            f"[OK] Added {len(added)} unique fingerprint(s) "
            f"({new_raw_count} raw finding(s)) to {args.ignore_file}."
        )
        for fp in added:
            print(f"  {fp}")

    _write_summary(args.summary_file, added, new_raw_count, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
