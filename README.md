# Company DNA — PoC

Given a company name + website (+ optional VAT), populates the "Company DNA"
onboarding fields for EU tender matching: company facts, claimed certifications,
markets, project types, and **real CPV codes** from the official catalogue.

## Pipeline (`company_dna.py`)

1. **Research** — Gemini + Google Search grounding reads public sources → dossier.
2. **Structure** — Gemini → typed JSON: facts (value/confidence/source),
   certifications (status `claimed`), markets, project types, capabilities.
3. **CPV divisions** — Gemini picks the 1-4 relevant 2-digit CPV divisions
   (only ~45 to consider).
4. **CPV codes** — Gemini picks specific codes from *only those divisions*; a
   guardrail drops anything not in the catalogue.
5. **Cert normalization** — each claimed cert is mapped *deterministically*
   (not by the LLM) to a canonical ID via `cert_catalog.py`, e.g.
   `"DIN EN ISO 9001:2015"` → `ISO 9001`, `"OHSAS 18001"` → `ISO 45001`.
   Unrecognised claims are flagged `recognised: false`.

### Why hierarchy instead of embeddings

The official catalogue (`CPV2008en.xls`) has ~9 400 codes — too many for one
prompt. The first 2 digits are the CPV *division*, so we filter by structure
rather than embedding everything. Embeddings would give slightly better recall,
but on a free-tier key embedding 9 400 codes hits the 100-req/min cap and takes
~90 min. The hierarchy needs just two cheap text calls. (For a paid tier at
scale, swap step 3 for embedding retrieval — the two-step shape is identical.)

## Run

```bash
export GEMINI_API_KEY=...          # or create .env  ->  GEMINI_API_KEY=...
uv run company_dna.py "Strabag SE" --website strabag.com --vat ATU37516303
```

`uv` auto-installs deps from the script header on first run. Output is JSON to
stdout; progress + retries go to stderr.

### Check it works without spending API credits

```bash
uv run company_dna.py "Nordbau Construction GmbH" --website nordbau.de --offline
```

`--offline` makes **zero API calls**: it feeds a canned profile (the Nordbau
mockup) through the *real* catalogue load, division filtering, code selection and
JSON output. CPV codes in offline mode come from deterministic keyword matching
over the real candidates — enough to verify the plumbing, schema, and catalogue
logic when your key is rate-limited or out of credit.

### Certifications: source & enrichment

Unlike CPV there is **no free official master list of ISO numbers** (ISO's
catalogue is paywalled, ~25k standards). So:

- `cert_reference.json` — a **curated** list of the ~25 standards that actually
  matter in EU/construction tenders (ISO 9001/14001/45001/27001/50001…, EN 1090,
  ISO 19650, SCC, German PQ-VOB, RAL-GZ 961, …) with aliases for normalization.
- `build_cert_reference.py` — enriches it from **eCertis** (the EU's official
  procurement-evidence database). Pure public HTTP, **no Gemini needed**:

  ```bash
  uv run build_cert_reference.py                 # countries: de nl at
  ```

  eCertis does **not** enumerate ISO numbers — it confirms which *evidence
  categories* are demanded (quality-assurance → ISO 9001; environmental →
  ISO 14001/EMAS) and surfaces *national equivalents* (RAL-GZ 961, approved-
  operator lists, Berufsgenossenschaft …) per country, written to
  `cert_enrichment.json`.

### Gemini free-tier / billing notes

Live runs need a working key. Caps seen on the free/prepay tier:
`gemini-2.5-flash` = 20 requests/**day**; embeddings = 100/min; a depleted
prepay project returns `RESOURCE_EXHAUSTED`. Use `GEMINI_MODEL=gemini-2.5-flash-lite`
for more daily headroom, a fresh free-tier key in a new project, or enable billing.

## Files

- `company_dna.py` — the pipeline + entry point
- `cpv_catalog.py` — loads CPV2008en.xls, exposes divisions + children
- `CPV2008en.xls` — official CPV 2008 main vocabulary (~9 400 codes)
- `cert_catalog.py` — loads cert_reference.json, normalizes claimed certs
- `cert_reference.json` — curated tender-relevant standards + aliases
- `build_cert_reference.py` — eCertis enrichment → `cert_enrichment.json`

## For the real product

- **Anchor on domain/VAT, not just the name.** Grounding can drift to a
  similarly-named company — feed the actual site content + verify VAT via VIES.
- **Certifications are `claimed`, never verified.** They drive the eligibility
  gate, so production must check them against documents/registries.
- **Catalogue source:** per your data-contract boundary, the CPV vocabulary
  should ideally come from the data team, not be bundled in the app.
- **No caching.** Cache per domain — research is the expensive call.
