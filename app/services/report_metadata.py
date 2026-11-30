"""Céluma 1.3.1 Block D — server-authoritative resolution of the three
system base fields CEL-131-04 (plan) / CEL-131-07 (prompt label; see
docs/celuma-1.3.1/block-d/report-metadata-contract.md for the ticket-id note)
requires the generated report to show:

    reception_date          earliest non-null Sample.received_at for the
                             report's Order — "the case first entered the lab"
    requesting_physician     the Order's requesting/referring physician —
                             never the pathologist, reviewer or signer
    delivery_date            the report's signature date — unavailable until
                             the report is actually signed

Céluma 1.4 (#16) adds a fourth server-owned key, `expediente` (the order's optional request
reference), under exactly the same rules, and makes `requesting_physician` a list of names.
Céluma 1.4 (#12) adds a fifth, `sample_codes`: the actual codes of the order's linked samples, so the
author never types them again (see `resolve_sample_codes`).

These are NOT a parallel metadata representation: they are ordinary entries
in `ReportContent.base` (`docs/celuma-1.3.1/...`; see
`celuma-frontend/src/models/report.ts` `ReportBaseFieldConfig`), the same
architecture `order_code`, `patient` and `patient_age` already use. The
physician field reuses the EXISTING `requesting_physician` base-field key
rather than inventing a fourth key — Céluma already renders it, client-side,
as "Médico solicitante". What changes here is that the backend becomes the
authority for all three, by the same pattern Block A established for
`signatureMetadata` (`report_presentation.py`): overwrite the specific JSON
keys with server-resolved data, discarding whatever the client submitted, so
a direct API call cannot forge official clinical metadata.

**Presence is server-guaranteed, not client-controlled.** Omitting a key
from the submitted `body["base"]` must not be a way to suppress an official
field: for each of the three, if the report's EFFECTIVE TEMPLATE declares it
(the frozen `rendering_snapshot.template` for V2, `Report.template` for
Legacy — the same distinction Block A's `signature_defaults_from_template`
call site already makes), the backend creates the entry from that
declaration and then sets the authoritative value.

The converse is equally deliberate: a field the effective template does NOT
declare is never injected. A report created before 1.3.1 carries a frozen
template that predates these fields, and it must not silently acquire one on
a later save — its snapshot is what that clinical document was authored
against.

`delivery_date` is handled separately, by `embed_delivery_date_at_signing`,
because that value does not exist until the report is actually signed — see
its own docstring for why it cannot be resolved at the same time as the other
two.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import Optional, Union
from urllib.parse import unquote, urlsplit

from sqlmodel import Session, select

from app.core.soft_removal import INCLUDE_REMOVED
from app.models.enums import EventType
from app.models.events import OrderEvent
from app.models.laboratory import Order, Sample, SampleImage
from app.models.report import ReportVersion
from app.services import order_management
from app.services.report_layout import report_declares_base_field
from app.models.storage import StorageObject
from app.models.user import AppUser
from app.services.s3 import S3Service
from app.services.usage_thresholds import record_storage_delta_with_thresholds

logger = logging.getLogger(__name__)

RECEPTION_DATE_BASE_KEY = "reception_date"
DELIVERY_DATE_BASE_KEY = "delivery_date"
# The canonical existing key — see module docstring on why this is not a new
# "physician_name" field.
PHYSICIAN_NAME_BASE_KEY = "requesting_physician"
# Céluma 1.4 (#16): the order's optional textual request reference. A separate key — it is never a
# physician name and never an order/sample code.
EXPEDIENTE_BASE_KEY = "expediente"
# Céluma 1.4 (#12): the persisted codes of the order's linked samples. Consumed as-is: allocation,
# counters and code correction belong to the numbering / correction services, not to this module.
SAMPLE_CODES_BASE_KEY = "sample_codes"
#: Separator between codes in the stored value. The renderer wraps at the spaces, so a long list
#: flows onto further lines instead of being cropped.
SAMPLE_CODES_SEPARATOR = ", "

#: The three server-owned fields, in the order `DEFAULT_BASE_FIELDS` declares
#: them (report.ts) and `v1_3_1` §3b writes them.
_SYSTEM_METADATA_KEYS = (
    PHYSICIAN_NAME_BASE_KEY,
    EXPEDIENTE_BASE_KEY,
    SAMPLE_CODES_BASE_KEY,
    RECEPTION_DATE_BASE_KEY,
    DELIVERY_DATE_BASE_KEY,
)


def format_date_es_mx(value: Optional[Union[datetime, date]]) -> str:
    """Date-only, unpadded day/month/year — the exact shape
    `toLocaleDateString('es-MX')` already produces everywhere else in the
    product (report_editor.tsx's sample dates, patient_portal.tsx's
    publication date). No server-side date formatter existed before this;
    this is the one canonical implementation, used by both reception_date and
    delivery_date so the two never drift into different formats."""
    if value is None:
        return ""
    return f"{value.day}/{value.month}/{value.year}"


def resolve_reception_date(session: Session, order_id) -> str:
    """Earliest non-null `Sample.received_at` across every sample of the
    order — "the date the case first entered the laboratory". Deliberately
    does NOT fall back to `collected_at`, `Sample.created_at` or
    `Order.created_at`: those are different facts (collection, record
    creation, order registration), and a report showing "unavailable" is
    correct when nobody has actually recorded a reception date, whereas
    inventing one from an unrelated timestamp would not be."""
    earliest = session.exec(
        select(Sample.received_at)
        .where(Sample.order_id == order_id, Sample.received_at.is_not(None))
        .order_by(Sample.received_at.asc())
    ).first()
    return format_date_es_mx(earliest)


def resolve_requesting_physician_name(session: Session, order: Order) -> str:
    """The order's external requesting physicians, as one line. Céluma 1.4 (#16): an order has a SET
    of physicians (no primary), listed in the order the user chose and joined with "; ". Catalog entries
    first (the join table, with the pre-1.4 single column as fallback inside
    `order_management.order_physicians`); the legacy free-text `Order.requested_by` only when no
    catalog entry is linked. Tenant-scoped: a catalog row from another tenant is treated as absent
    rather than leaked. An expediente is NOT part of this line (see `resolve_expediente`)."""
    physicians = order_management.order_physicians(session, order)
    if physicians:
        return "; ".join(order_management.physician_name(p) for p in physicians)
    return order.requested_by or ""


def resolve_expediente(order: Order) -> str:
    """The order's textual request reference, verbatim (leading zeroes preserved), or empty."""
    return order.expediente or ""


