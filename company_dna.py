# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai>=1.0.0",
#   "pydantic>=2.0",
#   "python-dotenv>=1.0",
#   "pandas>=2.0",
#   "xlrd>=2.0",
# ]
# ///
"""
Company DNA PoC — populate the onboarding fields for EU tender matching.

Pipeline (one tool, several Gemini calls):
  1. RESEARCH   — Gemini + Google Search reads public sources -> free-text dossier.
  2. STRUCTURE  — Gemini -> facts, certifications, markets, project types
                  (everything EXCEPT CPV), as typed JSON.
  3. RETRIEVE   — embed the company's capabilities, pull top-k real CPV codes
                  from the official CPV2008en.xls catalogue.
  4. PICK CPV   — Gemini chooses the fitting codes ONLY from those candidates.

Usage:
  export GEMINI_API_KEY=...          # or a .env file next to this script
  uv run company_dna.py "Nordbau Construction GmbH" --website nordbau.de --vat DE123456789
  uv run company_dna.py ... --rebuild-cpv-index     # force re-embed the catalogue
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

from cert_catalog import CertCatalog
from cpv_catalog import CPVCatalog

HERE = Path(__file__).parent
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")


def _is_daily_quota(e: errors.APIError) -> bool:
    return e.code == 429 and "PerDay" in str(getattr(e, "details", "") or e)


def _generate(client: genai.Client, *, contents: str, config: types.GenerateContentConfig, tries: int = 5):
    """generate_content with backoff on transient 429/503. Daily-quota 429s are
    fatal (retrying won't help until tomorrow)."""
    for attempt in range(tries):
        try:
            return client.models.generate_content(model=MODEL, contents=contents, config=config)
        except (errors.ServerError, errors.ClientError) as e:
            if _is_daily_quota(e):
                raise SystemExit(
                    f"\nFree-tier DAILY quota exhausted for {MODEL}. Options:\n"
                    f"  - retry tomorrow,\n"
                    f"  - use a lighter model: GEMINI_MODEL=gemini-2.5-flash-lite uv run company_dna.py …\n"
                    f"  - or enable billing on the API key (removes the 20/day cap)."
                )
            # 403 here is Google's transient "project denied access" abuse-throttle,
            # which clears on its own; 429 (non-daily) and 503 are also transient.
            if e.code not in (403, 429, 503) or attempt == tries - 1:
                raise
            wait = 5 * (attempt + 1)
            print(f"[retry] {e.code}, waiting {wait}s…", file=sys.stderr)
            time.sleep(wait)


# --- Output schema -----------------------------------------------------------

class Fact(BaseModel):
    value: str = Field(description="Extracted value, or 'unknown' if not found.")
    confidence: float = Field(description="0.0-1.0 confidence.")
    source: str = Field(description="Where it came from, e.g. a URL or 'website'.")


class Certification(BaseModel):
    name: str = Field(description="e.g. 'ISO 9001', normalised to the standard number.")
    status: str = Field(description="Always 'claimed' — never treated as verified.")
    confidence: float


class CompanyProfile(BaseModel):
    """Everything except CPV (CPV needs the retrieved catalogue first)."""
    founded: Fact
    headquarters: Fact
    employees: Fact
    revenue: Fact
    locations: Fact
    sector: Fact
    markets: list[str] = Field(description="Countries the company operates in.")
    certifications: list[Certification]
    project_types: list[str] = Field(description="Up to 8 short labels, e.g. 'Fibre rollouts', 'Road & bridge works'.")
    capabilities: str = Field(description="One paragraph describing what the company builds/delivers, for CPV matching.")


class DivisionChoice(BaseModel):
    divisions: list[str] = Field(description="2-digit CPV division codes, e.g. ['45','71'].")


class CPVCode(BaseModel):
    code: str = Field(description="MUST be an exact 8-digit code from the candidate list.")
    label: str
    reason: str = Field(description="Why this CPV fits, in one short clause.")


class CPVSelection(BaseModel):
    cpv_families: list[CPVCode]


# --- Step 1: grounded research ----------------------------------------------

def research(client: genai.Client, name: str, website: str, vat: str | None) -> str:
    vat_line = f"Company/VAT ID: {vat}\n" if vat else ""
    prompt = f"""You are a procurement analyst profiling a company so it can be matched to EU
public tenders. Research it using web search. Anchor on the given website and VAT —
do not profile a different company with a similar name.

Company name: {name}
Website: {website}
{vat_line}
Report, with sources: year founded; headquarters city/country; number of employees;
annual revenue; number of offices/locations; primary sector; countries/markets it
operates in; any claimed certifications (ISO 9001/14001/27001/45001, etc., quote where
seen); and the kinds of projects it delivers. Write a concise factual dossier; if
something is unknown, say so. Do not guess."""
    grounding = types.Tool(google_search=types.GoogleSearch())
    resp = _generate(client, contents=prompt,
                     config=types.GenerateContentConfig(tools=[grounding], temperature=0.2))
    return resp.text or ""


# --- Step 2: structure facts (no CPV) ---------------------------------------

def structure_profile(client: genai.Client, dossier: str) -> CompanyProfile:
    prompt = f"""Turn this research dossier into a structured profile.

DOSSIER:
\"\"\"
{dossier}
\"\"\"

Rules:
- Each fact: fill value/confidence/source. Use "unknown" and confidence 0.0 when the
  dossier doesn't support it. NEVER invent numbers.
- certifications: only those mentioned; status is always "claimed".
- project_types: at most 8 short human labels for what they build/deliver.
- capabilities: one paragraph describing their work, written so it can be matched
  against a procurement vocabulary."""
    resp = _generate(client, contents=prompt,
                     config=types.GenerateContentConfig(
                         response_mime_type="application/json",
                         response_schema=CompanyProfile, temperature=0.1))
    return CompanyProfile.model_validate_json(resp.text)


# --- Steps 3 & 4: pick CPV divisions, then specific codes within them -------

def _json_call(client: genai.Client, prompt: str, schema: type[BaseModel]):
    resp = _generate(client, contents=prompt,
                     config=types.GenerateContentConfig(
                         response_mime_type="application/json",
                         response_schema=schema, temperature=0.1))
    return schema.model_validate_json(resp.text)


def pick_cpv(client: genai.Client, catalog: CPVCatalog, profile: CompanyProfile) -> list[CPVCode]:
    caps = f"{profile.capabilities}\nProject types: {', '.join(profile.project_types)}\nSector: {profile.sector.value}"

    # Step 3 — choose relevant CPV divisions (only ~45 to consider).
    div_list = "\n".join(f"  {code} — {label}" for code, label in catalog.divisions())
    div_choice: DivisionChoice = _json_call(client, f"""Company capabilities:
{caps}

Below are the CPV divisions (2-digit families). Return the 1-4 divisions whose codes
this company could realistically bid under. Use only the 2-digit codes shown.

CPV DIVISIONS:
{div_list}""", DivisionChoice)

    valid_divs = {d for d, _ in catalog.divisions()}
    chosen = [d for d in div_choice.divisions if d in valid_divs] or ["45"]

    # Step 4 — pick specific codes from just those divisions.
    candidates = catalog.children(chosen)
    valid_codes = {c.code8 for c in candidates}
    catalogue = "\n".join(f"  {c.code8} — {c.description}" for c in candidates)
    sel: CPVSelection = _json_call(client, f"""Company capabilities:
{caps}

Choose the CPV codes this company should bid under. Choose ONLY from the list below,
using the EXACT 8-digit code and its description as the label. Pick the 3-8 most
relevant (prefer specific over generic). One-clause reason each.

ALLOWED CPV CODES:
{catalogue}""", CPVSelection)

    kept = [c for c in sel.cpv_families if c.code in valid_codes]
    dropped = [c.code for c in sel.cpv_families if c.code not in valid_codes]
    if dropped:
        print(f"[guardrail] dropped invalid CPV codes: {dropped}", file=sys.stderr)
    print(f"[cpv] divisions={chosen}  candidates={len(candidates)}  selected={len(kept)}", file=sys.stderr)
    return kept


# --- Offline mode: exercise the pipeline with no API calls ------------------
# Uses a canned profile (the Nordbau mockup) so the REAL catalogue load, division
# filtering, deterministic code selection and JSON output can be checked for free.

_OFFLINE_PROFILE = CompanyProfile(
    founded=Fact(value="1998", confidence=1.0, source="offline-fixture"),
    headquarters=Fact(value="Hannover, Germany", confidence=1.0, source="offline-fixture"),
    employees=Fact(value="240", confidence=1.0, source="offline-fixture"),
    revenue=Fact(value="€18.6M (2025)", confidence=1.0, source="offline-fixture"),
    locations=Fact(value="4 offices", confidence=1.0, source="offline-fixture"),
    sector=Fact(value="Construction & civil engineering", confidence=1.0, source="offline-fixture"),
    markets=["Germany", "Netherlands", "Austria"],
    certifications=[Certification(name=n, status="claimed", confidence=1.0)
                    for n in ("ISO 9001", "ISO 27001", "ISO 45001", "ISO 14001")],
    project_types=["Fibre rollouts", "Road & bridge works", "Energy retrofit", "Water infrastructure"],
    capabilities=("Civil engineering and construction contractor delivering fibre-optic "
                  "communication line civils, road and bridge construction, energy retrofit "
                  "and solar works, and water/sewage infrastructure across Germany."),
)
_OFFLINE_DIVISIONS = ["45", "09", "71", "32"]


def offline_pick_cpv(catalog: CPVCatalog, profile: CompanyProfile, divisions: list[str]) -> list[CPVCode]:
    """Deterministic stand-in for the LLM CPV step: keyword-overlap ranking over
    the REAL candidate codes from the chosen divisions."""
    candidates = catalog.children(divisions)
    text = (profile.capabilities + " " + " ".join(profile.project_types)).lower()
    kws = set(re.findall(r"[a-z]{4,}", text))
    scored = []
    for c in candidates:
        words = set(re.findall(r"[a-z]{4,}", c.description.lower()))
        overlap = len(words & kws)
        if overlap:
            scored.append((overlap, c))
    scored.sort(key=lambda x: (-x[0], x[1].code8))
    print(f"[cpv] divisions={divisions}  candidates={len(candidates)}  selected={min(6, len(scored))}", file=sys.stderr)
    return [CPVCode(code=c.code8, label=c.description, reason="offline keyword match")
            for _, c in scored[:6]]


def normalize_certs(cert_cat: CertCatalog, profile: CompanyProfile) -> list[dict]:
    """Map each claimed cert string to a canonical entry (deterministic, not LLM)."""
    out = []
    for c in profile.certifications:
        match = cert_cat.normalize(c.name)
        out.append({
            "name": c.name,
            "status": c.status,
            "confidence": c.confidence,
            "canonical_id": match.id if match else "",
            "recognised": match is not None,
            "certifiable": match.certifiable if match else None,
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Company DNA PoC for EU tender matching.")
    ap.add_argument("name", help="Company name")
    ap.add_argument("--website", required=True, help="Company website / domain")
    ap.add_argument("--vat", default=None, help="Optional VAT / registration number")
    ap.add_argument("--offline", action="store_true",
                    help="Run on a canned company with no API calls (verify the plumbing for free).")
    args = ap.parse_args()

    print("[cpv] loading catalogue…", file=sys.stderr)
    catalog = CPVCatalog()
    cert_cat = CertCatalog()

    if args.offline:
        print("[offline] using canned profile, no API calls…", file=sys.stderr)
        profile = _OFFLINE_PROFILE
        cpv = offline_pick_cpv(catalog, profile, _OFFLINE_DIVISIONS)
    else:
        load_dotenv(HERE / ".env")
        api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not api_key:
            print("ERROR: set GEMINI_API_KEY (env or .env file next to this script).", file=sys.stderr)
            return 1
        client = genai.Client(api_key=api_key)
        print("[1/4] researching public sources…", file=sys.stderr)
        dossier = research(client, args.name, args.website, args.vat)
        print("[2/4] structuring company facts…", file=sys.stderr)
        profile = structure_profile(client, dossier)
        print("[3-4/4] selecting CPV divisions + codes…", file=sys.stderr)
        cpv = pick_cpv(client, catalog, profile)

    out = {
        "company_name": args.name,
        "website": args.website,
        "vat_id": args.vat or "unknown",
        **profile.model_dump(exclude={"capabilities", "certifications"}),
        "certifications": normalize_certs(cert_cat, profile),
        "cpv_families": [c.model_dump() for c in cpv],
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
