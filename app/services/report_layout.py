"""Céluma 1.5 (#97): report-level structure and continuation-band formatting.

A V2 report renders from the clinical template frozen into its own
``rendering_snapshot.template``; that snapshot is never rewritten. What an author
may change for ONE report travels in the report's own JSON body, next to the
content it describes:

* the display order of base fields and sections — the body's existing
  ``base_order`` / ``section_order`` arrays (already honoured by the renderer);
* ``report_layout`` — an optional, versioned block::

      {
        "version": 1,
        "added_base": ["expediente", "rpt_base_3f9a0c1b2d4e"],
        "added_sections": ["rpt_section_a1b2c3d4e5f6"],
        "repeat": {"patient": true, "order_code": false},
        "band_style": {"patient": {"size_pt": 10, "bold": true},
                       "order_code": {"match_first_page": true}},
        "first_page_style": {"patient": {"size_pt": 12}},
        "band_layout": "lines"
      }

  ``added_*`` name the items this report adds; their definitions (label, type,
  value/content) are the body's own ``base[key]`` / ``sections[key]`` entries.
  ``repeat`` is an explicit per-report choice for an eligible field (absent =
  the frozen template's ``repeat_on_every_page``). ``band_style`` holds explicit
  per-property overrides of the field's formatting in the band printed on pages
  2+ (absent property = inherit the captured template default, then the
  renderer default, 8 pt). ``match_first_page: true`` makes the band follow
  the field's effective page-1 typography instead (size and page-1 emphasis);
  the other properties are then not used. ``first_page_style`` holds the
  explicit page-1 font size of any visible base field (absent = the captured
  template default, then the renderer's page-1 default, 10 pt).

``band_layout`` is one choice for the whole continuation band: ``"continuous"``
(pairs flowing and wrapping, the default) or ``"lines"`` (one field per line,
like page 1); absent = the frozen template's ``template_json.band_layout``,
then ``"continuous"``.

Template defaults live in ``template_json.base[key].band_style``,
``template_json.base[key].first_page_style`` and ``template_json.band_layout``
and are frozen with the rest of the clinical structure.

This module only VALIDATES (no rewriting): the body is opaque JSON everywhere
else, and the frontend renderer reads the same shape tolerantly. Validation runs
on every authoring save (``create_report``, ``create_report_new_version``)
before any durable write, against the report's frozen template — never the live
one. Authorization, lifecycle, tenant isolation, server-owned values and the
snapshot itself are unchanged: a structural change is authored content, saved
with ``reports:edit`` where content is editable. Signed or published versions
are never re-saved, so issued emissions and stored PDFs keep whatever their
body held.

Shared with the frontend (``src/components/report/report_layout.ts``): the key
patterns, limits, eligible types and size list below.
"""
from __future__ import annotations

import re
from typing import Any, Optional

REPORT_LAYOUT_KEY = "report_layout"
REPORT_LAYOUT_VERSION = 1

MAX_ADDED_BASE_FIELDS = 10
MAX_ADDED_SECTIONS = 10
MAX_ADDED_LABEL_LENGTH = 80
#: Upper bound for the repeat/band_style maps (there are 9 predefined base fields).
_MAX_FIELD_ENTRIES = 32

ADDED_BASE_KEY_PATTERN = re.compile(r"^rpt_base_[a-z0-9]{8,32}$")
ADDED_SECTION_KEY_PATTERN = re.compile(r"^rpt_section_[a-z0-9]{8,32}$")

#: The predefined base fields (``DEFAULT_BASE_FIELDS`` in the frontend's
#: ``models/report.ts``). Their values come from the order or the server, never
#: from the author.
PREDEFINED_BASE_KEYS = frozenset(
    {
        "order_code",
        "patient",
        "study_type",
        "patient_age",
        "requesting_physician",
        "expediente",
        "sample_codes",
        "reception_date",
        "delivery_date",
    }
)

ADDED_BASE_FIELD_TYPES = frozenset({"text", "numeric"})
ADDED_SECTION_TYPES = frozenset({"text", "richtext", "table", "numeric"})

#: Continuation-band sizes: the report's rich-text size list (#60).
BAND_STYLE_SIZES_PT = frozenset({8, 9, 10, 11, 12, 14, 16})
_BAND_STYLE_BOOLEAN_PROPERTIES = ("bold", "italic", "underline", "match_first_page")
_BAND_STYLE_PROPERTIES = frozenset({"size_pt", *_BAND_STYLE_BOOLEAN_PROPERTIES})
#: Page 1 only exposes the font size (its emphasis — bold label, regular value — is fixed).
_FIRST_PAGE_STYLE_PROPERTIES = frozenset({"size_pt"})
BAND_LAYOUTS = frozenset({"continuous", "lines"})
_LAYOUT_PROPERTIES = frozenset(
    {"version", "added_base", "added_sections", "repeat", "band_style", "first_page_style", "band_layout"}
)


