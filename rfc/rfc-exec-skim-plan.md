# Plan — `rfc-exec-skim`

1. **Copy-map first** (spec §1): list every test-pinned string and id; confirm the fact-data paragraph moves into the thresholds fold verbatim.
2. **Rewrite `rfc/index.html`** in the spec §2 order: decision block, hero (one-sentence scene), four roles, three question cards, later-questions paragraph, three evidence rows, three-line envelope + thresholds fold, technical-design fold (unchanged), punchline, risks strip, asks with four roles. Keep every id; add only the new ids listed in the spec.
3. **Styles** in `rfc/styles.css`: `.decision`, `.roles`, `.evidence`, `.thresholds` (same open-body pattern as the technical fold so print shows it), `.risks`, `.ask-roles`; mobile and print rules.
4. **Detailed backlink label** in `rfc/detailed-rfc/index.html`: `Illustrative · 3–4 minutes.` → `Illustrative · 5-minute decision brief.` (label only; href unchanged).
5. **Gate tooling**: `rfc/tools/rfc_skim_check.mjs` (rendered count, first-450-words tokens, minutes) and `rfc/spikes/bq-graph/tests/test_rfc_exec_skim.py` wrapping it.
6. **Verify**: word counter; skim check; `check_rfc_routes.mjs`; `tools/site_nav.mjs --check`; `tools/check_site_nav.mjs` (the bar is untouched but the page changed); pytest link + fact-select + ceilings + skim tests; full spike suite; desktop and mobile screenshots of the first screen.
7. **Ship**: record the measured counts in this plan; push `feat/rfc-exec-skim`; PR against `main`; RFC summary note recorded; review requested. No merge.

## Result (filled in at delivery)

| Measure | Before | After |
|---|---|---|
| rendered words | 1,117 | 943 (after Astra fix-1) |
| folds-open words | 1,670 | 1,706 (after Astra fix-1) |
| first 450 words contain the five tokens | no (`2026-09-19` and `pilot` absent above the fold) | yes |
| read time at 230 wpm | 4.9 min | 4.1 min |

Checks at delivery: `site_nav.mjs --check` 13 pages in sync; `check_rfc_routes.mjs` all routes behave; `check_site_nav.mjs` all pages pass; link + fact-select + ceiling + skim tests 34 passed; full spike suite 1,014 passed; detailed RFC unchanged at 6,958 folds-open words (backlink label only).

Astra first review (two P2s, wording): the replayable-context cell now states fixed inputs and equivalent current access with revoked access denying the replay; the Catalog-access cell names custom-entry metadata, discovery not explaining the retrieval path, and other Catalog and source permissions applying. Paid for by trimming the decision grid's duplicated SQL-vs-graph clause (kept in the risks strip), the asks and small phrasings; no scope clause removed.
