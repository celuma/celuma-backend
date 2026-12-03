"""Céluma 1.5 (#97): report-level structure and continuation-band formatting over HTTP.

Contract (celuma-engineering, proposed): `specs/reports/templates.md` ("Report-level structure and
band formatting"), `specs/reports/renderer.md`, ADR 0028. The overrides travel in the report's own
JSON body (`base_order`/`section_order` and the optional `report_layout` block); the frozen
`rendering_snapshot.template`, the live template, other reports and signed emissions never change.
Template band defaults are part of `template_json` and are frozen with the snapshot.
"""
from __future__ import annotations

import json
import uuid

from sqlmodel import select

from app.models.enums import ReportStatus, ReviewStatus, SampleState
from app.models.laboratory import Sample
from app.models.report import Report, ReportTemplate, ReportVersion
from app.models.report_letterhead import ReportLetterhead
from app.models.storage import StorageObject
from app.services.report_template_hash import hash_clinical_template_block

from .conftest import FakeS3Service
from .factories import (
    assign_reviewer,
    assign_to_order,
    auth_headers,
    create_branch,
    create_default_letterhead,
    create_order,
    create_report,
    create_sample,
    create_tenant,
    create_user,
)
from .test_report_amendments import _fingerprint, _open, _version, lab  # noqa: F401  (fixture)

CUSTOM_BASE = "rpt_base_5e1f00aa77c3"
CUSTOM_SECTION = "rpt_section_9d0c11ee2a4b"

TEMPLATE_JSON = {
    "base": {
        "order_code": {"is_visible": True, "label": "Código de orden", "value": ""},
        "patient": {
            "is_visible": True, "label": "Paciente", "value": "", "repeat_on_every_page": True,
            "band_style": {"size_pt": 9},
        },
        "expediente": {"is_visible": False, "label": "Expediente", "value": ""},
    },
    "sections": {
        "section_microscopic": {"is_visible": True, "label": "Descripción microscópica", "type": "richtext", "content": ""},
    },
    "base_order": ["order_code", "patient", "expediente"],
    "section_order": ["section_microscopic"],
}


def _layout():
    return {
        "version": 1,
        "added_base": ["expediente", CUSTOM_BASE],
        "added_sections": [CUSTOM_SECTION],
        "repeat": {"order_code": True, "expediente": True},
        "band_style": {"patient": {"bold": True}, "order_code": {"size_pt": 11, "italic": True}},
    }


def _customized_body():
    base = {k: dict(v) for k, v in TEMPLATE_JSON["base"].items()}
    base["expediente"]["is_visible"] = True
    base[CUSTOM_BASE] = {"is_visible": True, "label": "Lote sintético", "value": "L-01", "type": "text", "is_custom": True}
    sections = {k: dict(v) for k, v in TEMPLATE_JSON["sections"].items()}
    sections[CUSTOM_SECTION] = {
        "is_visible": True, "label": "Comentario adicional", "type": "richtext",
        "content": "<p>Texto sintético</p>", "is_custom": True,
    }
    return {
        "base": base,
        "sections": sections,
        # Reordered: the added section first, the custom field before the patient.
        "base_order": ["expediente", CUSTOM_BASE, "patient", "order_code"],
        "section_order": [CUSTOM_SECTION, "section_microscopic"],
        "report_layout": _layout(),
    }


def _plain_body():
    return {
        "base": {k: dict(v) for k, v in TEMPLATE_JSON["base"].items()},
        "sections": {k: dict(v) for k, v in TEMPLATE_JSON["sections"].items()},
        "base_order": list(TEMPLATE_JSON["base_order"]),
        "section_order": list(TEMPLATE_JSON["section_order"]),
    }