def _natural_key(code: str) -> tuple:
    """Digit-aware sort key, so `M-2` precedes `M-10` (generated codes carry a counter)."""
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part)
                 for part in re.split(r"(\d+)", code) if part != "")


def resolve_sample_codes(session: Session, order: Order) -> str:
    """The actual `sample_code` of every sample linked to the order, as one line.

    Tenant-scoped (a sample of another tenant is never listed), and operationally removed samples
    are already excluded by the session-wide soft-removal criteria (`app/core/soft_removal.py`).
    `Sample` carries no registration timestamp, so the stable order is the natural (digit-aware)
    order of the codes themselves, ties broken by id: deterministic for any set, and the same
    order the automatic numbering issues them in. No samples means an empty value, never a
    placeholder. Codes are read, never allocated or altered here."""
    rows = session.exec(
        select(Sample.sample_code, Sample.id).where(
            Sample.order_id == order.id, Sample.tenant_id == order.tenant_id
        )
    ).all()
    ordered = sorted(
        ((code or "").strip(), str(sample_id)) for code, sample_id in rows if (code or "").strip()
    )
    ordered.sort(key=lambda row: (_natural_key(row[0]), row[1]))
    return SAMPLE_CODES_SEPARATOR.join(code for code, _ in ordered)


SAMPLE_CODES_STALE_CODE = "report_sample_codes_stale"


def stale_sample_codes(session: Session, order: Optional[Order], body: Optional[dict]) -> Optional[tuple[str, str]]:
    """`(stored, current)` when the report's frozen template declares `sample_codes` and the stored value
    no longer equals the order's current codes; `None` when the field is not declared or is up to date.

    Used at the one boundary that matters, submission for review (under the order lock): a code can only
    be corrected while no review/approval/signing evidence exists, so a value that is current at submission
    stays current for the whole review and signing. A stale one is refused rather than silently rewritten,
    because the author must see (and save) exactly the content that goes to review."""
    if order is None or not isinstance(body, dict):
        return None
    snapshot = body.get("rendering_snapshot")
    template = snapshot.get("template") if isinstance(snapshot, dict) else None
    # Céluma 1.5 (#97): a report may add the field itself (`report_layout`).
    if SAMPLE_CODES_BASE_KEY not in declared_base_fields(template) and not report_declares_base_field(
        body, SAMPLE_CODES_BASE_KEY
    ):
        return None
    base = body.get("base")
    entry = base.get(SAMPLE_CODES_BASE_KEY) if isinstance(base, dict) else None
    stored = entry.get("value") if isinstance(entry, dict) else ""
    stored = stored if isinstance(stored, str) else ""
    current = resolve_sample_codes(session, order)
    return None if stored == current else (stored, current)


