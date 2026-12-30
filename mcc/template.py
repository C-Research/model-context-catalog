import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jinja2 import (
    Environment,
    FileSystemLoader,
    StrictUndefined,
    TemplateSyntaxError,
    nodes,
)


def _quote_filter(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(shlex.quote(str(v)) for v in value)
    return shlex.quote(str(value))


jinja_env = Environment(  # nosec B701 -- output is shell commands and markdown, never
    # HTML; autoescape=True would HTML-escape shell metacharacters (e.g. `&` -> `&amp;`)
    # and corrupt both the `quote` filter's shlex output and the rendered markdown.
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    trim_blocks=True,  # removes newline after block tags
    lstrip_blocks=True,  # strips leading whitespace from block tags
    keep_trailing_newline=True,
    undefined=StrictUndefined,
)
jinja_env.filters["quote"] = _quote_filter


# Parameter types whose values are caller-controlled text and so can carry
# shell metacharacters. int/float/bool are coerced by pydantic before rendering.
_TEXT_TYPES = frozenset({"str", "list", "dict"})
# Filters that make an interpolation safe in a shell command: `quote` (shlex),
# `urlencode` (for URL parts), and `safe` -- Jinja's built-in "I vouch for this",
# a no-op here because autoescape is off, used as the explicit escape hatch for
# deliberately raw interpolation (`{{ opts | safe }}`).
_SAFE_FILTERS = frozenset({"quote", "urlencode", "safe"})
# Statements that can launder a value past the analysis below (a `{% set %}`
# alias, a loop variable, a macro argument), so a template using them is
# flagged rather than guessed at.
_UNANALYZABLE = tuple(
    getattr(nodes, name)
    for name in (
        "Assign",
        "AssignBlock",
        "For",
        "Macro",
        "CallBlock",
        "FilterBlock",
        "Include",
        "Import",
        "FromImport",
        "Extends",
        "Block",
        "With",
        "Scope",
    )
    if hasattr(nodes, name)
)


def unsafe_template_params(template: str, param_types: Mapping[str, str]) -> list[str]:
    """Finds caller-controlled values a shell-command template interpolates raw.

    `template` is the Jinja source of an `exec:`/`curl:` command, which is
    rendered and run through a shell, so any `{{ param }}` that is not quoted
    lets a caller inject commands. `param_types` maps each caller-settable
    parameter name to its declared type ("str", "int", ...); parameters not in
    it (overridden constants, context values) are ignored.

    An interpolation is safe if its expression goes through one of
    `quote`, `urlencode` or `safe` (see _SAFE_FILTERS), or if the parameter is
    numeric/boolean. Returns one human-readable message per problem: a
    parameter name for each unsafe one, or a note when the template cannot be
    parsed or uses statements the check cannot follow. An empty list means no
    findings.
    """
    try:
        tree = jinja_env.parse(template)
    except TemplateSyntaxError as exc:
        return [f"template does not parse: {exc}"]
    if next(tree.find_all(_UNANALYZABLE), None) is not None:
        return [
            (
                "template uses statements the safety check cannot follow "
                "({% set %}, {% for %}, macros, includes); simplify the template"
            )
        ]
    unsafe: list[str] = []
    for output in tree.find_all(nodes.Output):
        for expression in output.nodes:
            if isinstance(expression, nodes.TemplateData):
                continue
            # find_all skips the node itself, so include it explicitly.
            walk = [expression, *expression.find_all(nodes.Node)]
            filters = {n.name for n in walk if isinstance(n, nodes.Filter)}
            if filters & _SAFE_FILTERS:
                continue
            for name in {n.name for n in walk if isinstance(n, nodes.Name)}:
                if param_types.get(name) in _TEXT_TYPES and name not in unsafe:
                    unsafe.append(name)
    return [
        f"parameter `{name}` is interpolated into a shell command without "
        "`quote` or `urlencode` (use `| safe` only if raw is intended)"
        for name in unsafe
    ]
