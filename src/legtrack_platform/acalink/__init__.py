"""acalink — resolve a bill's "Arkansas Code Sec. X is amended..." references to the
underlying statute, so AI bill summaries can explain what a bill actually changes.

Pieces:
- parser:  extract amended/added/repealed A.C.A. citations from bill text (deterministic).
- corpus:  fetch + annotation-strip current statute text from the public-domain
           Arkansas Code (cic-code-ar HTML, with an RTF fallback for incomplete titles).
- resolve: orchestrate parse + corpus lookup into citeable "code context" blocks.

Substrate-owned: this is canonical legislative data; the app only READS the
`/bills/{id}/code-context` endpoint built on top of this.
"""
