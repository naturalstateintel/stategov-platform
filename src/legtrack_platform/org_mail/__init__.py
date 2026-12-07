"""Organization mail: StateGov sending on an organization's behalf.

send.py       the one send path and the org_mail_sends log (kill switch, dry run, allowlist)
templates.py  HTML and plain text for every kind
sources.py    where routing, reports and owners are read from (the seam for org-scoped tables)
jobs.py       amendment alerts, the daily digest and weekly reports, one pass at a time
api.py        status, the send log, the nudge and the weekly report preview
"""
