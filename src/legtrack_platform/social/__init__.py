"""Legislator social accounts: verified handles, evidence and review.

specs/legacy-feature-port.md section 3. Trust rules carried over from the
legacy app (stategov-app src/server/social):

- Only `verified` + active accounts are ever shown.
- The AI check verifies only a confident match with evidence; an unsure match
  is `held` for a person; a "not theirs" verdict is `rejected` (reject by
  default).
- The AI never changes a human verdict, and re-discovery never changes any
  verdict. Every status change writes an audit row.
"""
