"""Robust importer for image references that contain hashes but no source file."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.database import (
    HashOnlyReferenceRecord,
    get_hash_only_reference,
    open_database,
    upsert_hash_only_reference,
)


HEX64_PATTERN = re.compile(r"^[0-9a-fA-F]{16}$")
SECTION_PATTERN = re.compile(r"^\[([^]]+)]$")
SIZE_PATTERN = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(B|BYTES?|KB|KIB|MB|MIB|GB|GIB)?$", re.IGNORECASE
)
REQUIRED_FIELDS = frozenset({"filename", "ahash", "dhash", "phash", "whash"})


@dataclass(frozen=True, slots=True)
class ParsedHashReference:
    section: str
    filename: str
    width: int | None
    height: int | None
    mime: str | None
    size_text: str | None
    size_bytes: int | None
    ahash: str
    dhash: str
    phash: str
    whash: str


@dataclass(frozen=True, slots=True)
class HashReferenceFailure:
    section: str
    error: str


@dataclass(frozen=True, slots=True)
class HashReferenceParseResult:
    records: tuple[ParsedHashReference, ...]
    failures: tuple[HashReferenceFailure, ...]


@dataclass(frozen=True, slots=True)
class HashReferenceImportSummary:
    found: int
    imported: int
    updated: int
    skipped: int
    failures: tuple[HashReferenceFailure, ...]

    @property
    def failed(self) -> int:
        return len(self.failures)


def _positive_integer(value: str, field: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a positive integer") from exc
    if parsed < 1:
        raise ValueError(f"{field} must be a positive integer")
    return parsed


def _size_bytes(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    match = SIZE_PATTERN.fullmatch(value.strip())
    if match is None:
        return None
    amount = float(match.group(1))
    unit = (match.group(2) or "B").upper()
    multiplier = {
        "B": 1, "BYTE": 1, "BYTES": 1,
        "KB": 1024, "KIB": 1024,
        "MB": 1024 ** 2, "MIB": 1024 ** 2,
        "GB": 1024 ** 3, "GIB": 1024 ** 3,
    }[unit]
    return int(round(amount * multiplier))


def _build_record(section: str, values: dict[str, str]) -> ParsedHashReference:
    if not section.isdigit() or int(section) < 1:
        raise ValueError("section name must be a positive number")
    missing = sorted(REQUIRED_FIELDS - values.keys())
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")
    filename = values["filename"]
    if not filename:
        raise ValueError("filename must not be empty")
    hashes: dict[str, str] = {}
    for name in ("ahash", "dhash", "phash", "whash"):
        value = values[name]
        if HEX64_PATTERN.fullmatch(value) is None:
            raise ValueError(f"{name} must be exactly 16 hexadecimal characters")
        hashes[name] = value.lower()
    width = _positive_integer(values["width"], "width") if values.get("width") else None
    height = _positive_integer(values["height"], "height") if values.get("height") else None
    size_text = values.get("size") or None
    return ParsedHashReference(
        section=section,
        filename=filename,
        width=width,
        height=height,
        mime=values.get("mime") or None,
        size_text=size_text,
        size_bytes=_size_bytes(size_text),
        ahash=hashes["ahash"],
        dhash=hashes["dhash"],
        phash=hashes["phash"],
        whash=hashes["whash"],
    )


def parse_hash_reference_text(text: str) -> HashReferenceParseResult:
    """Parse all blocks, isolating malformed blocks from valid records."""
    blocks: list[tuple[str, list[tuple[int, str]]]] = []
    current_section: str | None = None
    current_lines: list[tuple[int, str]] = []
    failures: list[HashReferenceFailure] = []

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        section_match = SECTION_PATTERN.fullmatch(stripped)
        if section_match is not None:
            if current_section is not None:
                blocks.append((current_section, current_lines))
            current_section = section_match.group(1)
            current_lines = []
            continue
        if current_section is None:
            failures.append(
                HashReferenceFailure(
                    section=f"line {line_number}",
                    error="content appears before the first section",
                )
            )
            continue
        current_lines.append((line_number, raw_line))
    if current_section is not None:
        blocks.append((current_section, current_lines))

    records: list[ParsedHashReference] = []
    for section, lines in blocks:
        values: dict[str, str] = {}
        try:
            for line_number, raw_line in lines:
                if "=" not in raw_line:
                    raise ValueError(f"line {line_number} must use key=value")
                key, value = raw_line.split("=", 1)
                normalized_key = key.strip().casefold()
                if not normalized_key:
                    raise ValueError(f"line {line_number} has an empty key")
                if normalized_key in values:
                    raise ValueError(f"duplicate field: {normalized_key}")
                values[normalized_key] = value.strip()
            records.append(_build_record(section, values))
        except ValueError as error:
            failures.append(HashReferenceFailure(section=section, error=str(error)))
    return HashReferenceParseResult(tuple(records), tuple(failures))


def parse_hash_reference_file(file_path: str | Path) -> HashReferenceParseResult:
    return parse_hash_reference_text(Path(file_path).read_text(encoding="utf-8-sig"))


def _identity(source_file: str, filename: str) -> str:
    return hashlib.sha256(f"{source_file}\0{filename}".encode("utf-8")).hexdigest()


def import_hash_references(
    reference_dir: str | Path,
    database_path: str | Path,
    *,
    filename: str = "image_hashes.txt",
) -> HashReferenceImportSummary:
    root = Path(reference_dir)
    source = root / filename
    if not source.is_file():
        return HashReferenceImportSummary(0, 0, 0, 0, ())
    parsed = parse_hash_reference_file(source)
    imported = 0
    updated = 0
    skipped = 0
    source_file = source.relative_to(root).as_posix()

    with open_database(database_path) as connection:
        for item in parsed.records:
            identity = _identity(source_file, item.filename)
            existing = get_hash_only_reference(connection, identity)
            comparable = (
                item.filename, item.width, item.height, item.mime, item.size_text,
                item.size_bytes, item.ahash, item.dhash, item.phash, item.whash,
                source_file,
            )
            if existing is not None:
                stored = tuple(existing[name] for name in (
                    "filename", "width", "height", "mime", "supplied_size_text",
                    "supplied_size_bytes", "ahash", "dhash", "phash", "whash",
                    "source_file",
                ))
                if stored == comparable:
                    skipped += 1
                    continue
            upsert_hash_only_reference(
                connection,
                HashOnlyReferenceRecord(
                    identity=identity, filename=item.filename, width=item.width,
                    height=item.height, mime=item.mime,
                    supplied_size_text=item.size_text,
                    supplied_size_bytes=item.size_bytes, ahash=item.ahash,
                    dhash=item.dhash, phash=item.phash, whash=item.whash,
                    source_file=source_file,
                    imported_at=datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
            if existing is None:
                imported += 1
            else:
                updated += 1
    return HashReferenceImportSummary(
        found=len(parsed.records) + len(parsed.failures),
        imported=imported,
        updated=updated,
        skipped=skipped,
        failures=parsed.failures,
    )
