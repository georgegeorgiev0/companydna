"""
CPV catalogue access (official CPV 2008 main vocabulary from CPV2008en.xls).

No embeddings: CPV is hierarchical, so we narrow the ~9 400-code catalogue using
its structure instead. The first 2 digits are the *division* (~45 of them). We let
the LLM pick relevant divisions, then offer only the codes under those branches.
This avoids the free-tier embedding bottleneck entirely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent
XLS_PATH = HERE / "CPV2008en.xls"
_CODE_RE = re.compile(r"^\d{8}-\d$")


@dataclass
class CPVEntry:
    code: str          # full code with check digit, e.g. "45233000-2"
    code8: str         # 8-digit code shown in UI, e.g. "45233000"
    description: str

    @property
    def division(self) -> str:
        return self.code8[:2]


def load_catalog(path: Path = XLS_PATH) -> list[CPVEntry]:
    raw = pd.read_excel(path, sheet_name="Annex Ia & Ib", header=None, dtype=str)
    out: list[CPVEntry] = []
    for _, r in raw.iterrows():
        code = str(r[0]).strip() if pd.notna(r[0]) else ""
        desc = str(r[1]).strip() if pd.notna(r[1]) else ""
        if _CODE_RE.match(code) and desc:
            out.append(CPVEntry(code=code, code8=code.split("-")[0], description=desc.rstrip(".")))
    if not out:
        raise RuntimeError(f"No CPV codes parsed from {path}")
    return out


class CPVCatalog:
    def __init__(self, entries: list[CPVEntry] | None = None):
        self.entries = entries or load_catalog()
        self._labels = {e.division: "" for e in self.entries}
        for e in self.entries:
            if e.code8.endswith("000000"):  # division-level code, e.g. 45000000
                self._labels[e.division] = e.description

    def divisions(self) -> list[tuple[str, str]]:
        """(2-digit division, division label), sorted."""
        return sorted(self._labels.items())

    def children(self, divisions: list[str]) -> list[CPVEntry]:
        """All codes under the given 2-digit divisions, excluding the bare
        division roots (too generic to bid under)."""
        keep = set(divisions)
        return [e for e in self.entries if e.division in keep and not e.code8.endswith("000000")]
