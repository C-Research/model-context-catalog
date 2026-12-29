import logging
from pathlib import Path

import pytest
from click.testing import CliRunner

from mcc.cli.tools import tool
from mcc.loader import load_file, loader
from mcc.models import ToolModel
from mcc.settings import settings
from mcc.template import unsafe_template_params

_TYPES = {
    "q": "str",
    "n": "int",
    "flag": "bool",
    "items": "list",
    "body": "dict",
    "f": "float",
}


@pytest.mark.smoke
class TestUnsafeTemplateParams:
    def test_raw_string_param_flagged(self):
        [msg] = unsafe_template_params("curl {{ q }}", _TYPES)
        assert "`q`" in msg

    def test_list_and_dict_params_flagged(self):
        msgs = unsafe_template_params("run {{ items }} {{ body }}", _TYPES)
        assert len(msgs) == 2

    @pytest.mark.parametrize(
        "template",
        [
            "curl {{ q | quote }}",
            "curl {{ q | urlencode }}",
            "curl {{ body | tojson | quote }}",
            "curl {{ q | safe }}",
            "curl 'https://x/?q={{ q | urlencode }}&n={{ n }}'",
        ],
    )
    def test_filtered_interpolation_passes(self, template):
        assert unsafe_template_params(template, _TYPES) == []

    def test_tojson_without_quote_is_flagged(self):
        assert unsafe_template_params("curl {{ body | tojson }}", _TYPES)

    @pytest.mark.parametrize("template", ["x {{ n }}", "x {{ flag }}", "x {{ f }}"])
    def test_numeric_and_bool_params_pass(self, template):
        assert unsafe_template_params(template, _TYPES) == []

    def test_unknown_names_ignored(self):
        assert unsafe_template_params("x {{ not_a_param }}", _TYPES) == []

    def test_conditions_do_not_count_as_interpolation(self):
        assert unsafe_template_params("x {% if q %}-v{% endif %}", _TYPES) == []

    def test_interpolation_inside_a_condition_body_is_checked(self):
        assert unsafe_template_params("x {% if q %}{{ q }}{% endif %}", _TYPES)

    def test_one_safe_use_does_not_cover_another(self):
        [msg] = unsafe_template_params("x {{ q | quote }} {{ q }}", _TYPES)
        assert "`q`" in msg

    @pytest.mark.parametrize(
        "template",
        ["x {% set y = q %}{{ y }}", "x {% for i in items %}{{ i }}{% endfor %}"],
    )
    def test_unanalyzable_statements_flagged(self, template):
        [msg] = unsafe_template_params(template, _TYPES)
        assert "cannot follow" in msg

    def test_unparseable_template_flagged(self):
        [msg] = unsafe_template_params("x {{ q ", _TYPES)
        assert "does not parse" in msg


def _tool(**overrides) -> ToolModel:
    spec = {
        "name": "t",
        "exec": "echo {{ q }}",
        "params": [{"name": "q", "type": "str"}],
    }
    return ToolModel(**{**spec, **overrides})


