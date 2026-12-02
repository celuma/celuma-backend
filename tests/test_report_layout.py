"""Céluma 1.5 (#97): validation of report-level structure/formatting overrides.

Pure unit tests of `app/services/report_layout.py` (no database). The HTTP
behaviour (where validation runs, what is stored, what stays frozen) is covered
by `tests/http/test_report_layout_97.py`.
"""
import pytest

from app.services.report_layout import (
    MAX_ADDED_BASE_FIELDS,
    MAX_ADDED_SECTIONS,
    ReportLayoutError,
    report_declares_base_field,
    validate_report_layout,
    validate_template_band_styles,
)

FROZEN = {
    "base": {
        "patient": {"is_visible": True, "label": "Paciente", "value": ""},
        "order_code": {"is_visible": True, "label": "Código de orden", "value": "", "repeat_on_every_page": True},
        "expediente": {"is_visible": False, "label": "Expediente", "value": ""},
        "diagnostico_corto": {"is_visible": True, "label": "Dx", "value": "", "type": "text", "is_custom": True},
    },
    "sections": {"section_microscopic": {"is_visible": True, "label": "Micro", "type": "richtext", "content": ""}},
    "base_order": ["patient", "order_code", "expediente", "diagnostico_corto"],
    "section_order": ["section_microscopic"],
}

CUSTOM_BASE = "rpt_base_0a1b2c3d4e5f"
CUSTOM_SECTION = "rpt_section_0a1b2c3d4e5f"


def _body(layout, base=None, sections=None):
    return {
        "base": base if base is not None else {},
        "sections": sections if sections is not None else {},
        "report_layout": layout,
    }


def _valid_body():
    return _body(
        {
            "version": 1,
            "added_base": ["expediente", "sample_codes", CUSTOM_BASE],
            "added_sections": [CUSTOM_SECTION],
            "repeat": {"patient": True, "order_code": False, "expediente": True},
            "band_style": {"patient": {"size_pt": 10, "bold": True}, "expediente": {"italic": False}},
        },
        base={CUSTOM_BASE: {"is_visible": True, "label": "Lote", "value": "", "type": "text", "is_custom": True}},
        sections={CUSTOM_SECTION: {"is_visible": True, "label": "Nota", "type": "table", "content": "", "is_custom": True}},
    )


class TestValidLayouts:
    def test_absent_or_null_block_is_always_valid(self):
        validate_report_layout({"base": {}}, FROZEN)
        validate_report_layout({"base": {}, "report_layout": None}, FROZEN)
        validate_report_layout(None, None)

    def test_full_valid_layout(self):
        validate_report_layout(_valid_body(), FROZEN)

    def test_empty_members_are_valid(self):
        validate_report_layout(_body({"version": 1}), FROZEN)

    def test_declares_added_field(self):
        assert report_declares_base_field(_valid_body(), "sample_codes")
        assert not report_declares_base_field(_valid_body(), "reception_date")
        assert not report_declares_base_field({"report_layout": "x"}, "sample_codes")


class TestRefusals:
    @pytest.mark.parametrize("layout", ["x", [], {"version": 2}, {"version": 1, "extra": True}])
    def test_shape_and_version(self, layout):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body(layout), FROZEN)

    def test_a_visible_template_field_cannot_be_added_again(self):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_base": ["patient"]}), FROZEN)

    def test_custom_key_pattern_and_collision(self):
        base = {"lote": {"is_visible": True, "label": "Lote", "type": "text", "is_custom": True}}
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_base": ["lote"]}, base=base), FROZEN)
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_sections": ["section_microscopic"]}), FROZEN)

    @pytest.mark.parametrize(
        "definition",
        [
            None,
            {"label": "Lote", "type": "richtext", "is_custom": True},
            {"label": "Lote", "type": "text"},
            {"label": "  ", "type": "text", "is_custom": True},
            {"label": "x" * 81, "type": "text", "is_custom": True},
        ],
    )
    def test_added_base_definition(self, definition):
        base = {} if definition is None else {CUSTOM_BASE: definition}
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_base": [CUSTOM_BASE]}, base=base), FROZEN)

    def test_added_section_types(self):
        sections = {CUSTOM_SECTION: {"label": "Galería", "type": "images", "is_custom": True, "content": []}}
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_sections": [CUSTOM_SECTION]}, sections=sections), FROZEN)

    def test_limits_and_duplicates(self):
        keys = [f"rpt_base_{i:08d}" for i in range(MAX_ADDED_BASE_FIELDS + 1)]
        base = {k: {"label": "L", "type": "text", "is_custom": True} for k in keys}
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_base": keys}, base=base), FROZEN)
        sections_keys = [f"rpt_section_{i:08d}" for i in range(MAX_ADDED_SECTIONS + 1)]
        sections = {k: {"label": "L", "type": "text", "is_custom": True} for k in sections_keys}
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_sections": sections_keys}, sections=sections), FROZEN)
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "added_base": ["expediente", "expediente"]}), FROZEN)

    @pytest.mark.parametrize("key", ["expediente", "diagnostico_corto", "rpt_base_0a1b2c3d4e5f", "nope"])
    def test_repeat_and_style_only_for_effective_visible_predefined_fields(self, key):
        # `expediente` is hidden in the frozen template and not added here; a custom field never repeats.
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "repeat": {key: True}}), FROZEN)
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "band_style": {key: {"bold": True}}}), FROZEN)

    @pytest.mark.parametrize(
        "style",
        ["big", {"size_pt": 13}, {"size_pt": True}, {"size_pt": 10.0}, {"bold": "yes"}, {"color": "red"}],
    )
    def test_band_style_values(self, style):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "band_style": {"patient": style}}), FROZEN)

    def test_repeat_value_must_be_boolean(self):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "repeat": {"patient": 1}}), FROZEN)


