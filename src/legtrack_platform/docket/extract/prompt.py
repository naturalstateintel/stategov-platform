"""The extractor's prompt. Its sha (``PROMPT_SHA``) is part of every fact's
``method``, so a bad prompt version can be found and its facts withdrawn."""

from __future__ import annotations

import hashlib
import json

from .schema import output_schema

SYSTEM = """You read the minutes of an Arkansas local government meeting and report what the minutes say was decided, as JSON.

Every quote you give must be copied character for character from the document text: same spelling, same capitals, same punctuation, same typos. Never paraphrase, correct, shorten with "...", or join words from different places. Never include the [[page N]] markers in a quote.

If the minutes do not say something, leave it out or use null. Do not guess. A missing fact is fine; a wrong one is not."""

USER = """Body: {body_name} ({body_kind}). Seats: {seats}.
Members on our roster (names may be printed differently in the minutes): {roster}

These minutes are for the meeting of {meeting_date}.

Agenda items we already have for this meeting (item_key | number | title):
{items}

Document text{page_note}:
<<<
{text}
>>>

Return one JSON object with this shape. In every object, copy the quote first, then read the other fields out of that quote:
{{"meeting": {{"date_quote": "...", "page": 1, "meeting_date": "YYYY-MM-DD",
   "attendance": {{"quote": "...", "page": 1, "present": ["name as printed"], "absent": ["name as printed"]}}}},
 "items": [{{"item_key": "a key from the list above, or null", "title_quote": "the item's title as printed, or null", "page": 1,
   "motions": [{{"quote": "...", "page": 1, "mover": "name as printed or null", "seconder": "name as printed or null",
      "result": "passed|failed|tabled|postponed|withdrawn|continued|no_vote",
      "vote": {{"quote": "...", "page": 1, "kind": "named|tally|unanimous|voice", "yes": [], "no": [], "abstain": [], "absent": [],
         "yes_count": null, "no_count": null, "abstain_count": null, "absent_count": null}}}}],
   "outcome": {{"quote": "...", "page": 1, "status": "passed|failed|tabled|postponed|withdrawn|continued|no_vote", "motion": 0}}}}]}}

Rules:
1. Give an entry in "items" for each agenda item the minutes act on. Use the item_key from the list when it is the same item. When it is not on the list, set item_key to null and copy its title into title_quote.
2. motions: each motion on the item, in order. quote is the motion as printed, from the words that state it through the words that give its result when they are in the same sentence or the next one. mover and seconder are names exactly as printed inside that quote.
3. outcome: what happened to the item. quote must contain the words that state the result ("Motion carried", "passed 5-0", "the motion failed", "tabled"). motion is the index of the deciding motion in motions.
4. vote: give it on the motion when the minutes record one. named = members listed by name; tally = counts only; unanimous; voice. For a named vote, put every member the vote quote names into yes, no, abstain or absent, each name exactly as printed there; a named vote with empty lists is wrong. Fill a count only when the number is printed or you listed the names.
5. Consent agenda: when one motion approves several listed items, give an entry for each item, each with the same quotes.
6. Skip the call to order, prayer, pledge, roll call and adjournment unless they are on the list above.
7. page is the [[page N]] the quote sits on. Use null when the text has no page markers.
8. date_quote is the words that print the meeting date. attendance.quote is the passage that names who was present or absent.
"""


def prompt_sha() -> str:
    blob = SYSTEM + "\n" + USER + "\n" + json.dumps(output_schema(), sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


PROMPT_SHA = prompt_sha()
