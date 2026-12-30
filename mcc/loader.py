import glob as glob_module
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from time import time
from typing import ClassVar, cast

from envyaml import EnvYAML
from pydantic import ValidationError

from mcc.cache import cache, cached, params_hash
from mcc.db import ToolIndex
from mcc.db.base import embed_batch
from mcc.exec import _build_pyrunner_env
from mcc.models import ToolModel, UnsafeTemplateError
from mcc.settings import logger, settings


def _resolve_python(raw: str | None) -> str:
    """Resolve a python interpreter path to its absolute form."""
    candidate = raw or sys.executable
    return shutil.which(candidate) or candidate


def _introspect_key(entry: dict) -> tuple:
    """Grouping key for batch introspection: (python, cwd, env_file, env_items)."""
    return (
        _resolve_python(entry.get("python")),
        entry.get("cwd") or "",
        entry.get("env_file") or "",
        tuple(sorted((entry.get("env") or {}).items())),
    )


def _batch_introspect(
    python: str,
    fn_paths: list[str],
    source_path: Path,
    cwd: str | None,
    env_file: str | None,
    env: dict[str, str] | None,
) -> dict[str, dict]:
    """Run one introspect subprocess for all fn_paths sharing the same interpreter.

    Returns a map of fn_path → result dict. Raises ValueError on subprocess
    failure or per-item introspection errors, with the source file and full
    traceback in the message.
    """

    pyrunner_path = str(Path(__file__).with_name("pyrunner.py"))
    run_kwargs: dict = {
        "capture_output": True,
        "text": True,
        "timeout": 60,
    }
    effective_cwd = cwd if cwd else os.getcwd()
    run_kwargs["cwd"] = effective_cwd
    # MCC_SKIP_AUTOLOAD prevents recursive subprocess spawning when introspected
    # tools import mcc.loader (e.g. loader.reload); PYTHONPATH ensures cwd is importable
    run_kwargs["env"] = _build_pyrunner_env(env, env_file, False, effective_cwd)

    logger.debug("introspecting %d fn(s) with %s: %s", len(fn_paths), python, fn_paths)
    t0 = time()
    result = subprocess.run(  # nosec B603 -- argv list, no shell; python/pyrunner_path
        # are resolved internally and fn_paths come from admin-authored tool YAML, not
        # runtime/caller input
        [python, pyrunner_path, "introspect", *fn_paths],
        check=False,
        **run_kwargs,
    )
    logger.debug("introspect subprocess finished in %dms", (time() - t0) * 1000)
    if result.returncode != 0:
        raise ValueError(
            f"Introspection subprocess failed for {source_path}:\n{result.stderr}"
        )

    items: list[dict] = json.loads(result.stdout)
    results: dict[str, dict] = {}
    for item in items:
        fn_path = item["fn_path"]
        if "error" in item:
            raise ValueError(
                f"Failed to load tool '{fn_path}' from {source_path}:\n{item['error']}"
            )
        results[fn_path] = item
    return results


def _cascade_file_env(
    entries: list[dict], file_env_file: str | None, file_env: dict[str, str]
) -> None:
    """Fill each entry's env_file/env from file-level defaults; per-tool values win."""
    if not (file_env_file or file_env):
        return
    for entry in entries:
        if file_env_file and not entry.get("env_file"):
            entry["env_file"] = file_env_file
        if file_env:
            entry["env"] = {**file_env, **(entry.get("env") or {})}


def _apply_introspect_result(entry: dict, info: dict) -> None:
    """Fill an entry's name/description/params/return_type from an introspect result.
    Explicit values on the entry always take precedence."""
    if not entry.get("name"):
        entry["name"] = info["name"]
    if not entry.get("description"):
        entry["description"] = info["doc"]
    if not entry.get("params"):
        entry["params"] = info["params"]
    if not entry.get("return_type"):
        entry["return_type"] = info.get("return_type")


def _fill_missing_metadata(entries: list[dict], source_path: Path) -> None:
    """Batch introspect fn entries missing params and/or a return_type, grouped by
    interpreter. An entry with explicit params still needs this when return_type is
    unset — only return_type is filled in for it in that case."""
    needs_introspect = [
        (i, e)
        for i, e in enumerate(entries)
        if e.get("fn") and (not e.get("params") or not e.get("return_type"))
    ]
    if not needs_introspect:
        return

    groups: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
    for i, e in needs_introspect:
        groups[_introspect_key(e)].append((i, e))

    for key, group in groups.items():
        python, cwd, env_file, env_items = key
        env = dict(env_items) if env_items else None
        fn_paths = [e["fn"] for _, e in group]
        results = _batch_introspect(
            python, fn_paths, source_path, cwd or None, env_file or None, env
        )
        for _, e in group:
            _apply_introspect_result(e, results[e["fn"]])