class ReportLayoutError(ValueError):
    """A ``report_layout`` block or template band style that must be refused (422)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _is_custom(field: Any) -> bool:
    return isinstance(field, dict) and field.get("is_custom") is True


def _label_ok(field: Any) -> bool:
    label = field.get("label") if isinstance(field, dict) else None
    return isinstance(label, str) and 0 < len(label.strip()) <= MAX_ADDED_LABEL_LENGTH


def validate_band_style(style: Any, *, where: str) -> None:
    """One field's band style: a dict of known properties with valid values."""
    if not isinstance(style, dict):
        raise ReportLayoutError(f"El formato de {where} no es válido.")
    unknown = set(style) - _BAND_STYLE_PROPERTIES
    if unknown:
        raise ReportLayoutError(f"El formato de {where} tiene propiedades no admitidas.")
    if "size_pt" in style:
        size = style["size_pt"]
        if isinstance(size, bool) or not isinstance(size, int) or size not in BAND_STYLE_SIZES_PT:
            raise ReportLayoutError(f"El tamaño de {where} no es uno de los tamaños disponibles.")
    for prop in _BAND_STYLE_BOOLEAN_PROPERTIES:
        if prop in style and not isinstance(style[prop], bool):
            raise ReportLayoutError(f"El estilo de {where} no es válido.")


def _is_band_layout(value: Any) -> bool:
    return isinstance(value, str) and value in BAND_LAYOUTS


def validate_first_page_style(style: Any, *, where: str) -> None:
    """One field's page-1 style: only ``size_pt``, from the same size list."""
    if not isinstance(style, dict):
        raise ReportLayoutError(f"El formato en la primera página de {where} no es válido.")
    if set(style) - _FIRST_PAGE_STYLE_PROPERTIES:
        raise ReportLayoutError(f"El formato en la primera página de {where} tiene propiedades no admitidas.")
    if "size_pt" in style:
        size = style["size_pt"]
        if isinstance(size, bool) or not isinstance(size, int) or size not in BAND_STYLE_SIZES_PT:
            raise ReportLayoutError(f"El tamaño en la primera página de {where} no es uno de los tamaños disponibles.")


def validate_template_band_styles(template_json: Optional[dict]) -> None:
    """Template defaults: ``band_style`` only on predefined, non-custom base
    fields; ``first_page_style`` on any base field (custom included)."""
    if not isinstance(template_json, dict):
        return
    if "band_layout" in template_json and not _is_band_layout(template_json["band_layout"]):
        raise ReportLayoutError("La disposición de la banda de páginas siguientes no es válida.")
    base = template_json.get("base")
    if not isinstance(base, dict):
        return
    for key, field in base.items():
        if not isinstance(field, dict):
            continue
        if "first_page_style" in field:
            validate_first_page_style(field["first_page_style"], where=f"el campo «{key}»")
        if "band_style" not in field:
            continue
        if key not in PREDEFINED_BASE_KEYS or _is_custom(field):
            raise ReportLayoutError(
                "Solo los campos predefinidos que pueden repetirse admiten formato en las páginas siguientes."
            )
        validate_band_style(field["band_style"], where=f"el campo «{key}»")


def _effective_visible_predefined(frozen_base: dict, added_base: list[str]) -> set[str]:
    """Predefined fields that render in this report: visible in the frozen
    template or added by the report."""
    visible = {
        key
        for key, field in frozen_base.items()
        if key in PREDEFINED_BASE_KEYS
        and isinstance(field, dict)
        and field.get("is_visible") is True
        and not _is_custom(field)
    }
    return visible | {key for key in added_base if key in PREDEFINED_BASE_KEYS}


def _effective_visible_base(frozen_base: dict, added_base: list[str]) -> set[str]:
    """Every base field that renders on page 1 of this report: visible in the
    frozen template (predefined or custom) or added by the report."""
    visible = {key for key, field in frozen_base.items() if isinstance(field, dict) and field.get("is_visible") is True}
    return visible | set(added_base)


def _key_list(raw: Any, *, name: str, limit: int) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(k, str) for k in raw):
        raise ReportLayoutError(f"La lista {name} del reporte no es válida.")
    if len(set(raw)) != len(raw):
        raise ReportLayoutError(f"La lista {name} del reporte repite elementos.")
    if len(raw) > limit:
        raise ReportLayoutError(f"Un reporte puede agregar como máximo {limit} elementos a {name}.")
    return list(raw)


