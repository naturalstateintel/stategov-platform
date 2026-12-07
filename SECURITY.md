# Security Policy

Natural State Intelligence builds StateGov for public-sector teams, universities, journalists, and policy organizations that require verifiable security and clear data boundaries.

## Reporting a Vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Please report security findings privately by emailing:

- **Email:** `security@naturalstateintel.com`
- **Subject:** `[SECURITY] <short description>`

Include:
- Affected repository, version or commit SHA, and component
- Steps to reproduce or proof-of-concept
- Potential impact and any suggested remediation

### Response Commitments
- **Acknowledgment:** Within 48 hours
- **Triage & Severity Assessment:** Within 5 business days
- **Coordinated Disclosure:** We work with reporters to ship a fix before public disclosure and credit reporters upon request.

## Architecture & Self-Hosted Security Model

- **Zero-Auth Local Mode by Default:** The open-source web app ships with zero-auth single-user local mode enabled. It makes **zero external telemetry, analytics, ad-network, or authentication calls** out of the box. All local follows, notes, and watch lists stay in browser `localStorage`.
- **Optional Authentication:** Self-hosters who connect a multi-user backend can supply their own Clerk publishable key (or OIDC-compatible gateway) via runtime `app/config.js` / container environment variables. StateGov never handles or stores raw user passwords.
- **No Tracking Scripts:** Zero third-party analytics, pixels, or behavioral trackers.
- **Client-Side Secret Scrubbing:** Error buffers scrub JWTs, bearer tokens, API keys, and private share tokens before display or optional issue submission.

## University & Government Procurement (HECVAT)

For institutions evaluating StateGov Cloud (`app.stategov.io`) or self-hosted enterprise deployments:

- Full vendor trust summary and subprocessor list are published inside the app at `#/security`.
- A completed **HECVAT (Higher Education Community Vendor Assessment Toolkit)** package is available upon request to `security@naturalstateintel.com` with subject `StateGov HECVAT request`.
- Self-hosted deployments run entirely inside your own VPC, university network, or air-gapped Docker environment with zero outbound calls required.