class TestTemplateBandStyles:
    def test_valid_and_absent(self):
        validate_template_band_styles(None)
        validate_template_band_styles({"base": {"patient": {"band_style": {"size_pt": 12, "underline": True}}}})
        validate_template_band_styles({"base": {"patient": {"is_visible": True}}})

    def test_only_predefined_fields(self):
        with pytest.raises(ReportLayoutError):
            validate_template_band_styles(
                {"base": {"lote": {"is_custom": True, "type": "text", "band_style": {"bold": True}}}}
            )

    def test_invalid_values(self):
        with pytest.raises(ReportLayoutError):
            validate_template_band_styles({"base": {"patient": {"band_style": {"size_pt": 7}}}})


class TestFirstPageStyleAndMatch:
    """#97 refinement: page-1 font size of any visible base field, and the opt-in
    `match_first_page` of a repeated field's band style."""

    def test_report_first_page_style_on_visible_and_added_fields(self):
        validate_report_layout(
            _body(
                {
                    "version": 1,
                    "added_base": [CUSTOM_BASE, "expediente"],
                    "first_page_style": {
                        "patient": {"size_pt": 12},
                        "diagnostico_corto": {"size_pt": 9},
                        CUSTOM_BASE: {"size_pt": 14},
                        "expediente": {},
                    },
                },
                base={CUSTOM_BASE: {"is_visible": True, "label": "Lote", "value": "", "type": "text", "is_custom": True}},
            ),
            FROZEN,
        )

    @pytest.mark.parametrize("key", ["expediente", "nope", CUSTOM_BASE])
    def test_report_first_page_style_only_for_rendered_fields(self, key):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "first_page_style": {key: {"size_pt": 10}}}), FROZEN)

    @pytest.mark.parametrize(
        "style",
        ["big", {"size_pt": 13}, {"size_pt": True}, {"size_pt": 10.0}, {"bold": True}, {"match_first_page": True}],
    )
    def test_report_first_page_style_values(self, style):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "first_page_style": {"patient": style}}), FROZEN)

    def test_first_page_style_map_shape(self):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "first_page_style": ["patient"]}), FROZEN)

    def test_match_first_page_is_a_boolean_band_property(self):
        validate_report_layout(_body({"version": 1, "band_style": {"patient": {"match_first_page": True}}}), FROZEN)
        validate_report_layout(
            _body({"version": 1, "band_style": {"patient": {"match_first_page": False, "size_pt": 9}}}), FROZEN
        )
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "band_style": {"patient": {"match_first_page": "yes"}}}), FROZEN)

    def test_template_first_page_style_on_any_base_field(self):
        validate_template_band_styles(
            {
                "base": {
                    "patient": {"first_page_style": {"size_pt": 12}, "band_style": {"match_first_page": True}},
                    "lote": {"is_custom": True, "type": "text", "first_page_style": {"size_pt": 9}},
                }
            }
        )

    @pytest.mark.parametrize("style", [{"size_pt": 7}, {"italic": True}, "12"])
    def test_template_first_page_style_values(self, style):
        with pytest.raises(ReportLayoutError):
            validate_template_band_styles({"base": {"patient": {"first_page_style": style}}})

    def test_template_match_first_page_stays_predefined_only(self):
        with pytest.raises(ReportLayoutError):
            validate_template_band_styles(
                {"base": {"lote": {"is_custom": True, "type": "text", "band_style": {"match_first_page": True}}}}
            )


class TestBandLayout:
    """#97: one layout choice for the continuation band (`continuous` default / `lines`)."""

    @pytest.mark.parametrize("value", ["continuous", "lines"])
    def test_report_and_template_accept_both_layouts(self, value):
        validate_report_layout(_body({"version": 1, "band_layout": value}), FROZEN)
        validate_template_band_styles({"base": {}, "band_layout": value})

    @pytest.mark.parametrize("value", ["Por líneas", "grid", None, 1, True, ["lines"]])
    def test_other_values_are_refused(self, value):
        with pytest.raises(ReportLayoutError):
            validate_report_layout(_body({"version": 1, "band_layout": value}), FROZEN)
        with pytest.raises(ReportLayoutError):
            validate_template_band_styles({"base": {}, "band_layout": value})

    def test_absent_is_valid(self):
        validate_template_band_styles({"base": {}})
        validate_report_layout(_body({"version": 1}), FROZEN)
