# /// script
# requires-python = ">=3.10"
# dependencies = ["requests>=2.31"]
# ///
"""
Enrich the curated certification list from eCertis (the EU's official database of
certificates/evidence required in public procurement). No Gemini — pure public
HTTP, so it runs even when the Gemini key is rate-limited or out of credit.

eCertis does NOT enumerate ISO numbers. It exposes per-country *evidence
categories* ("Certificate by independent bodies about quality assurance standards
or systems" -> ISO 9001; "...environmental management standards or systems" ->
ISO 14001/EMAS) plus national marks (RAL-GZ 961, approved-operator lists, …).
So this script confirms which curated standards are *demanded* per country and
captures national equivalents — it does not replace the curated names.

Output: cert_enrichment.json next to this script.

Usage:
  uv run build_cert_reference.py                 # default countries: de, nl, at
  uv run build_cert_reference.py --countries de fr it
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import requests

from cert_catalog import load_certs

HERE = Path(__file__).parent
OUT_PATH = HERE / "cert_enrichment.json"
BASE = "https://ec.europa.eu/growth/tools-databases/ecertisrest/"

# Keywords that flag an evidence as a national equivalent / sector mark worth noting.
_NATIONAL_MARK_HINTS = (
    "ral", "gütezeichen", "guetezeichen", "approved economic operators",
    "präqualifikation", "praqualifikation", "berufsgenossenschaft", "vca", "scc",
    "professional register", "official list",
)


def _text(name) -> str:
    """eCertis 'Name' can be a {value,languageID} dict, a list of those, or a str."""
    if isinstance(name, dict):
        return str(name.get("value", "")).strip()
    if isinstance(name, list):
        for item in name:
            if isinstance(item, dict) and item.get("languageID") == "en" and item.get("value"):
                return str(item["value"]).strip()
        return _text(name[0]) if name else ""
    return str(name or "").strip()


def _get(path: str, params: dict | None = None, tries: int = 4):
    for attempt in range(tries):
        try:
            r = requests.get(BASE + path, params=params,
                             headers={"Accept": "application/json"}, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503) and attempt < tries - 1:
                raise requests.HTTPError(f"{r.status_code}")
            r.raise_for_status()
        except (requests.RequestException, ValueError) as e:
            if attempt == tries - 1:
                raise
            wait = 3 * (attempt + 1)
            print(f"[ecertis] {path} failed ({e}); retry in {wait}s", flush=True)
            time.sleep(wait)


def main() -> int:
    ap = argparse.ArgumentParser(description="Enrich cert reference from eCertis.")
    ap.add_argument("--countries", nargs="+", default=["de", "nl", "at"],
                    help="ISO country codes to query (default: de nl at)")
    args = ap.parse_args()

    certs = load_certs()
    # certs that map to an eCertis evidence category we can confirm
    mapped = [c for c in certs if c.ecertis_evidence_category]

    standards: dict[str, dict] = {
        c.id: {"demanded": False, "countries": [], "ecertis_evidence_names": []} for c in mapped
    }
    national_equivalents: dict[str, list[str]] = {}

    for cc in args.countries:
        print(f"[ecertis] fetching evidences for {cc}…", flush=True)
        evidences = _get("evidences", {"nationalEntity": cc}) or []
        names = [_text(e.get("Name")) for e in evidences]
        names = [n for n in names if n]

        for c in mapped:
            cat = (c.ecertis_evidence_category or "").lower()
            hits = [n for n in names if cat and cat in n.lower()]
            if hits:
                standards[c.id]["demanded"] = True
                if cc not in standards[c.id]["countries"]:
                    standards[c.id]["countries"].append(cc)
                for h in hits:
                    if h not in standards[c.id]["ecertis_evidence_names"]:
                        standards[c.id]["ecertis_evidence_names"].append(h)

        marks = sorted({n for n in names if any(h in n.lower() for h in _NATIONAL_MARK_HINTS)})
        if marks:
            national_equivalents[cc] = marks
        time.sleep(0.5)  # be polite to the public endpoint

    out = {
        "generated_from": "eCertis REST API (https://ec.europa.eu/growth/tools-databases/ecertisrest/)",
        "countries": args.countries,
        "note": "eCertis confirms which evidence categories are demanded and lists national "
                "equivalents; ISO names come from the curated cert_reference.json.",
        "standards": standards,
        "national_equivalents": national_equivalents,
    }
    OUT_PATH.write_text(json.dumps(out, indent=2, ensure_ascii=False))
    demanded = [k for k, v in standards.items() if v["demanded"]]
    print(f"\n[ecertis] wrote {OUT_PATH.name}")
    print(f"[ecertis] demanded categories confirmed: {demanded}")
    print(f"[ecertis] national equivalents found: "
          f"{ {cc: len(v) for cc, v in national_equivalents.items()} }")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
