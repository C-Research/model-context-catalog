import difflib
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic_core import ErrorDetails

from mcc.context import CONTEXT_PARAM, UserModel, current_user_var
from mcc.exec import _build_pyrunner_env, make_exec_callable, make_py_callable
from mcc.settings import logger, settings
from mcc.template import jinja_env, unsafe_template_params


class UnsafeTemplateError(ValueError):
    """A tool's shell template interpolates caller input unquoted while
    `strict_template_safety` is on. The loader skips just that tool (pydantic
    wraps this in a ValidationError, with it as the error's `ctx["error"]`)."""


@dataclass
class ToolCallEvent:
    """One completed ToolModel.call() invocation — fired to every on_tool_call hook.

    Only ever produced when the underlying callable actually ran (success or
    error) — a call vetoed by rate limiting, denied by authorization, cancelled
    during elicitation, or served from execute()'s result cache never reaches
    ToolModel.call() and therefore never produces one of these.
    """

    tool_key: str
    user: "UserModel"
    key_prefix: str | None
    params: dict[str, Any]
    started_at: float
    duration: float
    status: str  # "success" | "error"
    error: str | None = None


_call_hooks: list[Callable[[ToolCallEvent], Awaitable[None]]] = []


def on_tool_call(fn: Callable[[ToolCallEvent], Awaitable[None]]):
    """Registers a hook fired once per ToolModel.call() invocation, on both success and failure."""
    _call_hooks.append(fn)
    return fn


async def _fire_call_hooks(event: ToolCallEvent) -> None:
    """Best-effort: a failing hook is logged and never propagates to the caller."""
    for hook in _call_hooks:
        try:
            await hook(event)
        except Exception:  # noqa: BLE001
            logger.exception("tool-call hook %r failed for %s", hook, event.tool_key)

TYPE_MAP: dict[str, type] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "list": list,
    "dict": dict,
}


def _curl_to_exec(curl: str, stdin: bool) -> str:
    """Build an equivalent `exec` shell command from a `curl` shorthand tool."""
    flags = "curl -sL -o -"
    if stdin:
        flags += " --json @-"
    # Bare URLs need quoting so shell doesn't interpret & as a background op.
    # Flag-prefixed values (e.g. "-H 'Key: x' 'https://...'") are already quoted.
    curl_arg = f"'{curl}'" if curl.lstrip().startswith(("http://", "https://")) else curl
    return f"{flags} {curl_arg}"


def _resolve_python_path(python: str) -> str:
    resolved = shutil.which(python)
    if resolved is None:
        raise ValueError(f"Python interpreter not found: {python!r}")
    return resolved


def _run_fn_introspection(
    python: str,
    fn: str,
    cwd: str | None,
    env: dict[str, str] | None,
    env_file: str | None,
    env_passthrough: bool | list[str],
) -> dict:
    """Run pyrunner introspect for a single fn in a subprocess and return its
    result dict. Raises ValueError on subprocess failure, unparseable output,
    or a per-item introspection error."""
    pyrunner_path = str(Path(__file__).with_name("pyrunner.py"))
    effective_cwd = cwd if cwd is not None else os.getcwd()
    run_kwargs: dict = {
        "capture_output": True,
        "text": True,
        "timeout": 30,
        "cwd": effective_cwd,
        "env": _build_pyrunner_env(env, env_file, env_passthrough, effective_cwd),
    }
    result = subprocess.run(  # nosec B603 -- argv list, no shell; python/pyrunner_path
        # are resolved internally and fn comes from admin-authored tool YAML, not
        # runtime/caller input
        [python, pyrunner_path, "introspect", fn],
        check=False,
        **run_kwargs,
    )
    if result.returncode != 0:
        raise ValueError(f"Failed to introspect '{fn}' with {python!r}: {result.stderr}")
    try:
        items = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        raise ValueError(
            "Unable to parse JSON output. This is probably because of something in the tool writing to stdout"
        )
    info = items[0]
    if "error" in info:
        raise ValueError(f"Failed to introspect '{fn}':\n{info['error']}")
    return info