def without_removed_sample_figures(
    session: Session, body: Optional[dict], order_id, tenant_id,
) -> Optional[dict]:
    """Omit figures whose source sample or gallery image was removed from this order."""
    sections = body.get("sections") if isinstance(body, dict) else None
    if not isinstance(sections, dict):
        return body
    image_sections = {
        key: section for key, section in sections.items()
        if isinstance(section, dict) and section.get("type") == "images"
        and isinstance(section.get("content"), list) and section["content"]
    }
    if not image_sections:
        return body
    removed = session.exec(
        select(SampleImage.id, StorageObject.object_key)
        .join(Sample, Sample.id == SampleImage.sample_id)
        .join(StorageObject, StorageObject.id == SampleImage.storage_id)
        .where(
            Sample.order_id == order_id, Sample.tenant_id == tenant_id, Sample.removed_at.is_not(None),
            SampleImage.tenant_id == tenant_id,
        )
        .execution_options(**{INCLUDE_REMOVED: True})
    ).all()
    deletions = session.exec(
        select(OrderEvent.branch_id, OrderEvent.event_metadata).where(
            OrderEvent.order_id == order_id, OrderEvent.tenant_id == tenant_id,
            OrderEvent.event_type == EventType.IMAGE_DELETED,
        )
    ).all()
    ids = {str(image_id) for image_id, _ in removed}
    keys = {key for _, key in removed if key.startswith("samples/")}
    for event_branch_id, metadata in deletions:
        if isinstance(metadata, dict):
            if isinstance(image_id := metadata.get("image_id"), str) and image_id:
                ids.add(image_id)
            if isinstance(key := metadata.get("object_key"), str) and key.startswith("samples/"):
                keys.add(key)
            elif (
                isinstance(sample_id := metadata.get("sample_id"), str) and sample_id
                and isinstance(filename := metadata.get("filename"), str) and filename
            ):
                keys.add(f"samples/{tenant_id}/{event_branch_id}/{sample_id}/processed/{filename}")
    if not ids and not keys:
        return body

    def figure_source_removed(item):
        if not isinstance(item, dict):
            return False
        if str(item.get("id")) in ids:
            return True
        # Older figures may lack the source ID. Match the stored object key,
        # including path-style S3 URLs and URL-encoded filenames.
        url = item.get("url")
        if not keys or not isinstance(url, str):
            return False
        try:
            path = unquote(urlsplit(url).path).lstrip("/")
        except ValueError:
            return False
        return path in keys or path.partition("/")[2] in keys

    updated = {}
    for key, section in image_sections.items():
        content = [item for item in section["content"] if not figure_source_removed(item)]
        if len(content) != len(section["content"]):
            updated[key] = {**section, "content": content}
    return {**body, "sections": {**sections, **updated}} if updated else body


def declared_base_fields(template: Optional[dict]) -> dict:
    """The `base` block of an effective template, or `{}` when the template is
    absent or not shaped like one.

    "Effective template" is the frozen `rendering_snapshot.template` for a V2
    report and `Report.template` for a Legacy one — resolved by the caller,
    the same way `signature_defaults_from_template`'s call sites already
    resolve it, so there is one notion of "what this report was authored
    against" rather than two.
    """
    if not isinstance(template, dict):
        return {}
    base = template.get("base")
    return base if isinstance(base, dict) else {}


