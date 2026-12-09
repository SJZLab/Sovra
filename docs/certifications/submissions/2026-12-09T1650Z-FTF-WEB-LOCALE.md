# FTF-WEB-LOCALE round 1: bilingual front door, journey language carried from "/" (PROVISIONAL)

Lane B, 2026-12-09. Branch `relay/FTF-WEB-LOCALE-r1`. Web only: no migration, route, dependency or
secret. Does not change the certified count.

## What was already there, and what this adds
FTF-H029-P0 (merged 2026-12-02, after this slice was written) already carries `lang` from the door
to every journey page, sets `<html lang dir>`, and translates the shell's own messages. What was
still English-only: the front door itself. This PR makes it bilingual and renders it with the UX01
components.

- `apps/web/pages/index.tsx`: reads `lang` (same `resolveLocale` as the shell); sets `<html lang dir>`;
  headings, field labels, the Open button, the sign-in section and the unset-API alert are Arabic
  under `lang=ar` (journey titles from `titleAr`, labels from `PARAM_LABELS_AR`); fields are the UX01
  `Field` (required marker in the label), the action is the UX01 `Button` (primary); two language
  links (`/?lang=en`, `/?lang=ar`) in a labelled `<nav>`; the per-journey language select defaults to
  the door's language; `OidcLoginButton` gets the locale.
- `apps/web/lib/JourneyPage.tsx`: "Start again" returns to `/?lang=<locale>`, not `/`.
- `apps/web/components/ui/phrases.ts`: `shellSignIn`, `shellOpen`, `shellDoorApiUnset`.

## Contract deviations to rule on (Control plane)
1. **Parameter name.** The DoD says `locale`; the live, certified parameter is `lang` (FTF-H029-P0,
   pinned in ftf_wire_pages.spec.ts). Kept `lang` (default-resolution rule: match what is built).
2. **Unknown value.** The DoD says an unknown value is refused with a visible alert. The certified
   test `[WIRE-LANG] only lang=ar selects Arabic` pins that any other value renders English (and says
   so on `<html lang>`). I did not change certified behaviour (Law 15). If you want the refusal, it is
   a requalification of H029-P0 and a small follow-up slice; say so.

## Tests
- NEW `apps/web/tests/ftf_wire_locale.spec.ts` (27 tests): door English by default; door Arabic under
  `lang=ar` (html/main lang+dir, headings, every label, button, select default, nav aria-label); no
  English label/heading/button on the Arabic door; Arabic unset-API alert with the variable as data;
  other `lang` values stay English; not-ready router is English and requests nothing; **round trip
  for every one of the 20 journeys** (door in Arabic, fill by Arabic labels, submit as a browser
  does, real page with that query: `lang=ar` carried, `<main>`/`<html>` ar+rtl, Arabic title,
  component root ar+rtl); "Start again" keeps the language.
- NEW `apps/web/tests/ftf_wire_locale_browser.spec.ts` (real Chromium, light and dark, ar and en):
  html lang/dir and computed direction, axe (wcag2a/aa/21/22aa), no overflow at 1280/768/390/320 and
  200% zoom, keyboard order (language links, sign-in link, first field), visible focus, required
  field announced.
- CHANGED (two assertions in `ftf_wire_pages.spec.ts`, both strengthened or corrected, none loosened):
  field lookup is now by `"<label> (required)"` (asserts the marker; `input.required` is still
  asserted); the "front door is English after an Arabic journey" test resets `router.query = {}`
  before rendering "/" because the door now reads `lang` (the real router has no `lang` at "/").
- Both new specs run in CI through `vitest run` (`apps/web/tests/**/*.spec.ts`); no ci.yml change.
  Browser specs on a sandbox need `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` (existing mechanism).