def validate_report_layout(body: Optional[dict], frozen_template: Optional[dict]) -> None:
    """Refuses (``ReportLayoutError``) a body whose ``report_layout`` is not a
    valid set of report-level overrides of ``frozen_template``.

    A body without the block is always valid: every report saved before #97
    and every report without overrides keeps saving exactly as before.
    """
    if not isinstance(body, dict) or REPORT_LAYOUT_KEY not in body:
        return
    layout = body[REPORT_LAYOUT_KEY]
    if layout is None:
        return
    if not isinstance(layout, dict) or layout.get("version") != REPORT_LAYOUT_VERSION:
        raise ReportLayoutError("La configuración de estructura del reporte no es válida o no es compatible.")
    if set(layout) - _LAYOUT_PROPERTIES:
        raise ReportLayoutError("La configuración de estructura del reporte tiene propiedades no admitidas.")

    template = frozen_template if isinstance(frozen_template, dict) else {}
    frozen_base = template.get("base") if isinstance(template.get("base"), dict) else {}
    frozen_sections = template.get("sections") if isinstance(template.get("sections"), dict) else {}
    body_base = body.get("base") if isinstance(body.get("base"), dict) else {}
    body_sections = body.get("sections") if isinstance(body.get("sections"), dict) else {}

    added_base = _key_list(layout.get("added_base", []), name="de campos", limit=MAX_ADDED_BASE_FIELDS)
    for key in added_base:
        frozen = frozen_base.get(key)
        if key in PREDEFINED_BASE_KEYS:
            # A predefined field can be added when the frozen template hides it
            # or does not declare it at all. Its value stays server/order-owned.
            if isinstance(frozen, dict) and (frozen.get("is_visible") is True or _is_custom(frozen)):
                raise ReportLayoutError("Ese campo ya forma parte de la plantilla del reporte.")
            continue
        if not ADDED_BASE_KEY_PATTERN.match(key) or frozen is not None:
            raise ReportLayoutError("El identificador de un campo agregado no es válido.")
        definition = body_base.get(key)
        if (
            not isinstance(definition, dict)
            or definition.get("type") not in ADDED_BASE_FIELD_TYPES
            or not _is_custom(definition)
            or not _label_ok(definition)
        ):
            raise ReportLayoutError(
                f"Cada campo agregado necesita un nombre de 1 a {MAX_ADDED_LABEL_LENGTH} caracteres "
                "y un tipo texto o numérico."
            )

    added_sections = _key_list(layout.get("added_sections", []), name="de secciones", limit=MAX_ADDED_SECTIONS)
    for key in added_sections:
        if not ADDED_SECTION_KEY_PATTERN.match(key) or key in frozen_sections:
            raise ReportLayoutError("El identificador de una sección agregada no es válido.")
        definition = body_sections.get(key)
        if (
            not isinstance(definition, dict)
            or definition.get("type") not in ADDED_SECTION_TYPES
            or not _is_custom(definition)
            or not _label_ok(definition)
        ):
            raise ReportLayoutError(
                f"Cada sección agregada necesita un nombre de 1 a {MAX_ADDED_LABEL_LENGTH} caracteres "
                "y un tipo texto, texto enriquecido, tabla o numérico."
            )

    eligible = _effective_visible_predefined(frozen_base, added_base)

    repeat = layout.get("repeat", {})
    if not isinstance(repeat, dict) or len(repeat) > _MAX_FIELD_ENTRIES:
        raise ReportLayoutError("La configuración de campos repetidos del reporte no es válida.")
    for key, choice in repeat.items():
        if not isinstance(choice, bool):
            raise ReportLayoutError("La configuración de campos repetidos del reporte no es válida.")
        if key not in eligible:
            raise ReportLayoutError(
                "Solo los campos predefinidos visibles pueden repetirse en las páginas siguientes."
            )

    band_style = layout.get("band_style", {})
    if not isinstance(band_style, dict) or len(band_style) > _MAX_FIELD_ENTRIES:
        raise ReportLayoutError("El formato de los campos repetidos del reporte no es válido.")
    for key, style in band_style.items():
        if key not in eligible:
            raise ReportLayoutError(
                "Solo los campos predefinidos visibles admiten formato en las páginas siguientes."
            )
        validate_band_style(style, where=f"el campo «{key}»")

    first_page_style = layout.get("first_page_style", {})
    if not isinstance(first_page_style, dict) or len(first_page_style) > _MAX_FIELD_ENTRIES:
        raise ReportLayoutError("El formato de la primera página del reporte no es válido.")
    if "band_layout" in layout and not _is_band_layout(layout["band_layout"]):
        raise ReportLayoutError("La disposición de la banda de páginas siguientes no es válida.")

    rendered = _effective_visible_base(frozen_base, added_base)
    for key, style in first_page_style.items():
        if key not in rendered:
            raise ReportLayoutError("Solo los campos visibles del reporte admiten formato en la primera página.")
        validate_first_page_style(style, where=f"el campo «{key}»")


def report_declares_base_field(body: Optional[dict], key: str) -> bool:
    """Whether the report body adds ``key`` through ``report_layout`` (used by
    server-owned fields whose checks depend on the declared structure)."""
    layout = body.get(REPORT_LAYOUT_KEY) if isinstance(body, dict) else None
    added = layout.get("added_base") if isinstance(layout, dict) else None
    return isinstance(added, list) and key in added
