"""OKF v0.3 bundle validator and static manifest generator."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

VALID_STATUSES = {"draft", "stable", "deprecated"}
VALID_TRUST_TIERS = {"human-reviewed", "machine-confirmed", "unverified"}
VALID_ACTOR_PREFIXES = ("human:", "agent:", "process:", "team:")
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
FOOTNOTE_DEF_RE = re.compile(r"^\[\^([^\]]+)\]:", re.MULTILINE)
FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]]+)\](?!:)")
LOG_DATE_HEADING_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})\b", re.MULTILINE)
BIGQUERY_URI_RE = re.compile(r"bigquery://[^\s`)\"']+")


@dataclass
class ValidationResult:
    """Validation errors and static manifest payload for an OKF v0.3 bundle."""

    errors: list[str]
    manifest: dict[str, Any]


def _parse_iso_dt(value: Any, field_name: str, rel_path: str, errors: list[str]) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc)
            if value.tzinfo is not None
            else value.replace(tzinfo=timezone.utc)
        )
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if not isinstance(value, str):
        errors.append(f"{rel_path}: {field_name} must be an ISO-8601 string.")
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        errors.append(f"{rel_path}: invalid ISO-8601 timestamp in {field_name}: {value!r}")
        return None


def _parse_iso_date(value: Any, field_name: str, rel_path: str, errors: list[str]) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        errors.append(f"{rel_path}: {field_name} must be a YYYY-MM-DD date string.")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        errors.append(f"{rel_path}: invalid YYYY-MM-DD date in {field_name}: {value!r}")
        return None


def compute_trust_tier(
    generated_at: datetime | None,
    verified_at: datetime | None,
    verified_by: str | None,
) -> str:
    """Compute OKF v0.3 trust tier (§5.3): human-reviewed, machine-confirmed, or unverified."""
    if (
        generated_at is None
        or verified_at is None
        or verified_at < generated_at
        or not verified_by
    ):
        return "unverified"
    if verified_by.startswith("human:"):
        return "human-reviewed"
    return "machine-confirmed"


def _is_navigation_file(rel_path: str) -> bool:
    return rel_path in {"index.md", "log.md"} or rel_path.endswith("/index.md")


def _check_footnotes(body: str, rel_path: str, errors: list[str]) -> None:
    defs = set(FOOTNOTE_DEF_RE.findall(body))
    refs = set(FOOTNOTE_REF_RE.findall(body))
    for missing in sorted(refs - defs):
        errors.append(f"{rel_path}: footnote reference [^{missing}] has no definition.")
    for unused in sorted(defs - refs):
        errors.append(f"{rel_path}: footnote definition [^{unused}]: is never referenced.")


def _check_log_ordering(body: str, rel_path: str, errors: list[str]) -> None:
    matches = LOG_DATE_HEADING_RE.findall(body)
    if not matches:
        errors.append(f"{rel_path}: log.md must contain at least one '## YYYY-MM-DD' heading.")
        return
    parsed_dates = [date.fromisoformat(m) for m in matches]
    for prev, curr in zip(parsed_dates, parsed_dates[1:]):
        if prev < curr:
            errors.append(
                f"{rel_path}: log.md entries must be ordered newest-first ({prev} before {curr})."
            )


def validate_okf_bundle(
    bundle_dir: Path,
    *,
    require_all_tiers: bool = False,
    reference_date: date | None = None,
) -> ValidationResult:
    """Validate an OKF v0.3 bundle directory and construct its static okf_manifest payload."""
    errors: list[str] = []
    ref_day = reference_date or date.today()

    if not bundle_dir.is_dir():
        return ValidationResult(
            errors=[f"Bundle directory does not exist: {bundle_dir}"],
            manifest={"okf_version": "0.3", "documents": []},
        )

    for required_name in ("index.md", "log.md"):
        if not (bundle_dir / required_name).is_file():
            errors.append(f"Missing required root file: {required_name}")

    md_files = sorted(bundle_dir.rglob("*.md"))
    if not md_files:
        errors.append(f"No markdown files found in {bundle_dir}")

    documents: list[dict[str, Any]] = []
    navigation: list[dict[str, Any]] = []
    tiers_seen: set[str] = set()

    for md_path in md_files:
        rel_path = md_path.relative_to(bundle_dir).as_posix()
        raw_text = md_path.read_text(encoding="utf-8")
        match = FRONTMATTER_RE.match(raw_text)

        if rel_path == "index.md":
            if not match:
                errors.append("index.md: root bundle index must contain YAML frontmatter (§8.1).")
                continue
            fm_raw, body = match.group(1), match.group(2)
            try:
                fm = yaml.safe_load(fm_raw)
            except yaml.YAMLError as err:
                errors.append(f"index.md: invalid YAML frontmatter: {err}")
                continue
            if not isinstance(fm, dict):
                errors.append("index.md: frontmatter must be a YAML mapping.")
                continue
            okf_ver = fm.get("okf_version")
            if okf_ver != "0.3":
                errors.append(f"index.md: okf_version must be string '0.3', got {okf_ver!r}.")
            title = fm.get("title")
            if not isinstance(title, str) or not title.strip():
                errors.append("index.md: missing non-empty 'title'.")
            _check_footnotes(body, rel_path, errors)
            navigation.append({"path": rel_path, "role": "root_index", "title": title or ""})
            continue

        if _is_navigation_file(rel_path):
            if match:
                errors.append(
                    f"{rel_path}: subdirectory index.md and log.md must NOT contain YAML frontmatter (§8)."
                )
            _check_footnotes(raw_text, rel_path, errors)
            if rel_path == "log.md":
                _check_log_ordering(raw_text, rel_path, errors)
            role = "changelog" if rel_path == "log.md" else "directory_index"
            navigation.append({"path": rel_path, "role": role})
            continue

        if not match:
            errors.append(f"{rel_path}: missing YAML frontmatter block.")
            continue

        fm_raw, body = match.group(1), match.group(2)
        try:
            fm = yaml.safe_load(fm_raw)
        except yaml.YAMLError as err:
            errors.append(f"{rel_path}: invalid YAML frontmatter: {err}")
            continue

        if not isinstance(fm, dict):
            errors.append(f"{rel_path}: frontmatter must be a YAML mapping.")
            continue

        if "okf_version" in fm:
            errors.append(
                f"{rel_path}: okf_version is allowed ONLY in root index.md (§8.1)."
            )

        title = fm.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append(f"{rel_path}: missing non-empty 'title'.")

        status = fm.get("status")
        if status not in VALID_STATUSES:
            errors.append(
                f"{rel_path}: status must be one of {sorted(VALID_STATUSES)}, got {status!r}."
            )
            status = "draft"

        superseded_by = fm.get("superseded_by")
        if status == "deprecated":
            if not isinstance(superseded_by, str) or not superseded_by.strip():
                errors.append(f"{rel_path}: deprecated document must specify 'superseded_by'.")
            elif not (bundle_dir / superseded_by).is_file():
                errors.append(
                    f"{rel_path}: superseded_by target does not exist: {superseded_by!r}."
                )

        stale_after_val = fm.get("stale_after")
        stale_date = _parse_iso_date(stale_after_val, "stale_after", rel_path, errors)
        if rel_path.startswith(("policies/", "metrics/")):
            if stale_date is None:
                errors.append(f"{rel_path}: policy/metric document must define 'stale_after'.")

        generated = fm.get("generated")
        if not isinstance(generated, dict) or "at" not in generated:
            errors.append(f"{rel_path}: frontmatter must contain 'generated.at'.")
            generated_at = None
        else:
            generated_at = _parse_iso_dt(generated.get("at"), "generated.at", rel_path, errors)
            gen_by = generated.get("by")
            if gen_by is not None and not str(gen_by).strip().startswith(VALID_ACTOR_PREFIXES):
                errors.append(
                    f"{rel_path}: generated.by must use OKF v0.3 actor scheme {VALID_ACTOR_PREFIXES}, got {gen_by!r}."
                )

        verified = fm.get("verified")
        verified_at = None
        verified_by = None
        if isinstance(verified, dict):
            verified_at = _parse_iso_dt(verified.get("at"), "verified.at", rel_path, errors)
            raw_by = verified.get("by")
            verified_by = str(raw_by).strip() if raw_by is not None and str(raw_by).strip() else None
            if verified_by is not None and not verified_by.startswith(VALID_ACTOR_PREFIXES):
                errors.append(
                    f"{rel_path}: verified.by must use OKF v0.3 actor scheme {VALID_ACTOR_PREFIXES}, got {verified_by!r}."
                )

        trust_tier = compute_trust_tier(generated_at, verified_at, verified_by)
        tiers_seen.add(trust_tier)

        _check_footnotes(body, rel_path, errors)

        raw_lob_scope = fm.get("lob_scope")
        lob_scope: list[str] = []
        if (
            not isinstance(raw_lob_scope, list)
            or len(raw_lob_scope) == 0
            or not all(isinstance(item, str) and item.strip() for item in raw_lob_scope)
        ):
            errors.append(
                f"{rel_path}: lob_scope must be a non-empty list of non-empty strings, got {raw_lob_scope!r}."
            )
        else:
            lob_scope = [item.strip() for item in raw_lob_scope]

        uris = sorted(set(BIGQUERY_URI_RE.findall(raw_text)))
        documents.append(
            {
                "path": rel_path,
                "title": title or "",
                "status": status,
                "trust_tier": trust_tier,
                "superseded_by": superseded_by,
                "stale_after": stale_date.isoformat() if stale_date else None,
                "is_stale": bool(stale_date is not None and stale_date < ref_day),
                "generated_at": (
                    str(generated.get("at"))
                    if isinstance(generated, dict) and generated.get("at") is not None
                    else None
                ),
                "verified_at": (
                    str(verified.get("at"))
                    if isinstance(verified, dict) and verified.get("at") is not None
                    else None
                ),
                "verified_by": verified_by,
                "lob_scope": lob_scope,
                "tags": fm.get("tags", []),
                "bigquery_uris": uris,
            }
        )

    if require_all_tiers:
        missing_tiers = sorted(VALID_TRUST_TIERS - tiers_seen)
        if missing_tiers:
            errors.append(
                f"Bundle missing required OKF v0.3 trust tiers: {', '.join(missing_tiers)}"
            )

    manifest = {
        "okf_version": "0.3",
        "document_count": len(documents),
        "tiers_present": sorted(tiers_seen),
        "navigation": navigation,
        "documents": documents,
    }
    return ValidationResult(errors=errors, manifest=manifest)


def main() -> None:
    """CLI entrypoint for validating an OKF v0.3 bundle and emitting okf_manifest.json."""
    parser = argparse.ArgumentParser(description="Validate an OKF v0.3 bundle.")
    parser.add_argument("bundle_dir", type=Path, help="Path to the OKF v0.3 bundle directory.")
    parser.add_argument(
        "--require-all-tiers",
        action="store_true",
        help="Require all 3 OKF v0.3 trust tiers (human-reviewed, machine-confirmed, unverified).",
    )
    parser.add_argument(
        "--manifest-out",
        type=Path,
        default=None,
        help="Optional output path for static okf_manifest.json.",
    )
    parser.add_argument(
        "--reference-date",
        type=str,
        default="",
        help="Optional ISO YYYY-MM-DD reference date for deterministic stale_after evaluation (defaults to today).",
    )
    args = parser.parse_args()

    ref_date = date.fromisoformat(args.reference_date) if args.reference_date.strip() else None
    result = validate_okf_bundle(
        args.bundle_dir,
        require_all_tiers=args.require_all_tiers,
        reference_date=ref_date,
    )
    if result.errors:
        for err in result.errors:
            sys.stderr.write(f"ERROR: {err}\n")
        sys.exit(1)

    if args.manifest_out is not None:
        args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
        args.manifest_out.write_text(
            json.dumps(result.manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    sys.stdout.write(
        f"OKF v0.3 validation PASSED ({result.manifest['document_count']} docs, "
        f"tiers={','.join(result.manifest['tiers_present'])}).\n"
    )


if __name__ == "__main__":
    main()
