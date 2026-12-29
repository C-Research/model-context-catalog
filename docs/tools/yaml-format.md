---
icon: lucide/file-text
---

# YAML Tool Format

Tools are defined in YAML files. Each file declares a list of tools, optionally scoped to one or more groups.

!!! tip "Be explicit"
    Fill out as much detail in the tool and parameter descriptions as all info is sent to the LLM for context on how to use it.

## Basic structure

```yaml
groups: [mygroup]       # optional — defaults to [public]
tools:
  - fn: mymodule:my_fn  # python callable (fn: or exec: required, not both)
    name: my-tool       # optional for fn, required for exec
    description: "..."  # optional for fn, recommended for exec
    example: "..."      # optional — shown to the LLM as a usage example
    params:             # optional for fn (introspected), required for exec
      - name: arg
        type: str
        required: true
```

Each tool uses either `fn` to call a Python callable or `exec` to run a shell command — see [Python Tools](python.md) and [Exec Tools](exec.md) respectively.

## `groups`

Controls which users can access the tools in this file. Can be set at the file level and overridden per tool:

```yaml
groups: [engineering]     # all tools in this file default to [engineering]
tools:
  - fn: mymodule:tool_a   # inherits [engineering]
  - fn: mymodule:tool_b
    groups: [admin]       # overrides to [admin] for this tool only
```

Omit `groups` entirely to default to `[public]` (accessible to all users).

### Group matching

A user is granted access if any of their groups matches one of the tool's declared groups. Matching is either an exact tag or a `prefix.*` pattern:

- An exact group (e.g. `engineering`) matches only that literal tag, wherever it appears in the tool's `groups` list.
- A `prefix.*` group (e.g. `atlas.*`) matches tools whose `groups` list *begins with* that prefix, in declared order (file-level groups first, then any per-tool override). It does not match tools where the prefix appears as a later, secondary tag.

```yaml
groups: [atlas]           # file-level: leading segment for every tool below
tools:
  - fn: mymodule:count_related     # groups: [atlas] -> "atlas.*" matches
  - fn: mymodule:cypher_query
    groups: [admin, atlas]         # groups: [admin, atlas] -> "atlas.*" does NOT match
                                    # ("atlas" is a secondary tag, not the leading segment)
```

So a user with `groups: [atlas.*]` sees `atlas.count_related` but not `admin.atlas.cypher_query` — even though the flat tag `atlas` (`groups: [atlas]` on the user) would grant both. Prefix and exact-tag grants aren't a superset of one another; give a user both forms if you want the union.

## `name`, `description`, and `example`

For `fn` tools `name` and `description` are optional — MCC introspects them from the callable. For `exec` tools, `name` is required and `description` should be set manually since there's no callable to inspect.

`example` is optional for all tool types. Use it to give the LLM a concrete usage example shown directly in the tool signature.

!!! tip "Description and example directly affect LLM behavior"
    The tool signature is the only information the LLM has about what a tool does and when to use it. A missing or vague description causes the LLM to misuse the tool or skip it entirely. A good `description` explains the tool's purpose and when to reach for it; a good `example` shows a realistic invocation so the LLM can pattern-match against it.

```yaml
tools:
  - fn: mymodule:send_email     # name → "send_email", description → __doc__
  - name: compress              # exec tools must declare name explicitly
    exec: "gzip {{ file | quote }}"
    description: Compress a file with gzip
    example: "compress file=/var/log/app.log"
```

## `params`

Params define what the tool accepts. For `fn` tools they're introspected automatically. For `exec` tools they must be declared explicitly.

```yaml
params:
  - name: message
    type: str
    required: true
    description: The message to send
    example: "Hello, world!"
  - name: retries
    type: int
    default: 3
    description: Number of retry attempts
```

See [Parameters](parameters.md) for types, defaults, and overrides.

## Tool key

Each tool gets a key derived from its groups and name. `public` and `admin` sort to the front:

| groups | name | key |
|--------|------|-----|
| `[public]` | `greet` | `public.greet` |
| `[admin]` | `shell` | `admin.shell` |
| `[admin, ops]` | `deploy` | `admin.ops.deploy` |

Use the key with `execute()`.

## Loading multiple files

Register YAML files or directories in `settings.local.yaml`:

```yaml
tools:
  - mytools.yaml
  - path/to/more_tools.yaml
  - path/to/tools_dir        # loads all *.yaml files in this directory
```

---

## Runtime options

