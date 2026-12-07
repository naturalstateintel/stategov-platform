"""Content-based routes for an organization's review desk."""

import re
from collections import Counter
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, StringConstraints, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .ai.bill_summary import summary_texts
from .subjects import VALID_SUBJECT_SLUGS

# These values form a PostgreSQL btree key. Bound both to fit even in UTF-8.
RuleValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]

# A desk bill-type code (HB, SJR, ...) for bills aliased as b. Arkansas rows
# store the chamber and the measure type apart (chamber H, bill_type B for
# HB); older rows hold the whole code in bill_type. Both resolve to the code.
BILL_KIND_SQL = (
    "CASE WHEN upper(btrim(b.bill_type)) ~ '^[HS]' THEN upper(btrim(b.bill_type)) "
    "ELSE upper(btrim(COALESCE(b.chamber, '')) || btrim(b.bill_type)) END"
)


class RoutingRuleInput(BaseModel):
    match_type: Literal["subject", "code_title", "keyword"]
    match_value: RuleValue
    target_type: Literal["section", "analyst"]
    target_value: RuleValue

    @model_validator(mode="after")
    def valid_match(self):
        if self.match_type == "subject" and self.match_value.casefold() not in VALID_SUBJECT_SLUGS:
            raise ValueError("Choose a canonical bill subject")
        if self.match_type == "code_title" and not re.fullmatch(
            r"(?:[1-9]|1[0-9]|2[0-8])(?:-[1-9][0-9]{0,2}[a-zA-Z]?)?", self.match_value
        ):
            raise ValueError("Use an Arkansas Code title or title-chapter")
        if "\x00" in self.match_value or "\x00" in self.target_value:
            raise ValueError("Rule values cannot contain a null character")
        return self


def match_routing_rules(bill_data: Mapping[str, Any], rules: list[dict]) -> list[dict]:
    """Return each matching rule once, in input order."""
    if not rules:
        return []
    subjects = {s.casefold() for s in bill_data.get("subjects") or []}
    prefixes = set()
    for citation in bill_data.get("code_citations") or []:
        parts = citation.casefold().split("-")
        prefixes.update((parts[0], "-".join(parts[:2])))

    fields = [bill_data.get(key) for key in ("title", "short_title", "summary", "plain_caption")]
    fields.extend(summary_texts(bill_data.get("sentences")))
    matched = []
    for rule in rules:
        kind, value = rule["match_type"], rule["match_value"]
        if kind == "keyword":
            pattern = re.compile(rf"\b{re.escape(value)}\b", re.IGNORECASE)
            matches = any(field and pattern.search(field) for field in fields)
        elif kind == "subject":
            matches = value.casefold() in subjects
        else:
            matches = kind == "code_title" and value.casefold() in prefixes
        if matches:
            matched.append(rule)
    return matched


def bill_columns(rules: list[dict]) -> str:
    """Extra SELECT fields for bills aliased as b. Callers already select b.title."""
    kinds = {rule["match_type"] for rule in rules}
    columns = []
    if "subject" in kinds:
        columns.append("b.subjects")
    if "code_title" in kinds:
        columns.append("""ARRAY(SELECT DISTINCT c.title || '-' || c.chapter
                                FROM bill_code_citations c WHERE c.bill_id = b.id) AS code_citations""")
    if "keyword" in kinds:
        columns.extend(
            (
                "b.subtitle AS short_title",
                """(SELECT sm.sentences FROM bill_summaries sm
                WHERE sm.bill_id = b.id AND sm.status = 'ok'
                ORDER BY sm.generated_at DESC, sm.id DESC LIMIT 1) AS sentences""",
            )
        )
    return "".join(", " + column for column in columns)


async def list_rules(db: AsyncSession, tenant_key: str) -> list[dict]:
    rows = await db.execute(
        text("""
        SELECT id, match_type, match_value, target_type, target_value
        FROM org_review_routing_rules WHERE tenant_key = :tk ORDER BY created_at, id
    """),
        {"tk": tenant_key},
    )
    return [dict(rule) for rule in rows.mappings()]


async def with_counts(
    db: AsyncSession, rules: list[dict], desk: dict, jurisdiction: str
) -> list[dict]:
    if not rules:
        return []
    rows = await db.execute(
        text(f"""
        SELECT b.title{bill_columns(rules)}
        FROM bills b JOIN sessions s ON s.id = b.session_id
        WHERE s.jurisdiction = :j AND s.code = :s AND {BILL_KIND_SQL} = ANY(:types)
    """),
        {"j": jurisdiction, "s": desk["session"], "types": desk["billTypes"]},
    )
    counts = Counter(
        rule["id"] for row in rows.mappings() for rule in match_routing_rules(row, rules)
    )
    return [{**rule, "match_count": counts[rule["id"]]} for rule in rules]