def apply_authoritative_report_metadata(
    session: Session,
    body: Optional[dict],
    order: Optional[Order],
    template: Optional[dict] = None,
) -> Optional[dict]:
    """Returns `body` with `reception_date` and `requesting_physician` set to
    server-resolved values and `delivery_date` forced back to "unavailable" —
    discarding whatever the caller submitted for all three, and creating any
    of the three the caller omitted but the effective `template` declares.

    Called on every authoring save (`create_report`, `create_report_new_version`)
    for both V2 and Legacy reports alike: these are ordinary base fields, not
    a V2-only concept. `delivery_date` is reset here because every call site
    that reaches this function runs before signing (content saves are refused
    once APPROVED — see `is_content_editable` — and reopening never un-signs a
    report), so any value already sitting there is either "" or, on a direct
    API call, a forged one; either way it is not yet a fact.

    A field is touched when the submitted body already carries it OR the
    effective template declares it. A field that is in neither is left alone:
    see the module docstring on why a pre-1.3.1 report must not acquire one.
    """
    if body is None or order is None:
        return body

    declared = declared_base_fields(template)
    submitted = body.get("base")
    base = dict(submitted) if isinstance(submitted, dict) else {}
    # A body with no `base` at all is only given one when the template
    # actually declares a field to put in it — never as a side effect.
    if not isinstance(submitted, dict) and not any(
        key in declared for key in _SYSTEM_METADATA_KEYS
    ):
        return body

    authoritative_values = {
        RECEPTION_DATE_BASE_KEY: lambda: resolve_reception_date(session, order.id),
        PHYSICIAN_NAME_BASE_KEY: lambda: resolve_requesting_physician_name(
            session, order
        ),
        EXPEDIENTE_BASE_KEY: lambda: resolve_expediente(order),
        SAMPLE_CODES_BASE_KEY: lambda: resolve_sample_codes(session, order),
        # Not a fact until the report is signed — see the module docstring.
        DELIVERY_DATE_BASE_KEY: lambda: "",
    }

    created_keys: list[str] = []
    for key in _SYSTEM_METADATA_KEYS:
        existing = base.get(key)
        if not isinstance(existing, dict):
            declaration = declared.get(key)
            if not isinstance(declaration, dict):
                # Neither submitted nor declared: not this report's field.
                continue
            # Rebuilt from the template's own declaration, so the report shows
            # the label and visibility that template configured.
            existing = dict(declaration)
            created_keys.append(key)
        base[key] = {**existing, "value": authoritative_values[key]()}

    if not base:
        return body

    result = dict(body)
    result["base"] = base

    # Keep `base_order` self-consistent for any key just created. The renderer
    # already appends base keys missing from the order (`resolveBaseOrder` in
    # report.ts), so this changes nothing visually — it just stops the stored
    # document from relying on that fallback.
    if created_keys:
        submitted_order = body.get("base_order")
        if isinstance(submitted_order, list):
            order_list = list(submitted_order)
            for key in created_keys:
                if key not in order_list:
                    order_list.append(key)
            result["base_order"] = order_list

    return result


def embed_delivery_date_at_signing(
    session: Session, report_id: str, version: ReportVersion, user: AppUser
) -> None:
    """Writes the signing instant into `base['delivery_date']` — the one
    moment that value exists. A deliberate separate pass rather than folded
    into `embed_signature_metadata_if_required` (report_publishing.py):
    that function returns early when the report does not require a digital
    signature image, but `delivery_date` must be set for EVERY signed report
    regardless of that setting.

    Uses `version.publish_started_at` (the signing claim set by
    `claim_publish`, BEFORE PDF generation), not `datetime.utcnow()` — the
    exact same instant `finalize_publish` later persists as `signed_at`
    (see its own comment on why: the official PDF is rendered between the
    claim and the finalize, so the value baked into that PDF must be the one
    that ends up stored, not a few seconds later). No-op if the version has
    no persisted JSON, the body can't be read, or the template never defined
    the field — mirrors the defensive shape of
    `embed_signature_metadata_if_required`.
    """
    if version.json_storage_id is None:
        return
    json_storage = session.get(StorageObject, version.json_storage_id)
    if json_storage is None:
        return

    s3 = S3Service()
    try:
        report_doc = json.loads(s3.download_text(json_storage.object_key))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Could not read the persisted report JSON while embedding the "
            "delivery date at signing time; leaving it unset",
            extra={
                "event": "report.delivery_date_embed_failed",
                "report_id": report_id,
                "object_key": json_storage.object_key,
                "error": str(exc),
            },
        )
        return

    if not isinstance(report_doc, dict) or not isinstance(report_doc.get("base"), dict):
        return
    if DELIVERY_DATE_BASE_KEY not in report_doc["base"]:
        return

    signing_instant = version.publish_started_at or datetime.utcnow()
    old_size_bytes = json_storage.size_bytes or 0

    base = dict(report_doc["base"])
    base[DELIVERY_DATE_BASE_KEY] = {
        **base[DELIVERY_DATE_BASE_KEY],
        "value": format_date_es_mx(signing_instant),
    }
    report_doc["base"] = base

    updated_bytes = json.dumps(report_doc, ensure_ascii=False).encode("utf-8")
    info = s3.upload_bytes(
        updated_bytes, key=json_storage.object_key, content_type="application/json"
    )
    json_storage.etag = info.etag
    json_storage.size_bytes = info.size_bytes
    json_storage.version_id = info.version_id
    session.add(json_storage)

    tenant_id = json_storage.tenant_id
    if tenant_id is not None:
        record_storage_delta_with_thresholds(
            session,
            tenant_id,
            (info.size_bytes or 0) - old_size_bytes,
            source="report_json",
            resource_type="report_json",
            actor_id=user.id,
        )

    session.commit()