The following fields apply to both `fn` and `exec` tools. They control the subprocess environment and execution constraints. Tool-specific options (`python:` for fn, `stdin:` for exec) are covered in their respective pages.

### Quick reference

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `env` | `dict` | `{}` | Explicit environment variables |
| `env_file` | `str` | none | Path to a `.env` file to source |
| `env_passthrough` | `bool` or `list[str]` | `false` | Parent env to inherit on top of the always-present env floor: `false` (floor only), a list of case-sensitive globs (allowlist), or `true` (everything) |
| `transform` | `str` or `list[str]` | none | Shell pipeline to filter output before returning to the LLM |
| `cwd` | `str` | inherit | Working directory for the subprocess |
| `cache_ttl` | `int` | none | Cache responses for N seconds; omit to disable caching |
| `limits` | `dict` | none | Unix resource limits (memory, CPU, etc.) and wall-clock `timeout` |

---

### `env`, `env_file`, and `env_passthrough`

Control what environment variables the subprocess receives. See [Environment Variables](env-vars.md) for the full reference — including `env:` key/value pairs, `env_file:` dotenv files, combining them, the always-present env floor, and the `env_passthrough` field (`false`, a glob allowlist, or `true`) that controls how much of the parent environment the subprocess inherits.

---

### `transform`

!!! note "Quote values in `exec` and `curl` commands"
    `exec:` and `curl:` commands, and `transform:` pipelines, run through a shell, so caller-supplied strings, lists and dicts must go through `| quote` or `| urlencode`; MCC warns about (or, with `strict_template_safety`, refuses, tool by tool) templates that don't. See [Template safety check](exec.md#template-safety-check).

Pipe tool output through a shell command before it's returned to the LLM. Use this to strip noise from large HTML, XML, or JSON responses so less content lands in the LLM's context window.

```yaml
tools:
  # single command
  - name: fetch-article
    curl: "https://example.com/{{ slug | urlencode }}"
    transform: "pup 'article p text{}'"

  # multi-step pipeline (list is joined with |)
  - name: search
    curl: "https://api.example.com/search?q={{ query | urlencode }}"
    transform:
      - "jq -r '.hits[].title'"
      - "head -c 4000"
```

The transform value is Jinja-templated with the same kwargs as the main command:

```yaml
tools:
  - name: extract
    curl: "https://example.com/{{ path | urlencode }}"
    transform: "jq -r {{ ('.' ~ field) | quote }}"
    params:
      - name: path
        type: str
        required: true
      - name: field
        type: str
        default: data
```

`transform` is run through a shell like `exec:` commands, so the same quoting rules and [safety check](exec.md#template-safety-check) apply to it. Works with both `exec`/`curl` tools and `fn` tools. If the tool call fails, the transform is skipped and the error is returned unchanged. The transform shares the tool's `limits.timeout` budget.

---

### `cwd`

Set the working directory for the subprocess. Defaults to the MCC server's working directory.

```yaml
tools:
  - name: build
    exec: make all
    cwd: /srv/myproject

  - fn: mypackage.jobs:run
    cwd: /data/workspace
```

Useful when a tool reads relative paths or relies on a specific project root.

---

### `cache_ttl`

Cache tool responses for N seconds. When set, identical calls (same tool key and parameters) return the cached result without re-executing the tool. Useful for slow or rate-limited tools like OSINT lookups.

Omit `cache_ttl` entirely to disable caching for a tool (the default).

```yaml
tools:
  - fn: osint.crtsh:search
    cache_ttl: 300    # cache certificate transparency results for 5 minutes

  - fn: osint.abuseipdb:check_ip
    cache_ttl: 60     # IP reputation data — shorter TTL, changes more often
```

The cache backend is configured in `settings.yaml` under `cache.backend` (defaults to in-memory; set to a Redis URI for shared caching across instances).

---

### `limits`

Cap CPU time, memory, file sizes, open file descriptors, and wall-clock timeout. See [Resource Limits](limits.md) for a full reference.

```yaml
tools:
  - name: sandbox
    exec: python {{ script | quote }}
    limits:
      timeout: 30      # kill after 30 wall-clock seconds
      mem_mb: 256      # max virtual memory
      cpu_sec: 10      # max CPU time in seconds
      fsize_mb: 50     # max file write size
      nofile: 64       # max open file descriptors
    params:
      - name: script
        type: str
        required: true
```

`timeout` is the only limit that applies on all platforms; the others are Unix only.
