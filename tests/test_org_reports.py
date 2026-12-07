"""Shared client reports (api/org_reports.py) and the Word export (report_docx.py)."""

from __future__ import annotations

import base64
import io
import uuid
import zipfile

import asyncpg
import pytest

from legtrack_platform import account_purge, report_docx
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _org() -> str:
    return f"org_test{uuid.uuid4().hex[:16]}"


@pytest.fixture
def as_caller(endpoint_client):
    """Sign requests in as a Clerk user, with an optional active org and role."""
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    # A real session token for an active organization carries the member's role.
    def set_caller(sub: str, org: str | None = None, role: str | None = "org:member", v2: bool = False):
        who.clear()
        who["sub"] = sub
        if org and v2:
            who["o"] = {"id": org, **({"rol": role} if role else {})}
        elif org:
            who["org_id"] = org
            if role:
                who["org_role"] = role
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


def _template(extra_header: bool = True) -> bytes:
    """A small letterhead template: first-page and later-page headers, odd reference order."""
    sect = (
        '<w:sectPr><w:footerReference w:type="default" r:id="rId9"/>'
        + ('<w:headerReference w:type="first" r:id="rId7"/>' if extra_header else "")
        + '<w:headerReference w:type="default" r:id="rId8"/>'
        '<w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="2000" w:right="1400" w:bottom="1400" w:left="1400"/>'
        "<w:titlePg/></w:sectPr>"
    )
    doc = (
        f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>'
        "<w:p><w:r><w:t>Placeholder body text</w:t></w:r></w:p>"
        f"{sect}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        z.writestr("word/document.xml", doc)
        z.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId7" Type="header" Target="header1.xml"/></Relationships>',
        )
        z.writestr("word/header1.xml", "<w:hdr/>")
        z.writestr("word/media/letterhead.png", b"\x89PNG fake")
    return buf.getvalue()


SECTIONS = [
    {"heading": "Summary", "text": "Two bills moved this week.\n\nOne is now law."},
    {
        "heading": "Moved this week",
        "text": "HB1001: An act about schools\nhttps://arkleg.state.ar.us/Bills/Detail?id=HB1001",
    },
    {"heading": "Notes", "text": ""},
]


def _new(c, scope="list-1", approve=False, **kw):
    body = {
        "scope": scope,
        "scope_label": "Higher education",
        "kind": "weekly",
        "title": "Weekly report: Higher education",
        "period": {"start": "2026-11-06", "end": "2026-11-13"},
        "sections": SECTIONS,
        "approve": approve,
        "author": "Pat Example",
        **kw,
    }
    return c.post("/api/org/reports", json=body)


# ---------------------------------------------------------------------------
# Who may call
# ---------------------------------------------------------------------------


def test_reports_need_an_active_organization(as_caller):
    c = as_caller("user_solo")
    r = c.get("/api/org/reports")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "org_required"
    assert c.post("/api/org/reports", json={}).status_code in (403, 422)


def test_one_org_never_sees_another_orgs_reports(as_caller):
    a, b = _org(), _org()
    made = _new(as_caller("user_a", a)).json()["report"]
    other = as_caller("user_b", b)
    assert other.get("/api/org/reports").json()["reports"] == []
    assert other.get(f"/api/org/reports/{made['id']}").status_code == 404
    assert (
        other.put(
            f"/api/org/reports/{made['id']}", json={"revision": 1, "approve": True}
        ).status_code
        == 404
    )
    assert other.get(f"/api/org/reports/{made['id']}/export").status_code == 404
    # A teammate in the same org sees it.
    mate = as_caller("user_c", a)
    assert [x["id"] for x in mate.get("/api/org/reports").json()["reports"]] == [made["id"]]


# ---------------------------------------------------------------------------
# Draft, edit, approve, history
# ---------------------------------------------------------------------------