def _name_from_fn_path(fn: str) -> str:
    """Derive a tool name from its fn dotpath when none was declared explicitly."""
    attrs = fn.split(":", 1)[-1] if ":" in fn else fn
    return attrs.rsplit(".", 1)[-1]


def _format_param_error(
    error: ErrorDetails, param_by_name: dict[str, "ParamModel"], valid_params: list[str]
) -> list[str]:
    """Render one pydantic error's location, message, and — when available —
    the offending param's declared type/description/example, or a
    fuzzy-matched suggestion for an unrecognized param name."""
    loc = ".".join(str(part) for part in error["loc"])
    lines = [loc]
    field_name = str(error["loc"][0]) if error["loc"] else None
    param = param_by_name.get(field_name) if field_name else None
    bits = [f"type={error['type']}"]
    if param is not None:
        bits.append(f"expected_type={param.py_type.__name__}")
    bits.append(f"input_value={error['input']!r}")
    bits.append(f"input_type={type(error['input']).__name__}")
    lines.append(f"  {error['msg']} [{', '.join(bits)}]")
    if param is not None and (param.description or param.example):
        hint = param.description
        if param.example:
            hint = f"{hint} — e.g. {param.example}" if hint else f"e.g. {param.example}"
        lines.append(f"    {hint}")
    elif error["type"] == "extra_forbidden" and field_name is not None:
        match = difflib.get_close_matches(field_name, valid_params, n=1, cutoff=0.6)
        if match:
            lines.append(f"    Unknown parameter — did you mean `{match[0]}`?")
        else:
            lines.append(f"    Unknown parameter. Valid params: {', '.join(valid_params)}")
    return lines


def sorted_groups(groups: list[str]) -> list[str]:
    """Sorts a list of groups always putting reserved public and admin at the beginning"""
    priority = ["public", "admin"]
    head = [g for g in priority if g in groups]
    tail = [g for g in groups if g not in priority]
    return head + tail


class ParamModel(BaseModel):
    name: str
    type: str = "str"
    required: bool = False
    default: Any = None
    description: str = ""
    example: str = ""
    override: Any = Field(default_factory=lambda: ...)

    @property
    def has_override(self) -> bool:
        return self.override is not ...

    @model_validator(mode="after")
    def typecheck(self):
        if self.type not in TYPE_MAP:
            raise ValueError(f"Unknown type '{self.type}' for parameter '{self.name}'")
        return self

    @property
    def py_type(self):
        return TYPE_MAP[self.type]


