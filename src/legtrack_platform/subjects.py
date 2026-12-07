"""Arkansas bill subjects. Keep slugs, labels and whole-word rules in sync with
stategov-one/app/data/subjects.js. Rule order is the public catalog order.
"""

import re

_RULES = (
    (
        "taxation",
        "Taxation & Revenue",
        r"tax(?:es|ation|able|payer[s]?)?|revenue stabilization|millage",
    ),
    (
        "appropriations",
        "Appropriations & Budget",
        r"(?:re)?appropriat(?:ions?|e|ed)|budget(?:ary)?|fiscal control|general improvement fund",
    ),
    (
        "municipalities",
        "Municipalities",
        r"municipal(?:ity|ities)?|cit(?:y|ies)|alderm[ae]n|mayors?|townships?|incorporated towns?",
    ),
    ("counties", "Counties", r"count(?:y|ies)|quorum courts?|justices? of the peace"),
    (
        "higher-education",
        "Higher Education",
        r"higher education|universit(?:y|ies)|colleges?|postsecondary|endowments?|institutions? of higher learning",
    ),
    (
        "k-12-education",
        "K-12 Education",
        r"k[- ]?12|kindergarten|(?:public|charter|high|elementary|secondary|magnet) schools?|school (?:districts?|boards?|choice)|elementary and secondary education|educational freedom accounts?|department of education|teachers? retirement|school for mathematics|academ(?:y|ies)",
    ),
    (
        "healthcare",
        "Healthcare",
        r"health(?:care| care)?|medic(?:al|aid|are|ine)|hospitals?|physicians?|nurs(?:es?|ing)|pharmac(?:y|ies|ists?)|patients?|cancer|amyotrophic lateral sclerosis",
    ),
    ("insurance", "Insurance", r"insur(?:ance|ers?|ed)|underwriting"),
    (
        "agriculture",
        "Agriculture & Forestry",
        r"agricultur(?:e|al)|forest(?:s|ry)?|livestock|farm(?:s|ers?|ing)?|poultry|timber",
    ),
    (
        "utilities",
        "Utilities & Energy",
        r"utilit(?:y|ies)|energy|electric(?:ity|al)?|power plants?|natural gas|public service commission|lineworkers?|generating arkansas jobs act",
    ),
    (
        "transportation",
        "Transportation & Highways",
        r"transportation|highways?|motor vehicles?|railroads?|aviation|trucking|drivers? licens(?:e|es|ing)",
    ),
    (
        "real-estate",
        "Real Estate & Property",
        r"real (?:estate|property)|property (?:tax|rights|interests)|residential property|homesteads?|land use|zoning|landlords?|tenants?|restrictive covenants?|eminent domain",
    ),
    (
        "judiciary",
        "Courts & Judiciary",
        r"(?<!quorum )courts?|public defenders?|judges?|judicial|judiciary|prosecut(?:ors?|ing attorneys?)|civil procedure",
    ),
    (
        "public-safety",
        "Public Safety & Corrections",
        r"public safety|correction(?:s|al)?|law enforcement|police|sheriffs?|prisons?|parole|criminal|sentencing|firefighters?|emergency management",
    ),
    (
        "elections",
        "Elections & Ethics",
        r"elections?|electoral|vot(?:ers?|ing)|ballots?|ethics|campaign finance|redistricting",
    ),
    (
        "labor",
        "Labor & Workforce",
        r"labor|workforce|wages?|employment|unemployment|workers?['\u2019]? compensation|jobs",
    ),
    (
        "commerce",
        "Business & Commerce",
        r"business(?:es)?|commerce|corporations?|economic development|industrial development|small business",
    ),
    (
        "banking",
        "Banking & Finance",
        r"bank(?:s|ing)?|financial institutions?|credit unions?|securities|lending|consumer loans?",
    ),
    (
        "environment",
        "Environment & Natural Resources",
        r"environment(?:al)?|natural resources?|water (?:quality|usage|resources?)|pollution|conservation|game and fish|solid waste",
    ),
    (
        "human-services",
        "Human Services",
        r"human services|child (?:welfare|abuse|care|support)|foster care|developmental disabilities|food assistance|supplemental nutrition",
    ),
    ("veterans", "Veterans & Military", r"veterans?|military|national guard|armed forces"),
    (
        "state-agencies",
        "State Agencies & Procurement",
        r"state agenc(?:y|ies)|procurement|state contracts?|department of transformation|boards and commissions|shared (?:administrative )?services|public servants?",
    ),
    (
        "technology",
        "Technology & Telecom",
        r"technolog(?:y|ies|ical)|telecom(?:munications?)?|broadband|cybersecurity|artificial intelligence|digital assets?|blockchain|data centers?",
    ),
    (
        "alcohol-tobacco-gaming",
        "Alcohol, Tobacco & Gaming",
        r"alcohol(?:ic)?|tobacco|liquor|vaping|casinos?|gaming|gambling|lotter(?:y|ies)",
    ),
    (
        "constitutional-rules",
        "Constitutional & Rules",
        r"constitution(?:al)?|rules of (?:the )?(?:house|senate|procedure)|joint rules|sine die|joint session|recesses of the|use of the chamber|introduction of a nonappropriation bill",
    ),
    (
        "commemorations",
        "Commemorations & Honors",
        r"(?:to |and )(?:honor|recognize|commend|congratulate|commemorate|remember)|congratulating|in respectful memory|awareness month|appreciation day",
    ),
)

SUBJECT_CATALOG = {slug: label for slug, label, _ in _RULES}
VALID_SUBJECT_SLUGS = frozenset(SUBJECT_CATALOG)
_PATTERNS = [
    (slug, re.compile(rf"\b(?:{words})\b", re.IGNORECASE | re.ASCII)) for slug, _, words in _RULES
]


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower().replace("&", " and ")).strip()


_ALIASES = {_key(alias): slug for slug, label, _ in _RULES for alias in (slug, label)}
_ALIASES[_key("Taxes & Revenue")] = "taxation"


def normalize_subjects(raw: object) -> list[str]:
    """Resolve supplied slugs and labels, dropping unknowns and duplicates."""
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    found = set()
    for value in values:
        if isinstance(value, dict):
            value = value.get("slug") or value.get("label")
        if isinstance(value, str) and (slug := _ALIASES.get(_key(value))):
            found.add(slug)
    return [slug for slug in SUBJECT_CATALOG if slug in found]


def classify_bill_subjects(
    title: str | None = None,
    subtitle: str | None = None,
    summary: str | None = None,
    committee_name: str | None = None,
) -> list[str]:
    text = "\n".join(s for s in (title, subtitle, summary, committee_name) if isinstance(s, str))
    return [slug for slug, pattern in _PATTERNS if pattern.search(text)]


def parse_subject_list(values: list[str]) -> list[str]:
    # Labels may themselves contain commas, e.g. "Alcohol, Tobacco & Gaming".
    width = max(label.count(",") for label in SUBJECT_CATALOG.values()) + 1
    slugs = []
    for value in values:
        parts = value.split(",")
        i = 0
        while i < len(parts):
            for end in range(min(i + width, len(parts)), i, -1):
                match = normalize_subjects(",".join(parts[i:end]))
                if match and (end == i + 1 or SUBJECT_CATALOG[match[0]].count(",") == end - i - 1):
                    slugs.extend(match)
                    i = end
                    break
            else:
                i += 1
    return normalize_subjects(slugs)