class TestToolLoading:
    def test_warns_by_default_and_still_loads(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcc"):
            loaded = _tool()
        assert loaded.exec == "echo {{ q }}"
        assert any("`q`" in r.message and "'t'" in r.message for r in caplog.records)

    def test_clean_template_does_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcc"):
            _tool(exec="echo {{ q | quote }}")
        assert not caplog.records

    def test_curl_tool_is_checked(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcc"):
            _tool(exec=None, curl="https://x/{{ q }}")
        assert any("`q`" in r.message for r in caplog.records)

    def test_overridden_param_is_not_flagged(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcc"):
            _tool(params=[{"name": "q", "type": "str", "override": "const"}])
        assert not caplog.records

    @staticmethod
    def _fn_tool(**overrides) -> ToolModel:
        spec = {
            "name": "f",
            "fn": "os.path:join",
            "params": [{"name": "a", "type": "str"}],
            "return_type": "str",
        }
        return ToolModel(**{**spec, **overrides})

    def test_fn_tool_without_transform_has_nothing_to_check(self):
        assert self._fn_tool().unsafe_template_messages == []

    def test_raw_param_in_transform_is_flagged(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcc"):
            loaded = _tool(exec="echo {{ q | quote }}", transform="jq -r '.{{ q }}'")
        [message] = loaded.unsafe_template_messages
        assert message.startswith("in `transform`:") and "`q`" in message
        assert any("transform" in r.message for r in caplog.records)

    def test_quoted_transform_passes(self):
        loaded = _tool(
            exec="echo {{ q | quote }}", transform="jq -r {{ ('.' ~ q) | quote }}"
        )
        assert loaded.unsafe_template_messages == []

    def test_transform_list_is_checked_as_a_pipeline(self):
        loaded = _tool(
            exec="echo {{ q | quote }}",
            transform=["jq -r {{ ('.' ~ q) | quote }}", "grep {{ q }}"],
        )
        [message] = loaded.unsafe_template_messages
        assert "`q`" in message

    def test_fn_tool_transform_is_checked(self):
        loaded = self._fn_tool(transform="grep {{ a }}")
        [message] = loaded.unsafe_template_messages
        assert message.startswith("in `transform`:") and "`a`" in message

    def test_overridden_param_in_transform_is_not_flagged(self):
        loaded = self._fn_tool(
            params=[{"name": "a", "type": "str", "override": "const"}],
            transform="grep {{ a }}",
        )
        assert loaded.unsafe_template_messages == []

    def test_strict_mode_refuses_unsafe_transform(self, monkeypatch):
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        with pytest.raises(ValueError, match="transform"):
            self._fn_tool(transform="grep {{ a }}")

    def test_strict_mode_refuses_to_load(self, monkeypatch):
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        with pytest.raises(ValueError, match="`q`"):
            _tool()

    def test_strict_mode_allows_marked_and_quoted_templates(self, monkeypatch):
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        _tool(exec="echo {{ q | quote }}")
        _tool(exec="echo {{ q | safe }}")


class TestReindexOutput:
    @pytest.fixture
    def unsafe_tool_file(self, tmp_path, monkeypatch):
        path = tmp_path / "unsafe.yaml"
        path.write_text(
            "tools:\n"
            "  - name: risky\n"
            "    exec: echo {{ q }}\n"
            "    params:\n"
            "      - name: q\n"
            "        type: str\n"
        )
        monkeypatch.setattr(loader, "paths", {str(path)})
        return path

    def test_reindex_lists_the_offender(self, unsafe_tool_file, tool_idx):
        result = CliRunner().invoke(tool, ["reindex"])
        assert result.exit_code == 0
        assert "risky" in result.output and "`q`" in result.output
        assert "1 template safety warning" in result.output

    def test_reindex_skips_only_the_offender_in_strict_mode(
        self, unsafe_tool_file, tool_idx, monkeypatch, caplog
    ):
        unsafe_tool_file.write_text(
            unsafe_tool_file.read_text()
            + "  - name: fine\n"
            + "    exec: echo {{ q | quote }}\n"
            + "    params:\n"
            + "      - name: q\n"
            + "        type: str\n"
        )
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        with caplog.at_level(logging.ERROR, logger="mcc"):
            result = CliRunner().invoke(tool, ["reindex"])
        assert result.exit_code == 0
        assert [t.name for t in loader.values()] == ["fine"]
        assert "risky" in caplog.text and "`q`" in caplog.text


class TestStrictModeLoadsOtherTools:
    """One flagged tool is refused on its own; it must not drop the tools
    around it or abort the load."""

    _YAML = (
        "tools:\n"
        "  - name: first\n"
        "    exec: echo {{ q | quote }}\n"
        "    params: [{name: q, type: str}]\n"
        "  - name: risky\n"
        "    exec: echo {{ q }}\n"
        "    params: [{name: q, type: str}]\n"
        "  - name: last\n"
        "    exec: echo {{ q | quote }}\n"
        "    params: [{name: q, type: str}]\n"
    )

    def test_flagged_tool_is_skipped_rest_load(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / "mixed.yaml"
        path.write_text(self._YAML)
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        with caplog.at_level(logging.ERROR, logger="mcc"):
            tools = load_file(path)
        assert [t.name for t in tools] == ["first", "last"]
        assert "risky" in caplog.text

    def test_later_files_still_load(self, tmp_path, monkeypatch):
        (tmp_path / "a.yaml").write_text(self._YAML)
        (tmp_path / "b.yaml").write_text(
            self._YAML.replace("first", "b-first").replace("risky", "b-risky").replace("last", "b-last")
        )
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        reg = type(loader)()
        reg.load(tmp_path)
        assert sorted(t.name for t in reg.values()) == ["b-first", "b-last", "first", "last"]

    def test_other_validation_errors_still_fail_the_load(self, tmp_path, monkeypatch):
        path = tmp_path / "bad.yaml"
        path.write_text("tools:\n  - name: broken\n    params: not-a-list\n")
        monkeypatch.setattr(settings, "STRICT_TEMPLATE_SAFETY", True)
        with pytest.raises(ValueError):
            load_file(path)


_TOOLSETS = Path(__file__).parent.parent / "toolsets"


class TestShippedToolsetsAreSafe:
    """Regression guard: every toolset MCC ships passes the template safety check."""

    @pytest.mark.parametrize(
        "path",
        sorted((_TOOLSETS / "osint").glob("*.yaml"))
        + sorted((_TOOLSETS / "contrib").glob("*.yaml")),
        ids=lambda p: f"{p.parent.name}/{p.name}",
    )
    def test_no_unsafe_templates(self, path):
        flagged = {t.name: t.unsafe_template_messages for t in load_file(path)}
        assert {name: msgs for name, msgs in flagged.items() if msgs} == {}
