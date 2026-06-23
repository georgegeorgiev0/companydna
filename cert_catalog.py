"""
Certification controlled vocabulary + normalization.

Loads the curated tender-relevant standards from cert_reference.json and maps a
free-text claim (e.g. "DIN EN ISO 9001:2015", "iso/iec 27001:2022") to a single
canonical entry. Mirrors cpv_catalog.py: a small controlled vocabulary the LLM's
extracted claims are validated against, rather than letting the LLM guess IDs.

Unlike CPV there is no official ISO master list (paywalled, ~25k standards), so
this backbone is curated by hand; build_cert_reference.py enriches it from
eCertis with which categories are demanded + national equivalents per country.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
REF_PATH = HERE / "cert_reference.json"
_YEAR_RE = re.compile(r":?\b(?:19|20)\d{2}\b")  # version years, e.g. ":2015"
_NUM_RE = re.compile(r"\d{3,5}")


def _norm(text: str) -> str:
    s = _YEAR_RE.sub(" ", text.lower())
    s = s.replace("/", " ").replace("-", " ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


@dataclass
class Cert:
    id: str
    name: str
    issuer: str
    category: str
    certifiable: bool
    construction_relevant: bool
    aliases: list[str]
    ecertis_evidence_category: str | None
    number: str | None = field(default=None)        # canonical standard number, e.g. "9001"
    match_tokens: list[str] = field(default_factory=list)  # normalized id + aliases


def load_certs(path: Path = REF_PATH) -> list[Cert]:
    raw = json.loads(path.read_text())
    certs: list[Cert] = []
    for r in raw:
        c = Cert(
            id=r["id"], name=r["name"], issuer=r["issuer"], category=r["category"],
            certifiable=r["certifiable"], construction_relevant=r["construction_relevant"],
            aliases=r.get("aliases", []), ecertis_evidence_category=r.get("ecertis_evidence_category"),
        )
        m = _NUM_RE.search(_norm(c.id))
        c.number = m.group(0) if m else None
        c.match_tokens = sorted({_norm(c.id), *(_norm(a) for a in c.aliases)} - {""}, key=len, reverse=True)
        certs.append(c)
    if not certs:
        raise RuntimeError(f"No certs loaded from {path}")
    return certs


class CertCatalog:
    def __init__(self, certs: list[Cert] | None = None):
        self.certs = certs or load_certs()

    def normalize(self, raw: str) -> Cert | None:
        """Map a free-text certification claim to its canonical entry, or None."""
        if not raw or not raw.strip():
            return None
        s = _norm(raw)
        words = set(s.split())
        nums = set(_NUM_RE.findall(s))

        # 1) numeric family — most reliable for ISO/EN (unique numbers).
        for c in self.certs:
            if c.number and c.number in nums:
                return c
        # 2) alias / id text match — for the non-numeric ones (EMAS, SCC, PQ-VOB…).
        for c in self.certs:
            for tok in c.match_tokens:
                if not tok:
                    continue
                if " " in tok:
                    if tok in s:
                        return c
                elif tok in words:
                    return c
        return None

    def by_category(self, category: str) -> list[Cert]:
        return [c for c in self.certs if c.category == category]

    def construction_subset(self) -> list[Cert]:
        return [c for c in self.certs if c.construction_relevant]