def test_draft_edit_approve_and_history(as_caller):
    org = _org()
    c = as_caller("user_a", org)
    r = _new(c)
    assert r.status_code == 201, r.text
    rep = r.json()["report"]
    assert rep["status"] == "draft" and rep["revision"] == 1 and rep["approved"] is None
    assert rep["created"]["name"] == "Pat Example"
    assert rep["period"] == {"start": "2026-11-06", "end": "2026-11-13"}

    # Not approved: no export.
    assert c.get(f"/api/org/reports/{rep['id']}/export").json()["detail"]["code"] == "not_approved"

    # A teammate edits it.
    mate = as_caller("user_b", org)
    edited = [{"heading": "Summary", "text": "Three bills moved."}]
    r = mate.put(
        f"/api/org/reports/{rep['id']}",
        json={"revision": 1, "sections": edited, "author": "Sam Example"},
    )
    assert r.status_code == 200, r.text
    rep = r.json()["report"]
    assert rep["status"] == "edited" and rep["revision"] == 2 and rep["sections"] == edited

    # The first person saves from the old revision: refused.
    c = as_caller("user_a", org)
    stale = c.put(f"/api/org/reports/{rep['id']}", json={"revision": 1, "approve": True})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale"

    r = c.put(
        f"/api/org/reports/{rep['id']}",
        json={"revision": 2, "approve": True, "author": "Pat Example"},
    )
    rep = r.json()["report"]
    assert rep["status"] == "approved" and rep["revision"] == 3
    assert rep["approved"]["by"] == "user_a" and rep["approved"]["name"] == "Pat Example"

    # Approving again is a no-op, not a new revision.
    again = c.put(f"/api/org/reports/{rep['id']}", json={"revision": 3, "approve": True}).json()[
        "report"
    ]
    assert again["revision"] == 3

    # An edit after approval clears it.
    r = c.put(
        f"/api/org/reports/{rep['id']}", json={"revision": 3, "title": "Weekly report, corrected"}
    )
    rep = r.json()["report"]
    assert (
        rep["status"] == "edited"
        and rep["approved"] is None
        and rep["title"] == "Weekly report, corrected"
    )

    # Approve, then reopen without an edit.
    rep = c.put(f"/api/org/reports/{rep['id']}", json={"revision": 4, "approve": True}).json()[
        "report"
    ]
    rep = c.put(f"/api/org/reports/{rep['id']}", json={"revision": 5, "approve": False}).json()[
        "report"
    ]
    assert rep["status"] == "edited" and rep["approved"] is None

    hist = c.get(f"/api/org/reports/{rep['id']}").json()["history"]
    assert [h["action"] for h in hist] == [
        "reopened",
        "approved",
        "edited",
        "approved",
        "edited",
        "drafted",
    ]
    assert hist[-1]["name"] == "Pat Example" and hist[-2]["name"] == "Sam Example"


def test_save_and_approve_in_one_step_and_scope_filter(as_caller):
    c = as_caller("user_a", _org())
    a = _new(c, scope="client:c1", approve=True).json()["report"]
    _new(c, scope="list-2")
    assert a["status"] == "approved" and a["approved"]["by"] == "user_a"
    only = c.get("/api/org/reports", params={"scope": "client:c1"}).json()["reports"]
    assert [x["id"] for x in only] == [a["id"]]
    assert "sections" not in only[0]
    assert len(c.get("/api/org/reports").json()["reports"]) == 2


def test_an_empty_report_cannot_be_approved(as_caller):
    c = as_caller("user_a", _org())
    blank = [{"heading": "Summary", "text": "   "}]
    r = _new(c, approve=True, sections=blank)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "empty"
    rep = _new(c, sections=blank).json()["report"]
    r = c.put(f"/api/org/reports/{rep['id']}", json={"revision": 1, "approve": True})
    assert r.status_code == 400


@pytest.mark.parametrize(
    "patch",
    [
        {"scope": "bad scope!"},
        {"sections": []},
        {"sections": [{"heading": " ", "text": "x"}]},
        {"title": "   "},
        {"period": {"start": "2026-11-13", "end": "2026-11-01"}},
    ],
)
def test_bad_reports_are_refused(as_caller, patch):
    c = as_caller("user_a", _org())
    assert _new(c, **patch).status_code in (400, 422)


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