def _template(session, tenant, template_json=None):
    template = ReportTemplate(
        tenant_id=tenant.id,
        name=f"Plantilla {uuid.uuid4().hex[:6]}",
        template_json=json.loads(json.dumps(template_json or TEMPLATE_JSON)),
        is_active=True,
    )
    session.add(template)
    session.commit()
    session.refresh(template)
    if not session.exec(select(ReportLetterhead).where(ReportLetterhead.tenant_id == tenant.id)).first():
        create_default_letterhead(session, tenant)
    return template


def _create(client, tenant, branch, order, user, template, body):
    return client.post(
        "/api/v1/reports/",
        json={
            "tenant_id": str(tenant.id),
            "branch_id": str(branch.id),
            "order_id": str(order.id),
            "template": template.template_json,
            "template_id": str(template.id),
            "template_hash": hash_clinical_template_block(template.template_json),
            "report": body,
        },
        headers=auth_headers(user),
    )


def _new_version(client, tenant, branch, order, user, report_id, body):
    return client.post(
        f"/api/v1/reports/{report_id}/new_version",
        json={
            "tenant_id": str(tenant.id),
            "branch_id": str(branch.id),
            "order_id": str(order.id),
            "report": body,
        },
        headers=auth_headers(user),
    )


def _stored_body(client, user, report_id):
    resp = client.get(f"/api/v1/reports/{report_id}/full", headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    return resp.json()["report"]["report"]


def _setup(session):
    tenant = create_tenant(session)
    branch = create_branch(session, tenant)
    user = create_user(session, tenant, email="author@layout97.example")
    return tenant, branch, user


class TestCreationAndSaves:
    def test_overrides_are_stored_with_the_report_and_never_touch_the_snapshot_or_template(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-1")
        template = _template(session, tenant)
        resp = _create(client, tenant, branch, order, user, template, _customized_body())
        assert resp.status_code == 200, resp.text
        body = _stored_body(client, user, resp.json()["id"])

        assert body["report_layout"] == _layout()
        assert body["base_order"] == ["expediente", CUSTOM_BASE, "patient", "order_code"]
        assert body["section_order"] == [CUSTOM_SECTION, "section_microscopic"]
        assert body["base"][CUSTOM_BASE]["label"] == "Lote sintético"
        assert body["sections"][CUSTOM_SECTION]["content"] == "<p>Texto sintético</p>"
        # The frozen template is the template as it was, captured band default included.
        frozen = body["rendering_snapshot"]["template"]
        assert frozen["base"]["patient"]["band_style"] == {"size_pt": 9}
        assert CUSTOM_BASE not in frozen["base"] and CUSTOM_SECTION not in frozen["sections"]
        assert frozen["base"]["expediente"]["is_visible"] is False
        assert "report_layout" not in frozen
        session.expire_all()
        assert session.get(ReportTemplate, template.id).template_json == TEMPLATE_JSON
        # The added server-owned field is resolved by the server (empty expediente here).
        assert body["base"]["expediente"]["value"] == ""

    def test_a_save_updates_the_overrides_and_a_save_without_them_clears_them(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-2")
        template = _template(session, tenant)
        created = _create(client, tenant, branch, order, user, template, _plain_body())
        assert created.status_code == 200, created.text
        report_id = created.json()["id"]
        assert "report_layout" not in _stored_body(client, user, report_id)

        saved = _new_version(client, tenant, branch, order, user, report_id, _customized_body())
        assert saved.status_code == 200, saved.text
        reopened = _stored_body(client, user, report_id)
        assert reopened["report_layout"] == _layout()
        assert reopened["rendering_snapshot"]["template"] == _stored_snapshot_template(session, report_id, 1)

        # Resetting everything is saving the body without the block.
        cleared = _new_version(client, tenant, branch, order, user, report_id, _plain_body())
        assert cleared.status_code == 200, cleared.text
        assert "report_layout" not in _stored_body(client, user, report_id)

    def test_invalid_overrides_are_refused_before_any_durable_effect(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-3")
        template = _template(session, tenant)
        bad = _customized_body()
        bad["report_layout"]["band_style"]["patient"] = {"size_pt": 72}
        refused = _create(client, tenant, branch, order, user, template, bad)
        assert refused.status_code == 422, refused.text
        session.expire_all()
        assert session.exec(select(Report).where(Report.order_id == order.id)).first() is None

        created = _create(client, tenant, branch, order, user, template, _plain_body())
        report_id = created.json()["id"]
        bad_save = _customized_body()
        bad_save["report_layout"]["added_base"] = ["patient"]  # already visible in the template
        refused_save = _new_version(client, tenant, branch, order, user, report_id, bad_save)
        assert refused_save.status_code == 422, refused_save.text
        session.expire_all()
        versions = session.exec(select(ReportVersion).where(ReportVersion.report_id == uuid.UUID(report_id))).all()
        assert [v.version_no for v in versions] == [1]

    def test_another_report_of_the_same_template_keeps_the_template_structure(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        first = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-4"),
                        user, template, _customized_body())
        second = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-5"),
                         user, template, _plain_body())
        assert first.status_code == 200 and second.status_code == 200
        other = _stored_body(client, user, second.json()["id"])
        assert "report_layout" not in other
        assert other["base_order"] == TEMPLATE_JSON["base_order"]
        assert CUSTOM_BASE not in other["base"]

    def test_a_template_edit_applies_to_new_reports_only(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        draft = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-6"),
                        user, template, _plain_body())
        assert draft.status_code == 200
        edited = json.loads(json.dumps(TEMPLATE_JSON))
        edited["base"]["patient"]["band_style"] = {"size_pt": 12, "underline": True}
        updated = client.put(
            f"/api/v1/reports/templates/{template.id}", json={"template_json": edited}, headers=auth_headers(user),
        )
        assert updated.status_code == 200, updated.text
        # The draft keeps its captured default, also across a later save.
        draft_id = draft.json()["id"]
        saved = _new_version(client, tenant, branch, _order_of(session, draft_id), user, draft_id, _plain_body())
        assert saved.status_code == 200, saved.text
        assert _stored_body(client, user, draft_id)["rendering_snapshot"]["template"]["base"]["patient"]["band_style"] == {"size_pt": 9}
        session.expire_all()
        fresh_template = session.get(ReportTemplate, template.id)
        new_report = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-7"),
                             user, fresh_template, _plain_body())
        assert new_report.status_code == 200, new_report.text
        assert _stored_body(client, user, new_report.json()["id"])["rendering_snapshot"]["template"]["base"]["patient"]["band_style"] == {
            "size_pt": 12, "underline": True,
        }

    def test_invalid_template_band_styles_are_refused(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        bad = json.loads(json.dumps(TEMPLATE_JSON))
        bad["base"]["patient"]["band_style"] = {"size_pt": 30}
        resp = client.put(f"/api/v1/reports/templates/{template.id}", json={"template_json": bad}, headers=auth_headers(user))
        assert resp.status_code == 422, resp.text
        session.expire_all()
        assert session.get(ReportTemplate, template.id).template_json == TEMPLATE_JSON
        created = client.post(
            "/api/v1/reports/templates/", json={"name": "Mala", "template_json": bad}, headers=auth_headers(user),
        )
        assert created.status_code == 422, created.text


class TestFirstPageSizeAndMatch:
    """#97 refinement (2026-12-01): page-1 size of any visible field and the opt-in
    `match_first_page` band mode travel in the same body block and template keys."""

    def test_report_overrides_are_stored_reopened_and_cleared(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-FP1")
        template = _template(session, tenant)
        body = _customized_body()
        body["report_layout"]["first_page_style"] = {"patient": {"size_pt": 14}, CUSTOM_BASE: {"size_pt": 9}}
        body["report_layout"]["band_style"]["patient"] = {"match_first_page": True}
        created = _create(client, tenant, branch, order, user, template, body)
        assert created.status_code == 200, created.text
        report_id = created.json()["id"]
        stored = _stored_body(client, user, report_id)
        assert stored["report_layout"]["first_page_style"] == {"patient": {"size_pt": 14}, CUSTOM_BASE: {"size_pt": 9}}
        assert stored["report_layout"]["band_style"]["patient"] == {"match_first_page": True}
        assert "first_page_style" not in stored["rendering_snapshot"]["template"]["base"]["patient"]

        cleared = _new_version(client, tenant, branch, order, user, report_id, _plain_body())
        assert cleared.status_code == 200, cleared.text
        assert "report_layout" not in _stored_body(client, user, report_id)

    def test_invalid_first_page_overrides_are_refused(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-FP2")
        template = _template(session, tenant)
        for bad_layout in (
            {"version": 1, "first_page_style": {"patient": {"size_pt": 30}}},
            {"version": 1, "first_page_style": {"expediente": {"size_pt": 12}}},  # hidden, not added
            {"version": 1, "first_page_style": {"patient": {"bold": True}}},
            {"version": 1, "band_style": {"patient": {"match_first_page": "si"}}},
        ):
            body = _plain_body()
            body["report_layout"] = bad_layout
            refused = _create(client, tenant, branch, order, user, template, body)
            assert refused.status_code == 422, (bad_layout, refused.text)
        session.expire_all()
        assert session.exec(select(Report).where(Report.order_id == order.id)).first() is None

    def test_template_defaults_are_frozen_for_new_reports_only(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        draft = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-FP3"),
                        user, template, _plain_body())
        assert draft.status_code == 200, draft.text
        edited = json.loads(json.dumps(TEMPLATE_JSON))
        edited["base"]["patient"]["first_page_style"] = {"size_pt": 12}
        edited["base"]["patient"]["band_style"] = {"match_first_page": True}
        edited["base"]["order_code"]["first_page_style"] = {"size_pt": 11}
        updated = client.put(
            f"/api/v1/reports/templates/{template.id}", json={"template_json": edited}, headers=auth_headers(user),
        )
        assert updated.status_code == 200, updated.text
        old = _stored_body(client, user, draft.json()["id"])["rendering_snapshot"]["template"]["base"]
        assert "first_page_style" not in old["patient"] and old["patient"]["band_style"] == {"size_pt": 9}
        session.expire_all()
        fresh = session.get(ReportTemplate, template.id)
        new_report = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-FP4"),
                             user, fresh, _plain_body())
        assert new_report.status_code == 200, new_report.text
        frozen = _stored_body(client, user, new_report.json()["id"])["rendering_snapshot"]["template"]["base"]
        assert frozen["patient"]["first_page_style"] == {"size_pt": 12}
        assert frozen["patient"]["band_style"] == {"match_first_page": True}
        assert frozen["order_code"]["first_page_style"] == {"size_pt": 11}

    def test_invalid_template_first_page_styles_are_refused(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        bad = json.loads(json.dumps(TEMPLATE_JSON))
        bad["base"]["order_code"]["first_page_style"] = {"size_pt": 7}
        resp = client.put(f"/api/v1/reports/templates/{template.id}", json={"template_json": bad}, headers=auth_headers(user))
        assert resp.status_code == 422, resp.text
        session.expire_all()
        assert session.get(ReportTemplate, template.id).template_json == TEMPLATE_JSON


class TestBandLayout:
    """#97: `band_layout` (continuous/lines) — template default frozen for new reports, report
    override stored with the body and cleared by saving without it."""

    def test_template_default_is_frozen_and_a_report_overrides_or_resets_it(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        before = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-BL1"),
                         user, template, _plain_body())
        assert before.status_code == 200, before.text
        edited = json.loads(json.dumps(TEMPLATE_JSON))
        edited["band_layout"] = "lines"
        updated = client.put(f"/api/v1/reports/templates/{template.id}", json={"template_json": edited}, headers=auth_headers(user))
        assert updated.status_code == 200, updated.text
        assert "band_layout" not in _stored_body(client, user, before.json()["id"])["rendering_snapshot"]["template"]

        session.expire_all()
        order = create_order(session, tenant, branch, order_code="ORD-L97-BL2")
        created = _create(client, tenant, branch, order, user, session.get(ReportTemplate, template.id), _plain_body())
        assert created.status_code == 200, created.text
        report_id = created.json()["id"]
        assert _stored_body(client, user, report_id)["rendering_snapshot"]["template"]["band_layout"] == "lines"

        body = _plain_body()
        body["report_layout"] = {"version": 1, "band_layout": "continuous"}
        saved = _new_version(client, tenant, branch, order, user, report_id, body)
        assert saved.status_code == 200, saved.text
        assert _stored_body(client, user, report_id)["report_layout"] == {"version": 1, "band_layout": "continuous"}
        reset = _new_version(client, tenant, branch, order, user, report_id, _plain_body())
        assert reset.status_code == 200, reset.text
        stored = _stored_body(client, user, report_id)
        assert "report_layout" not in stored
        assert stored["rendering_snapshot"]["template"]["band_layout"] == "lines"

    def test_invalid_layouts_are_refused(self, client, session):
        tenant, branch, user = _setup(session)
        template = _template(session, tenant)
        body = _plain_body()
        body["report_layout"] = {"version": 1, "band_layout": "grid"}
        refused = _create(client, tenant, branch, create_order(session, tenant, branch, order_code="ORD-L97-BL3"),
                          user, template, body)
        assert refused.status_code == 422, refused.text
        bad = json.loads(json.dumps(TEMPLATE_JSON))
        bad["band_layout"] = "Por líneas"
        resp = client.put(f"/api/v1/reports/templates/{template.id}", json={"template_json": bad}, headers=auth_headers(user))
        assert resp.status_code == 422, resp.text


def _order_of(session, report_id):
    session.expire_all()
    report = session.get(Report, uuid.UUID(report_id))
    from app.models.laboratory import Order

    return session.get(Order, report.order_id)


def _stored_snapshot_template(session, report_id, version_no):
    session.expire_all()
    version = session.exec(
        select(ReportVersion).where(ReportVersion.report_id == uuid.UUID(report_id), ReportVersion.version_no == version_no)
    ).one()
    storage = session.get(StorageObject, version.json_storage_id)
    return json.loads(FakeS3Service.store[storage.object_key])["rendering_snapshot"]["template"]


class TestAuthorizationBoundaries:
    def test_overrides_need_content_edit_rights_and_the_same_tenant(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-8")
        template = _template(session, tenant)
        report_id = _create(client, tenant, branch, order, user, template, _plain_body()).json()["id"]

        viewer = create_user(session, tenant, email="viewer@layout97.example", roles=("viewer",))
        denied = _new_version(client, tenant, branch, order, viewer, report_id, _customized_body())
        assert denied.status_code == 403, denied.text

        other_tenant = create_tenant(session, name="Otro laboratorio")
        other_branch = create_branch(session, other_tenant, code="OTHER")
        outsider = create_user(session, other_tenant, email="outsider@layout97.example")
        foreign = _new_version(client, other_tenant, other_branch, order, outsider, report_id, _customized_body())
        assert foreign.status_code in (403, 404), foreign.text
        assert "report_layout" not in _stored_body(client, user, report_id)

    def test_overrides_cannot_change_a_report_in_review(self, client, session):
        tenant, branch, user = _setup(session)
        order = create_order(session, tenant, branch, order_code="ORD-L97-9")
        report, _ = create_report(session, tenant, branch, order, status=ReportStatus.APPROVED, created_by=user)
        resp = _new_version(client, tenant, branch, order, user, str(report.id), {
            "base": {}, "sections": {}, "report_layout": {"version": 1, "added_base": ["patient"]},
        })
        assert resp.status_code == 409, resp.text


class TestServerOwnedAdditions:
    def test_an_added_sample_codes_field_is_resolved_and_checked_at_submission(self, client, session, stub_pdf_render):
        tenant = create_tenant(session)
        branch = create_branch(session, tenant)
        order = create_order(session, tenant, branch, order_code="ORD-L97-SC")
        for code in ("SC-2", "SC-1"):
            create_sample(session, tenant, branch, order, sample_code=code, state=SampleState.READY)
        author = create_user(session, tenant, email="author@sc97.example", roles=("pathologist",))
        reviewer = create_user(session, tenant, email="rev@sc97.example", roles=("reviewer",))
        assignee = create_user(session, tenant, email="tech@sc97.example", roles=("lab_tech",))
        report, _ = create_report(session, tenant, branch, order, status=ReportStatus.DRAFT, created_by=author, authored_by=author)
        assign_reviewer(session, order, reviewer, report=report, status=ReviewStatus.PENDING)
        assign_to_order(session, tenant, order, assignee)

        # The frozen template (factory snapshot) does not declare sample_codes: the report adds it.
        body = {
            "base": {"sample_codes": {"is_visible": True, "label": "Códigos de muestra", "value": "FORJADO"}},
            "sections": {}, "base_order": ["sample_codes"], "section_order": [],
            "report_layout": {"version": 1, "added_base": ["sample_codes"], "repeat": {"sample_codes": True}},
        }
        saved = _new_version(client, tenant, branch, order, author, str(report.id), body)
        assert saved.status_code == 200, saved.text
        assert _stored_body(client, author, str(report.id))["base"]["sample_codes"]["value"] == "SC-1, SC-2"

        # A sample registered after the save makes the stored value stale: submission is refused.
        create_sample(session, tenant, branch, order, sample_code="SC-3", state=SampleState.READY)
        blocked = client.post(f"/api/v1/reports/{report.id}/submit", json={}, headers=auth_headers(author))
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "report_sample_codes_stale"
        assert _new_version(client, tenant, branch, order, author, str(report.id), body).status_code == 200
        submitted = client.post(f"/api/v1/reports/{report.id}/submit", json={}, headers=auth_headers(author))
        assert submitted.status_code == 200, submitted.text
        assert session.exec(select(Sample).where(Sample.order_id == order.id)).all()


class TestAmendments:
    def test_an_amendment_draft_takes_overrides_and_the_signed_emission_stays_frozen(self, client, session, lab):  # noqa: F811
        report, v1 = lab["report"], lab["v1"]
        original = _fingerprint(session, v1)
        opened = _open(client, lab)
        assert opened.status_code == 200, opened.text
        body = {
            "base": {"patient": {"is_visible": True, "label": "Paciente", "value": "Paciente Sintético"}},
            "sections": {}, "base_order": ["patient", "diagnosis"], "section_order": [],
            "amendment": {"change_note": "Se agrega el paciente en las páginas siguientes."},
            "report_layout": {
                "version": 1, "added_base": ["patient"], "repeat": {"patient": True},
                "band_style": {"patient": {"size_pt": 10, "underline": True}},
            },
        }
        saved = client.post(
            f"/api/v1/reports/{report.id}/new_version",
            json={"tenant_id": str(lab["tenant"].id), "branch_id": str(lab["branch"].id),
                  "order_id": str(lab["order"].id), "report": body},
            headers=auth_headers(lab["author"]),
        )
        assert saved.status_code == 200, saved.text
        draft = _version(session, report, 3)
        stored = json.loads(FakeS3Service.store[session.get(StorageObject, draft.json_storage_id).object_key])
        assert stored["report_layout"]["band_style"] == {"patient": {"size_pt": 10, "underline": True}}
        assert stored["amendment"]["change_note"].startswith("Se agrega")
        assert _fingerprint(session, v1) == original
        # Opening the amendment copied the delivered body, which had no overrides.
        opened_copy = _version(session, report, 2)
        copied = json.loads(FakeS3Service.store[session.get(StorageObject, opened_copy.json_storage_id).object_key])
        assert "report_layout" not in copied