class ToolModel(BaseModel):
    groups: list[str] = Field(default_factory=list)
    name: str = ""
    fn: str | None = None
    exec: str | None = Field(default=None, alias="exec")
    curl: str | None = None
    python: str | None = None
    stdin: bool = False
    limits: dict | None = None
    cwd: str | None = None
    env: dict[str, str] | None = None
    env_file: str | None = None
    env_passthrough: bool | list[str] = False
    transform: str | list[str] | None = None
    cache_ttl: int | None = None
    description: str = ""
    example: str = ""
    params: list[ParamModel] | None = None
    return_type: str | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def validate_fn_or_exec(self):
        if self.curl:
            if self.fn or self.exec:
                raise ValueError(
                    "Tool must specify only one of 'fn', 'exec', or 'curl'"
                )
            self.exec = _curl_to_exec(self.curl, self.stdin)
        if self.fn and self.exec:
            raise ValueError("Tool must specify either 'fn' or 'exec', not both")
        if not self.fn and not self.exec:
            raise ValueError("Tool must specify either 'fn' or 'exec'")
        if self.python and self.exec:
            raise ValueError("'python' can only be used with 'fn', not 'exec'")
        if self.fn and not self.python:
            self.python = sys.executable
        if self.python:
            self.python = _resolve_python_path(self.python)
        return self

    @model_validator(mode="after")
    def introspect(self):
        if self.exec:
            if not self.name:
                raise ValueError("Exec tools must specify a 'name'")
            if self.params is None:
                self.params = []
            return self
        if self.fn is None or self.python is None:
            # Guaranteed by validate_fn_or_exec, which runs first: fn is set
            # whenever exec isn't, and python is set whenever fn is.
            raise RuntimeError("ToolModel invariant violated: fn/python unset with no exec")
        # Introspect whenever params or return_type is unset — an entry with
        # explicit params still needs a subprocess round-trip to learn the
        # function's return_type, but must not have its declared params
        # overwritten.
        if self.params is None or not self.return_type:
            info = _run_fn_introspection(
                self.python, self.fn, self.cwd, self.env, self.env_file, self.env_passthrough
            )
            if not self.name:
                self.name = info["name"]
            if not self.description:
                self.description = info["doc"]
            if not self.return_type:
                self.return_type = info.get("return_type")
            if self.params is None:
                self.params = [ParamModel(**p) for p in info["params"]]
        if not self.name:
            # params explicitly declared; derive name from path string
            self.name = _name_from_fn_path(self.fn)
        return self

    @property
    def unsafe_template_messages(self) -> list[str]:
        """Findings from the shell-template safety check, empty when clean.

        Covers the command of `exec`/`curl` tools and the `transform` pipeline
        of any tool, since both are rendered with the caller's parameters and
        run through a shell. A plain `fn` tool has no command, so only its
        `transform` (if any) is checked. See mcc.template.unsafe_template_params.
        """
        param_types = {p.name: p.type for p in self.visible_params}
        messages = []
        if self.exec:
            messages += unsafe_template_params(self.exec, param_types)
        if self._resolved_transform:
            messages += [
                f"in `transform`: {message}"
                for message in unsafe_template_params(self._resolved_transform, param_types)
            ]
        return messages

    @model_validator(mode="after")
    def check_template_safety(self):
        """Warns (or, with `strict_template_safety`, refuses to load) when an
        `exec`/`curl` command or a `transform` interpolates caller input into
        the shell raw. Runs after `introspect` so an `fn` tool's parameters,
        learned by introspection, are known."""
        messages = self.unsafe_template_messages
        if not messages:
            return self
        label = f"tool {self.name!r}: " if self.name else ""
        if settings.get("strict_template_safety", False):
            raise UnsafeTemplateError(label + "; ".join(messages))
        for message in messages:
            logger.warning("%s%s", label, message)
        return self

    @property
    def _resolved_transform(self) -> str | None:
        if self.transform is None:
            return None
        if isinstance(self.transform, list):
            return " | ".join(self.transform)
        return self.transform

    @property
    def visible_params(self):
        return [
            param
            for param in (self.params or [])
            if not param.has_override and not (self.fn and param.name == CONTEXT_PARAM)
        ]

    @property
    def hidden_params(self):
        return [
            param
            for param in (self.params or [])
            if param.has_override and not (self.fn and param.name == CONTEXT_PARAM)
        ]

    @property
    def sorted_groups(self):
        return sorted_groups(self.groups)

    @cached_property
    def callable(self) -> Callable:
        if self.exec:
            return make_exec_callable(
                self.exec,
                self.stdin,
                self.limits,
                self.cwd,
                self.env,
                self.env_file,
                self.env_passthrough,
                self._resolved_transform,
            )
        if self.fn is None or self.python is None:
            # Guaranteed by validate_fn_or_exec, which runs first: fn is set
            # whenever exec isn't, and python is set whenever fn is.
            raise RuntimeError("ToolModel invariant violated: fn/python unset with no exec")
        return make_py_callable(
            self.fn,
            self.python,
            self.limits,
            self.cwd,
            self.env,
            self.env_file,
            self.env_passthrough,
            self._resolved_transform,
        )

    @property
    def key(self):
        return ".".join(self.sorted_groups + [self.name])

    @property
    def param_model(self) -> type[BaseModel]:
        fields: dict = {}
        for param in self.visible_params:
            fields[param.name] = (
                param.py_type,
                ... if param.required else param.default,
            )
        return create_model(
            f"{self.key}_params",
            __config__=ConfigDict(extra="forbid"),
            **fields,
        )

    @property
    def signature(self) -> str:
        """
        Formats the signature block of a tool as markdown
        """
        return jinja_env.get_template("tool_signature.md").render(tool=self)

    def format_validation_error(self, exc: ValidationError) -> str:
        """Renders a `param_model` ValidationError enriched for an LLM caller:
        each offending field's YAML `description`/`example`, its expected type
        next to pydantic's own `input_type`, the tool's full valid-param list,
        and — since `param_model` sets `extra="forbid"` — an unrecognized
        param name fuzzy-matched against the real ones (a typo'd key would
        otherwise be silently dropped and never mentioned in `str(exc)` at
        all, only showing up indirectly as an unrelated "field required").
        """
        param_by_name = {param.name: param for param in self.visible_params}
        valid_params = list(param_by_name)
        errors = exc.errors(include_url=False)
        count = len(errors)
        header = (
            f"{count} validation error{'s' if count != 1 else ''} for {self.key}_params "
            f"(valid params: {', '.join(valid_params)})"
        )
        lines = [header]
        for error in errors:
            lines.extend(_format_param_error(error, param_by_name, valid_params))
        return "\n".join(lines)

    def allows(self, user: "UserModel") -> bool:
        """Returns True if a user can access this tool"""
        from mcc.auth import can_access

        return can_access(user, self)

    def in_groups(self, groups: set[str] | None) -> bool:
        """Returns True if `groups` is None, or this tool belongs to any of them."""
        return groups is None or bool(set(self.groups) & groups)

    async def call(self, **kwargs: Any) -> Any:
        """
        Executes a tool with given kwarg parameters.
        Any tool overriden params will be forced
        If its async it will be awaited

        Fires one ToolCallEvent to every on_tool_call hook per invocation —
        including a parameter-validation failure, not just a failure of the
        callable itself — carrying the caller's identity and visible params
        only (hidden/override values forced in below are never included; on
        a validation failure, before params are even known, params is empty).
        """
        user = current_user_var.get()
        key_prefix = user.key["prefix"] if user.key else None
        started_at = time.time()
        start = time.perf_counter()
        status, error = "success", None
        visible_values: dict[str, Any] = {}
        try:
            # Hidden/override params are excluded from param_model (and thus
            # rejected by its extra="forbid"), but a caller may still send
            # one — it must keep being silently dropped in favor of the
            # forced override value, not surfaced as an unknown-param error.
            hidden_names = {param.name for param in self.hidden_params}
            visible_kwargs = {k: v for k, v in kwargs.items() if k not in hidden_names}
            validated = self.param_model(**visible_kwargs)
            call_kwargs = validated.model_dump()
            for param in self.hidden_params:
                call_kwargs[param.name] = param.override
            visible_values = {p.name: call_kwargs[p.name] for p in self.visible_params}

            result = self.callable(**call_kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result
        except ValidationError as exc:
            status, error = "error", self.format_validation_error(exc)
            raise
        except Exception as exc:
            status, error = "error", f"{type(exc).__name__}: {exc}"
            logger.exception("Error calling %s with %s: %s", self.key, kwargs, exc)
            raise
        finally:
            await _fire_call_hooks(
                ToolCallEvent(
                    tool_key=self.key,
                    user=user,
                    key_prefix=key_prefix,
                    params=visible_values,
                    started_at=started_at,
                    duration=time.perf_counter() - start,
                    status=status,
                    error=error,
                )
            )