def test_only_an_admin_uploads_the_template(as_caller):
    org = _org()
    body = {
        "name": "Our letterhead",
        "filename": "letterhead.docx",
        "docx_base64": base64.b64encode(_template()).decode(),
    }
    member = as_caller("user_m", org, role="org:member")
    assert member.get("/api/org/report-template").json() == {"template": None, "can_edit": False}
    r = member.put("/api/org/report-template", json=body)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "admin_only"

    admin = as_caller("user_admin", org, role="admin", v2=True)
    r = admin.put("/api/org/report-template", json=body)
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["can_edit"] is True
    assert (
        t["template"]["name"] == "Our letterhead" and t["template"]["filename"] == "letterhead.docx"
    )
    # The file itself never comes back.
    assert "docx" not in t["template"] and "docx_base64" not in t["template"]
    assert (
        as_caller("user_m", org, role="org:member")
        .get("/api/org/report-template")
        .json()["template"]["name"]
        == "Our letterhead"
    )
    # Another org has none.
    assert as_caller("user_x", _org()).get("/api/org/report-template").json()["template"] is None

    assert (
        as_caller("user_m", org, role="org:member").delete("/api/org/report-template").status_code
        == 403
    )
    admin = as_caller("user_admin", org, role="org:admin")
    assert admin.delete("/api/org/report-template").json()["template"] is None
    assert admin.get("/api/org/report-template").json()["template"] is None


@pytest.mark.parametrize(
    "data,filename,code",
    [
        (b"not a zip", "x.docx", "bad_template"),
        (_template(), "x.pdf", "not_docx"),
    ],
)
def test_bad_templates_are_refused(as_caller, data, filename, code):
    admin = as_caller("user_admin", _org(), role="org:admin")
    r = admin.put(
        "/api/org/report-template",
        json={"name": "T", "filename": filename, "docx_base64": base64.b64encode(data).decode()},
    )
    assert r.status_code == 400 and r.json()["detail"]["code"] == code


def test_macro_and_bodyless_templates_are_refused():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document><w:body></w:body></w:document>")
    with pytest.raises(report_docx.TemplateError, match="page setup"):
        report_docx.check_template(buf.getvalue())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document><w:body><w:sectPr/></w:body></w:document>")
        z.writestr("word/vbaProject.bin", b"x")
    with pytest.raises(report_docx.TemplateError, match="Macro"):
        report_docx.check_template(buf.getvalue())
    with pytest.raises(report_docx.TemplateError, match="4 MB"):
        report_docx.check_template(b"x" * (report_docx.TEMPLATE_MAX_BYTES + 1))


def test_repeated_part_names_cannot_unpack_past_the_budget():
    """zipfile reads a repeated name as its last entry. Empty copies declared
    first must not each unpack the large last one."""
    import warnings

    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns on a duplicate name
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr(
                "word/document.xml",
                "<w:document><w:body><w:p/><w:sectPr/></w:body></w:document>",
            )
            for _ in range(50):
                z.writestr("word/media/pad.bin", b"")
            z.writestr("word/media/pad.bin", b"\0" * 100_000)
    data = buf.getvalue()
    declared = sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(data)).infolist())
    assert declared < 101_000
    with pytest.raises(report_docx.TemplateError):
        report_docx.check_template(data)
    with pytest.raises(report_docx.TemplateError):
        report_docx._unpack(data)