## Fault -> RED (production code broken one fault at a time, `ftf_wire_locale.spec.ts`)
| Fault | Result |
|---|---|
| door hardcodes `en` | 23 failed |
| door ignores `lang` (resolveLocale("")) | 23 failed |
| select not named `lang` (language dropped from the form) | 22 failed |
| select default hardcoded `en` | 21 failed |
| field labels left English | 22 failed |
| Open button English | 2 failed |
| journey titles English | 2 failed |
| `<html lang>` effect hardcoded `en` | 1 failed |
| sign-in heading English | 1 failed |
| unset-API alert English | 1 failed |
| "Start again" drops `lang` | 1 failed |
| journey page hands `"en"` to its component | 20 failed (first run of the spec: survived, test added) |

Browser spec with the door hardcoded to `en`: 4 failed of 6. Negative tests run the real default code
(no stubs of `resolveLocale`, `Field`, `Button` or the router logic; only `next/router`, `next/head`
and `fetch` are stubbed, as in the existing wire specs).

## Gates
`pnpm exec vitest run` (whole repo): 69 files, 6251 tests passed. eslint, prettier, `tsc --build`
clean. `validate_spec --strict` clean; `product_truth_check --fail-on-unwired` 88/88;
`data_exposure_check` OK. No Python changed, so the mutation gate has nothing to mutate.

## UX_STANDARD.md §4 evidence
1. Skill queries (`.claude/skills/ui-ux-pro-max/scripts/search.py`): "language switcher bilingual
   right-to-left" (--domain ux): 0 results, recorded as such (closest terms were unrelated); "form
   labels required fields" (ux): Forms/Required Indicators ("(required)" text) and Accessibility/Form
   Labels applied; "navigation language selection" (ux): Accessibility/Keyboard Navigation applied
   (tab order = visual order, visible focus); "front door form" (--stack nextjs): 2 results, plain
   GET form kept (no Server Action: the door has no mutation). Tokens, components and style are the
   fixed §72 ones; nothing new was picked.
2. Heuristic evaluation of the door (states: populated, API-unset error, router-not-ready; empty and
   permission-denied do not exist on a static door): H1 visibility: current language marked
   `aria-current`, select shows the default; H2 match: labels in the user's language, journey titles
   from the Arabic table; H3 control: language links and per-form select, no lock-in; H4 consistency:
   same `Field`/`Button` as every other screen; H5 prevention: required fields marked and enforced;
   H6 recognition: all labels visible; H7 flexibility: deep link `/?lang=ar`; H8 minimal: unchanged
   structure; H9 error recovery: unset-API alert names the variable as isolated data; H10 help: the
   English-only notice is retained for any journey that declares it. No finding above severity 1
   (cosmetic: the door lists 20 forms on one page, unchanged by this slice).
3. Behavioural tests: keyboard-only path, viewports 1280/768/390/320, 200% zoom, light and dark, in
   the browser spec.
4. Automated: axe (wcag2a, wcag2aa, wcag21a, wcag21aa, wcag22aa) zero violations on four door
   states. Manual WCAG items: 3.1.1/3.1.2 (`lang` on html, main, forms, headings, language links),
   1.3.2 reading order (DOM order = tab order), 2.4.7 focus visible, 2.5.8 target size (Field/Button
   `--target-min`), 3.3.2 labels. Not covered by this slice: screen-reader pass (needs a human).

## Independent pre-review
One fresh reviewer (strongest model, WORKING.md), round 1: not CERTIFY, six findings. Fixed:
1. WCAG 3.1.2: English halves of "Language" and the English-only notice sit in `lang="en"` spans inside the Arabic form (new test; fault -> 1 failed).
3. Focus visibility is now asserted on the first language link (Tab 1), not the later field.
4. Dropped the vacuous "requests nothing" assertion (the door never fetches).
5. "Start again" keeps the *asked* language (new test).
6. `aria-current="page"`; redundant key removed.
Disclosed, not changed: (2) the unset-API alerts (door and shell) stay a plain `role="alert"` paragraph because
`AlertMessage` always appends a user-recovery sentence and a missing API URL is an operator
configuration fault with no user step; the Missing-values alert keeps its "Start again" link. Reviewer
confirmed the two changed assertions in ftf_wire_pages.spec.ts are not weakened and found no RTL problem.
Final run: whole vitest 6252 passed; eslint, tsc clean.
