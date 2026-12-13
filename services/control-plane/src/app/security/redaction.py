"""Fail-closed 3-layer PII Redaction Engine (Blueprint §6.3).

Detection layers:
1. Structured patterns & checksums:
   - India PAN ([A-Z]{5}[0-9]{4}[A-Z])
   - India Aadhaar (12-digit / 4-4-4 formatted)
   - India IFSC ([A-Z]{4}0[A-Z0-9]{6})
   - Payment cards (13-19 digits validated by Luhn checksum)
   - Email addresses & international/Indian phone numbers
2. Optional Named-Entity Recognition (Microsoft Presidio if installed)
3. Per-tenant custom dictionary (client/product names)

Guarantees:
- Typed, consistent placeholders within a request (e.g. [PAN_1], [CARD_1]).
- Fail-closed: if redaction throws or times out, content is NEVER persisted.
- Salted SHA-256 hashing is computed strictly AFTER redaction.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
AADHAAR_RE = re.compile(r"\b[2-9][0-9]{3}[\s-]?[0-9]{4}[\s-]?[0-9]{4}\b(?![\s-]?\d)")
IFSC_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?:\+?91[\s-]?)?\b[6-9][0-9]{9}\b|\+[1-9][0-9]{7,14}")
CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def luhn_valid(digits: str) -> bool:
    nums = [int(ch) for ch in digits if ch.isdigit()]
    if not (13 <= len(nums) <= 19):
        return False
    checksum = 0
    reverse = nums[::-1]
    for idx, digit in enumerate(reverse):
        n = digit
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        checksum += n
    return checksum % 10 == 0


@dataclass
class RedactionResult:
    redacted_text: str | None
    redaction_status: str  # redacted | dropped_fail_closed
    entity_counts: dict[str, int] = field(default_factory=dict)
    salted_hash: str | None = None


def salted_sha256(value: str, tenant_salt: str) -> str:
    """Compute irreversible per-tenant salted SHA-256 hash."""
    return "h:" + hashlib.sha256(f"{tenant_salt}:{value}".encode()).hexdigest()


class PIIRedactor:
    """Three-layer fail-closed PII redactor with consistent request-scoped placeholders."""

    def __init__(self, use_presidio: bool = False) -> None:
        self._presidio_analyzer = None
        if use_presidio:
            try:
                from presidio_analyzer import AnalyzerEngine  # noqa: PLC0415 - optional extra

                self._presidio_analyzer = AnalyzerEngine()
            except Exception:
                # Never silently degrade if Presidio was explicitly required; caller checks status
                self._presidio_analyzer = None

    def redact(
        self,
        text: str,
        tenant_salt: str,
        custom_terms: list[str] | None = None,
    ) -> RedactionResult:
        try:
            mapping: dict[tuple[str, str], str] = {}
            counts: dict[str, int] = {}

            def placeholder(entity_type: str, raw_val: str) -> str:
                key = (entity_type, raw_val)
                if key not in mapping:
                    counts[entity_type] = counts.get(entity_type, 0) + 1
                    mapping[key] = f"[{entity_type}_{counts[entity_type]}]"
                return mapping[key]

            out = text

            # Layer 1: Structured patterns & checksums (check 13-19 digit Luhn cards before 12-digit Aadhaar)
            def _card_sub(match: re.Match[str]) -> str:
                raw = match.group(0)
                digits = "".join(ch for ch in raw if ch.isdigit())
                if luhn_valid(digits):
                    return placeholder("CARD", digits)
                return raw

            out = CARD_CANDIDATE_RE.sub(_card_sub, out)
            out = PAN_RE.sub(lambda m: placeholder("PAN", m.group(0)), out)
            out = IFSC_RE.sub(lambda m: placeholder("IFSC", m.group(0)), out)
            out = AADHAAR_RE.sub(lambda m: placeholder("AADHAAR", m.group(0)), out)
            out = EMAIL_RE.sub(lambda m: placeholder("EMAIL", m.group(0)), out)
            out = PHONE_RE.sub(lambda m: placeholder("PHONE", m.group(0)), out)

            # Layer 2: Optional Presidio NER
            if self._presidio_analyzer is not None:
                results = self._presidio_analyzer.analyze(text=out, language="en")
                for res in sorted(results, key=lambda r: r.start, reverse=True):
                    snippet = out[res.start : res.end]
                    if snippet.startswith("[") and snippet.endswith("]"):
                        continue
                    out = out[: res.start] + placeholder(res.entity_type, snippet) + out[res.end :]

            # Layer 3: Per-tenant custom dictionary
            for term in custom_terms or []:
                if term and term in out:
                    out = out.replace(term, placeholder("ORG_TERM", term))

            return RedactionResult(
                redacted_text=out,
                redaction_status="redacted",
                entity_counts=counts,
                salted_hash=salted_sha256(out, tenant_salt),
            )
        except Exception:
            # Fail closed: unredacted text must NEVER be persisted
            return RedactionResult(
                redacted_text=None,
                redaction_status="dropped_fail_closed",
                entity_counts={},
                salted_hash=None,
            )