def _docx(document: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", document)
    return buf.getvalue()


def test_page_setup_search_is_linear_in_a_hostile_template():
    """Many unclosed <w:sectPr> starts once made the page-setup search rescan the
    rest of the document from each one. It must stay fast, refused or accepted."""
    import time

    unclosed = "<w:sectPr>" * 20_000
    t0 = time.monotonic()
    with pytest.raises(report_docx.TemplateError, match="page setup"):
        report_docx.check_template(_docx(f"<w:document><w:body>{unclosed}</w:body></w:document>"))
    assert time.monotonic() - t0 < 0.5

    accepted = _docx(
        f'<w:document xmlns:w="{W}"><w:body>{unclosed}'
        '<w:sectPr><w:headerReference w:type="default" r:id="rId8"/></w:sectPr>'
        "</w:body></w:document>"
    )
    t0 = time.monotonic()
    report_docx.check_template(accepted)
    report_docx.fill_template(accepted, report_docx.ReportDoc("T", "", SECTIONS))
    assert time.monotonic() - t0 < 0.5


def test_last_sect_pr_is_the_body_page_setup():
    xml = (
        "<w:body><w:p><w:pPr><w:sectPr><w:pgSz/></w:sectPr></w:pPr></w:p>"
        '<w:sectPr w:rsidR="1"><w:sectPrChange w:id="1"/><w:pgSz w:w="12240"/></w:sectPr>'
        "</w:body>"
    )
    assert report_docx._last_sect_pr(xml) == (
        '<w:sectPr w:rsidR="1"><w:sectPrChange w:id="1"/><w:pgSz w:w="12240"/></w:sectPr>'
    )
    assert report_docx._last_sect_pr("<w:body><w:sectPr/></w:body>") == "<w:sectPr/>"
    assert report_docx._last_sect_pr("<w:body><w:sectPrChange/></w:body>") is None


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _part(docx: bytes, name: str) -> str:
    return zipfile.ZipFile(io.BytesIO(docx)).read(name).decode()


def test_export_uses_the_template_and_keeps_its_page_setup(as_caller):
    org = _org()
    admin = as_caller("user_admin", org, role="org:admin")
    admin.put(
        "/api/org/report-template",
        json={
            "name": "L",
            "filename": "l.docx",
            "docx_base64": base64.b64encode(_template()).decode(),
        },
    )
    c = as_caller("user_a", org)
    rep = _new(c, approve=True).json()["report"]

    r = c.get(f"/api/org/reports/{rep['id']}/export", params={"format": "docx"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert r.headers["x-report-template"] == "organization"
    assert "attachment" in r.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "word/media/letterhead.png" in names and "word/header1.xml" in names
    xml = _part(r.content, "word/document.xml")
    assert "Placeholder body text" not in xml
    assert "Weekly report: Higher education" in xml and "Two bills moved this week." in xml
    # Empty sections are left out.
    assert ">Notes<" not in xml
    # Headers before footers, page setup kept.
    sect = xml[xml.index("<w:sectPr") :]
    assert sect.index("headerReference") < sect.index("footerReference")
    assert 'w:top="2000"' in sect and "<w:titlePg/>" in sect
    # The bill's address is a link.
    rels = _part(r.content, "word/_rels/document.xml.rels")
    assert (
        'Target="https://arkleg.state.ar.us/Bills/Detail?id=HB1001"' in rels and 'Id="rId7"' in rels
    )
    assert '<w:hyperlink r:id="rIdSgReportLink1">' in xml

    t = c.get(f"/api/org/reports/{rep['id']}/export", params={"format": "text"})
    assert t.status_code == 200 and t.text.startswith("Weekly report: Higher education\n")
    assert "MOVED THIS WEEK" in t.text and "Approved " in t.text


def test_export_without_a_template_is_a_plain_word_file(as_caller):
    c = as_caller("user_a", _org())
    rep = _new(
        c, approve=True, sections=[{"heading": "Summary", "text": "A & B <ok> \x07"}]
    ).json()["report"]
    r = c.get(f"/api/org/reports/{rep['id']}/export")
    assert r.status_code == 200 and r.headers["x-report-template"] == "plain"
    xml = _part(r.content, "word/document.xml")
    assert "A &amp; B &lt;ok&gt; " in xml and "\x07" not in xml
    # A well-formed package Word can open.
    import xml.dom.minidom as md

    for name in (
        "[Content_Types].xml",
        "_rels/.rels",
        "word/document.xml",
        "word/_rels/document.xml.rels",
    ):
        md.parseString(_part(r.content, name))


def test_fill_adds_the_r_namespace_when_missing():
    doc = (
        f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body><w:p/>'
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr></w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", doc)
    out = report_docx.fill_template(
        buf.getvalue(),
        report_docx.ReportDoc("T", "", [{"heading": "H", "text": "https://example.org/a"}]),
    )
    import xml.dom.minidom as md

    md.parseString(_part(out, "word/document.xml"))
    assert "rIdSgReportLink1" in _part(out, "word/_rels/document.xml.rels")


async def test_org_deletion_purges_reports_and_template(as_caller):
    org = _org()
    admin = as_caller("user_admin", org, role="org:admin")
    admin.put(
        "/api/org/report-template",
        json={
            "name": "L",
            "filename": "l.docx",
            "docx_base64": base64.b64encode(_template()).decode(),
        },
    )
    rep = _new(admin).json()["report"]
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.conftest import TEST_DB_URL

    engine = create_async_engine(TEST_DB_URL)
    async with async_sessionmaker(engine)() as s:
        await account_purge.purge_clerk_org(s, org)
        await s.commit()
    await engine.dispose()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM org_reports WHERE tenant_key = $1", f"org:{org}"
            )
            == 0
        )
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM org_report_revisions WHERE report_id = $1",
                uuid.UUID(rep["id"]),
            )
            == 0
        )
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM org_report_templates WHERE tenant_key = $1", f"org:{org}"
            )
            == 0
        )
    finally:
        await conn.close()
