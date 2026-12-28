---
icon: lucide/lock
---

# Auth & Permissions Overview

MCC uses a layered permission model. Every `execute()` call checks whether the requesting user is allowed to run the target tool.

## Permission hierarchy

Every tool call needs an authenticated caller. An anonymous caller is denied before anything else is checked, for every tool, including `public` ones. For an authenticated user the checks run in order — first match wins:

```
0. caller is anonymous            →  denied (always)
1. tool.groups contains "public"  →  allowed (any authenticated user)
   or tool declares no groups
2. user is in "admin" group       →  allowed
3. tool.groups ∩ user.groups ≠ ∅  →  allowed (group overlap)
4. tool.key in user.tools         →  allowed (explicit grant)
5. otherwise                      →  denied
```

## Data flow

```
MCP request (with token)
  └─ auth backend resolves token → identity claims
  └─ get_current_user() resolves claims → UserModel
       ├─ user store record (by email, then login), if any
       └─ + groups from the token's roles claim, if claims.roles_claim is set
  └─ can_access(user, tool) runs the hierarchy above
```

A caller with neither a user-store record nor any matching role is anonymous: no tools are available, and the HTTP tool routes respond `401`. See [Groups from IdP roles](backends.md#groups-from-idp-roles) to manage groups in your identity provider instead of the user store.

## Public tools

Any tool in the `public` group is accessible to every **authenticated** user, whatever their own groups. Unauthenticated callers cannot call it:

```yaml
groups: [public]
tools:
  - fn: mymodule:open_tool
```

## Admin access

Users in the `admin` group can execute any tool regardless of its groups. Grant admin:

```bash
mcc user grant alice -g admin
```

## Next steps

- [Users & Groups](users-groups.md) — managing users via CLI
- [Auth Backends](backends.md) — OAuth providers and dev mode
