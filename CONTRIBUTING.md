# Contributing to StateGov

We welcome pull requests from civic technologists, journalists, legislative researchers, university government-relations teams, and engineers building adapters for new states.

## Quick Ways to Contribute

1. **Bring Your State (Highest Impact):** Build a state data adapter (TX, MO, OK, TN, FL, CA, etc.) that emits the standard StateGov JSON/JS data contract. See [docs/state-adapters.md](docs/state-adapters.md) and validate your bundle with `node adapters/validate.mjs`.
2. **Bug Fixes & Accessibility:** Fix edge cases in bill text parsing, keyboard navigation, screen-reader semantics, or mobile layouts.
3. **MCP Tools & AI Prompts:** Improve tool ergonomics or add read-only legislative queries in `stategov-mcp`.

## Development Rules

### Zero-Build Vanilla Architecture (`stategov`)
- The core web app (`app/`) uses classic scripts and native CSS custom properties with **zero frontend build step** and **zero runtime npm dependencies**.
- All colors, typography, spacing, shadows, and motion live in `app/styles/tokens.css`. Never hardcode raw colors, fonts, or durations in surface CSS or JS.
- Keep `node --check` clean on every `.js` file.
- Keep all vendored third-party libraries compatible with GNU AGPLv3 (MIT, Apache-2.0, BSD, SIL OFL) with their `LICENSE` files preserved.

### Provenance & Public-Record Integrity
- Every legislative fact displayed in the UI carries a source ID (`window.__PROV__`) pointing to an official legislative record (bill PDF, roll call, hearing transcript segment, or floor calendar).
- Never invent or hallucinate legislative actions, vote tallies, or speaker attributions.

### Commit Sign-Off (DCO + CLA)
Every commit must include a Developer Certificate of Origin sign-off (`git commit -s`), confirming compliance with [CLA.md](CLA.md):

```bash
git commit -s -m "feat(tx): add Texas 89R bill and roll-call adapter"
```

## Running Local Checks Before Opening a PR

```bash
# 1. JavaScript syntax check
find app -name "*.js" ! -path "app/core/vendor/*" -print0 | xargs -0 -n1 node --check

# 2. Validate state data bundle schema
node adapters/validate.mjs app/data

# 3. Run token & component hygiene checks (if Python 3 is installed)
python3 scripts/qa/componentscan.py
python3 scripts/qa/brassscan.py

# 4. Boot locally in 5 seconds
python3 -m http.server 8080 --directory app
```

## Pull Request Checklist

- [ ] Commits are signed off (`git commit -s`) under DCO + `CLA.md`
- [ ] No private API keys, credentials, or non-public personal data included
- [ ] No hardcoded production URLs (all endpoints read `window.SG_CONFIG` or environment variables)
- [ ] Desktop (1440px) and mobile (390px) verified in light and dark themes with zero console errors

## Trademark Reminder

See [TRADEMARK.md](TRADEMARK.md). Forks and independent hosted deployments must use their own name and logo.