def load_file(path: str | Path) -> list[ToolModel]:
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_file():
        raise ValueError(f"Tool file {path} not found")
    tool = EnvYAML(path, strict=False)
    if "tools" not in tool:
        logger.warning("%s: skipping, not a tool file (no 'tools' key)", path)
        return []
    parent_groups: list[str] = tool.get("groups", [])  # type: ignore[assignment]  # EnvYAML stubs return Unknown|None regardless of default
    entries: list[dict] = list(tool.get("tools", []))  # type: ignore[arg-type]  # EnvYAML stubs return Unknown|None regardless of default

    _cascade_file_env(
        entries,
        tool.get("env_file") or None,  # type: ignore[assignment]
        dict(tool.get("env") or {}),  # type: ignore[arg-type]
    )
    _fill_missing_metadata(entries, path)

    tools: list[ToolModel] = []
    for entry in entries:
        # fromkeys deduplicates while preserving order
        groups = list(dict.fromkeys(parent_groups + entry.pop("groups", [])))
        try:
            tools.append(ToolModel(groups=groups, **entry))
        except ValidationError as exc:
            refusals = _unsafe_template_errors(exc)
            # Anything besides a strict-mode refusal is a malformed tool: fail the load.
            if exc.error_count() != len(refusals):
                raise
            # strict_template_safety refuses only the flagged tool; the rest of this
            # file and the files after it still load.
            logger.error(
                "%s: refusing to load tool: %s", path, "; ".join(map(str, refusals))
            )
    return tools


def _unsafe_template_errors(exc: ValidationError) -> list[UnsafeTemplateError]:
    """The strict-mode template refusals among a ToolModel's validation errors."""
    refusals: list[UnsafeTemplateError] = []
    for error in exc.errors():
        cause = (error.get("ctx") or {}).get("error")
        if isinstance(cause, UnsafeTemplateError):
            refusals.append(cause)
    return refusals


def _resolve_tool_files(path_str: str) -> list[Path] | list[str]:
    """Expand a load() path entry — glob pattern, directory, or single file — to
    the concrete tool files it names."""
    if any(c in path_str for c in ("*", "?", "[")):
        return sorted(glob_module.glob(path_str, recursive=True))
    path = Path(path_str)
    if path.is_dir():
        return sorted(path.glob("*.y*ml"))
    return [path]


class Loader(dict):
    paths: ClassVar[set[str]] = set()

    def load(self, *paths: str | Path) -> None:
        t0 = time()
        before = len(self)
        for path in paths:
            path_str = str(path)
            self.paths.add(path_str)
            for file in _resolve_tool_files(path_str):
                for tool in load_file(file):
                    self.register(tool)
        added = len(self) - before
        logger.debug(
            "Loaded %d tools in %dms from %s ",
            added,
            (time() - t0) * 1000,
            [str(p) for p in paths],
        )

    def register(self, tool: ToolModel):
        if tool.key in self:
            raise ValueError(f"Duplicate tool {tool.name} in groups {tool.groups}")
        self[tool.key] = tool

    async def save(self) -> None:
        logger.debug("Indexing %d tools to Elasticsearch...", len(self))
        t0 = time()
        tools = list(self.values())
        vectors = await embed_batch([tool.signature for tool in tools])
        actions = [
            {
                "_index": settings.TOOL_INDEX,
                "_id": tool.key,
                "_source": {
                    "signature": tool.signature,
                    "groups": tool.groups,
                    "embedding": vector,
                },
            }
            for tool, vector in zip(tools, vectors, strict=True)
        ]
        async with ToolIndex() as idx:
            await idx.drop()
            await idx.create()
            await idx.bulk_put(actions)
        logger.debug("Indexing complete in %dms", (time() - t0) * 1000)

    async def reload(self):
        logger.info("Reloading tools...")
        t0 = time()
        self.clear()
        self.load(*self.paths)
        await self.save()

        await cache.delete_match("search:*")
        await cache.delete_match("whoami:*")
        logger.info("Reloaded %d tools in %dms", len(self), (time() - t0) * 1000)

    async def search(
        self,
        query: str,
        min_score: float | None = None,
        groups: set[str] | None = None,
    ) -> list[tuple[ToolModel, float]]:
        sorted_groups = sorted(groups) if groups else None
        search_ttl = (settings.get("cache") or {}).get("search_ttl", 0)
        cache_key = (
            f"search:{params_hash({'q': query, 's': min_score, 'g': sorted_groups})}"
            if search_ttl
            else None
        )

        async def _query() -> list[tuple[str, float]]:
            async with ToolIndex() as idx:
                return await idx.query(query, min_score, sorted_groups)

        hits = cast(
            list[tuple[str, float]], await cached(cache_key, _query, search_ttl)
        )
        return [(self[k], score) for k, score in hits if k in self]

    async def list_all(self):
        """Return every tool's signature, read from Elasticsearch.

        Reads from ES rather than the in-memory dict so this works when invoked
        as an fn-tool: exec subprocesses run with MCC_SKIP_AUTOLOAD=1, leaving
        the in-process loader empty."""
        async with ToolIndex() as idx:
            return "\n\n".join(await idx.signatures())


loader = Loader()
if not os.environ.get("MCC_SKIP_AUTOLOAD"):
    loader.load(Path(__file__).parent / "tools")
    if settings.tools:
        loader.load(*settings.tools)
    if extra := os.environ.get("MCC_TOOL_FILES"):
        loader.load(*extra.split(";"))
