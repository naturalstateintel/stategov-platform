"""Display positions for agenda rows from the FTP and HTML feeds."""

# The ingester offsets HTML orders to keep them distinct from FTP rows in the
# (committee_id, meeting_date, item_order) storage key.
HTML_ITEM_ORDER_OFFSET = 10_000


def agenda_position(value: object) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 9:
        value = int(value)
    if type(value) is not int:
        return None
    if value >= HTML_ITEM_ORDER_OFFSET:
        value -= HTML_ITEM_ORDER_OFFSET
    return value if 0 < value < HTML_ITEM_ORDER_OFFSET else None


def agenda_rank_join(committee: str, meeting_date: str, bill: str) -> str:
    """Rank active rows before selecting the bill. Arguments are SQL expressions.

    The FTP time can differ from the scheduled time. Match by Central date
    alone only when the committee has a single agenda time on that date.
    """
    return f"""
        LEFT JOIN LATERAL (
            SELECT ranked.position, ranked.is_deferred
            FROM (
                SELECT entry.bill_id, entry.is_deferred, entry.meeting_date,
                       min(entry.meeting_date) OVER () = max(entry.meeting_date) OVER () AS single_time,
                       count(*) FILTER (WHERE NOT entry.is_deferred) OVER (
                           PARTITION BY entry.meeting_date
                           ORDER BY CASE WHEN entry.item_order >= {HTML_ITEM_ORDER_OFFSET}
                                         THEN entry.item_order - {HTML_ITEM_ORDER_OFFSET}
                                         ELSE entry.item_order END, entry.item_order, entry.id
                       ) AS position
                FROM committee_agendas entry
                WHERE entry.committee_id = {committee}
                  AND (entry.meeting_date AT TIME ZONE 'America/Chicago')::date
                      = (({meeting_date}) AT TIME ZONE 'America/Chicago')::date
            ) ranked
            WHERE ranked.bill_id = {bill}
              AND (ranked.meeting_date = {meeting_date} OR ranked.single_time)
            ORDER BY ranked.is_deferred, ranked.position
            LIMIT 1
        ) live_agenda ON true
    """
