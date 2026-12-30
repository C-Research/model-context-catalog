import json

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

import mcc.routes as routes_module
from mcc.auth import create_user
from mcc.auth.keys import create_key
from mcc.context import ANONYMOUS_USER, UserModel, current_user_var
from mcc.middleware import check_rate_limit, record_tool_call
from mcc.models import _call_hooks, on_tool_call
from mcc.routes import (
    healthz,
    metrics,
    route,
    search_tools,
    tool_detail,
    tool_execute,
    tools,
    users_list,
    whoami,
)
from mcc.settings import settings as real_settings


def _request(headers=None, query="", path_params=None, body=b""):
    raw_headers = [
        (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
    ]
    request = Request(
        {
            "type": "http",
            "headers": raw_headers,
            "query_string": query.encode(),
            "path_params": path_params or {},
        }
    )
    request._body = body
    return request


class TestRouteModes:
    """@route's four auth modes and its contradiction guard, exercised through
    the already-registered production handlers rather than registering
    throwaway test routes (since @route self-registers onto the shared `mcp`
    instance as a side effect of decoration)."""

    async def test_default_mode_missing_key_returns_401(self, non_dev_auth):
        response = await whoami(_request())
        assert response.status_code == 401

    async def test_default_mode_valid_key_resolves_user(self, users_idx, keys_idx):
        await create_user("ci-bot")
        raw = await create_key("ci-bot", ttl_days=90)
        response = await whoami(_request({"Authorization": f"Bearer {raw}"}))
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "ci-bot"

    async def test_anonymous_mode_ignores_a_present_valid_key(self, users_idx, keys_idx):
        await create_user("ci-bot", groups=["admin"])
        raw = await create_key("ci-bot", ttl_days=90)
        # healthz's body never reads request.user; this confirms anonymous
        # mode doesn't 401 or otherwise choke when a valid key is present.
        response = await healthz(_request({"Authorization": f"Bearer {raw}"}))
        assert response.status_code == 200

    @staticmethod
    def _optional_route(monkeypatch):
        """An optional-mode route built without registering it on the shared mcp."""
        monkeypatch.setattr(
            routes_module.mcp, "custom_route", lambda *a, **k: (lambda fn: fn)
        )

        @route("/__test_optional__", optional=True)
        async def handler(request):
            return JSONResponse({"username": request.user.username})

        return handler

    async def test_optional_mode_no_key_does_not_401(self, non_dev_auth, monkeypatch):
        handler = self._optional_route(monkeypatch)
        response = await handler(_request())
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "anonymous"

    async def test_optional_mode_valid_key_resolves_user(
        self, users_idx, keys_idx, monkeypatch
    ):
        handler = self._optional_route(monkeypatch)
        await create_user("ci-bot")
        raw = await create_key("ci-bot", ttl_days=90)
        response = await handler(_request({"Authorization": f"Bearer {raw}"}))
        assert json.loads(response.body)["username"] == "ci-bot"

    async def test_admin_mode_missing_key_returns_401(self, non_dev_auth):
        response = await users_list(_request())
        assert response.status_code == 401

    async def test_admin_mode_non_admin_key_returns_401(self, users_idx, keys_idx):
        await create_user("ci-bot", groups=["public"])
        raw = await create_key("ci-bot", ttl_days=90)
        response = await users_list(_request({"Authorization": f"Bearer {raw}"}))
        assert response.status_code == 401

    async def test_admin_mode_admin_key_returns_200(self, users_idx, keys_idx):
        await create_user("ci-bot", groups=["admin"])
        raw = await create_key("ci-bot", ttl_days=90)
        response = await users_list(_request({"Authorization": f"Bearer {raw}"}))
        assert response.status_code == 200

    def test_admin_with_anonymous_raises_at_decoration_time(self):
        with pytest.raises(ValueError):
            route("/__test_invalid__", admin=True, anonymous=True)

    def test_admin_with_optional_raises_at_decoration_time(self):
        with pytest.raises(ValueError):
            route("/__test_invalid__", admin=True, optional=True)


class TestCurrentUserVarSetByRoute:
    """route()'s wrapper mirrors AuthMiddleware's job for the MCP transport:
    sets current_user_var, not just request.scope["user"], so identity is
    uniformly readable from ToolModel.call()'s hook regardless of transport."""

    async def test_resolved_user_sets_current_user_var(self, users_idx, keys_idx):
        await create_user("ci-bot")
        raw = await create_key("ci-bot", ttl_days=90)
        try:
            await whoami(_request({"Authorization": f"Bearer {raw}"}))
            assert current_user_var.get().username == "ci-bot"
        finally:
            current_user_var.set(ANONYMOUS_USER)

    async def test_anonymous_route_sets_current_user_var_to_anonymous(self):
        current_user_var.set(UserModel(username="stale"))
        try:
            await healthz(_request())
            assert current_user_var.get().is_anonymous
        finally:
            current_user_var.set(ANONYMOUS_USER)


class TestApiKeyQueryParamFallback:
    async def test_query_param_used_when_no_header_present(self, users_idx, keys_idx):
        await create_user("ci-bot")
        raw = await create_key("ci-bot", ttl_days=90)
        response = await whoami(_request(query=f"api-key={raw}"))
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "ci-bot"

    async def test_header_takes_precedence_over_query_param(self, users_idx, keys_idx):
        await create_user("ci-bot")
        raw = await create_key("ci-bot", ttl_days=90)
        response = await whoami(
            _request({"X-API-Key": raw}, query="api-key=garbage")
        )
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "ci-bot"


class TestToolDetail:
    async def test_unknown_key_returns_404(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_detail(_request(path_params={"key": "no.such.tool"}))
        assert response.status_code == 404

    async def test_inaccessible_key_returns_404_same_as_unknown(
        self, make_caller, load_fixture
    ):
        load_fixture("tools_grouped.yaml")
        headers = await make_caller("plain-user")
        response = await tool_detail(
            _request(headers, path_params={"key": "example.echo"})
        )
        assert response.status_code == 404

    async def test_accessible_public_tool_returns_detail(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_detail(_request(path_params={"key": "public.echo"}))
        assert response.status_code == 200
        assert json.loads(response.body)["key"] == "public.echo"


class TestToolExecute:
    async def test_unknown_key_returns_404_plain_text(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_execute(
            _request(path_params={"key": "no.such.tool"})
        )
        assert response.status_code == 404
        assert bytes(response.body).decode() == "Not found"

    async def test_inaccessible_key_returns_404_same_as_unknown(
        self, make_caller, load_fixture
    ):
        load_fixture("tools_grouped.yaml")
        headers = await make_caller("plain-user")
        response = await tool_execute(
            _request(headers, path_params={"key": "example.echo"})
        )
        assert response.status_code == 404

    async def test_successful_call_returns_result_as_text(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_execute(
            _request(
                path_params={"key": "public.echo"},
                body=json.dumps({"message": "hi"}).encode(),
            )
        )
        assert response.status_code == 200
        assert json.loads(bytes(response.body).decode()) == ["hi"]

    async def test_non_object_body_returns_400(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=b"[1, 2, 3]")
        )
        assert response.status_code == 400

    async def test_malformed_json_body_returns_400(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=b"{not json")
        )
        assert response.status_code == 400

    async def test_validation_error_returns_400_one_line_by_default(self, load_fixture):
        load_fixture("tools_public.yaml")
        response = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=b"{}")
        )
        assert response.status_code == 400
        text = bytes(response.body).decode()
        assert "validation error" in text
        assert "The message to echo back" in text
        assert "Traceback (most recent call last):" not in text

    async def test_validation_error_returns_full_traceback_when_debug(
        self, load_fixture, monkeypatch
    ):
        load_fixture("tools_public.yaml")
        monkeypatch.setattr(routes_module.settings, "DEBUG", True)
        response = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=b"{}")
        )
        assert response.status_code == 400
        assert "Traceback (most recent call last):" in bytes(response.body).decode()


class TestToolExecuteRateLimit:
    async def test_shares_bucket_with_mcp_execute(self, load_fixture, monkeypatch):
        load_fixture("tools_public.yaml")
        monkeypatch.setattr(real_settings.rate_limit, "enabled", True)
        monkeypatch.setattr(real_settings.rate_limit, "default", "1/60s")

        first = await tool_execute(
            _request(
                path_params={"key": "public.echo"},
                body=json.dumps({"message": "hi"}).encode(),
            )
        )
        assert first.status_code == 200

        # Same bucket key format RateLimitMiddleware uses for MCP execute() —
        # already exhausted by the REST call above.
        exceeded, _remaining = await check_rate_limit("public.echo", "dev-admin")
        assert exceeded is True

    async def test_throttled_call_returns_429(self, load_fixture, monkeypatch):
        load_fixture("tools_public.yaml")
        monkeypatch.setattr(real_settings.rate_limit, "enabled", True)
        monkeypatch.setattr(real_settings.rate_limit, "default", "1/60s")
        body = json.dumps({"message": "hi"}).encode()

        first = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=body)
        )
        second = await tool_execute(
            _request(path_params={"key": "public.echo"}, body=body)
        )
        assert first.status_code == 200
        assert second.status_code == 429


class TestUsersList:
    async def test_keys_omitted_by_default(self, users_idx, keys_idx):
        await create_user("ci-bot", groups=["admin"])
        raw = await create_key("ci-bot", ttl_days=90)
        response = await users_list(_request({"Authorization": f"Bearer {raw}"}))
        body = json.loads(response.body)
        assert all("key" not in u for u in body)

    async def test_keys_included_when_requested(self, users_idx, keys_idx):
        await create_user("ci-bot", groups=["admin"])
        raw = await create_key("ci-bot", ttl_days=90)
        response = await users_list(
            _request({"Authorization": f"Bearer {raw}"}, query="keys=true")
        )
        body = json.loads(response.body)
        ci_bot = next(u for u in body if u["username"] == "ci-bot")
        assert ci_bot["key"]["prefix"].startswith("mcc_")


class TestMetrics:
    async def test_anonymous_access_returns_200(self):
        response = await metrics(_request())
        assert response.status_code == 200

    async def test_reflects_calls_from_either_transport(self):
        record_tool_call("public.echo", "success", 0.01)
        response = await metrics(_request())
        text = bytes(response.body).decode()
        assert 'mcc_tool_calls_total{status="success",tool="public.echo"}' in text


_TOOL_ROUTES = [
    ("GET /tools", tools, {}),
    ("GET /tools/{key}", tool_detail, {"path_params": {"key": "public.echo"}}),
    (
        "POST /tools/{key}",
        tool_execute,
        {
            "path_params": {"key": "public.echo"},
            "body": json.dumps({"message": "hi"}).encode(),
        },
    ),
    ("GET /search", search_tools, {"query": "q=echo"}),
]


class TestToolRoutesRequireAuth:
    """The four tool routes sit outside the MCP auth provider, so each must
    enforce authentication itself."""

    @pytest.mark.parametrize(("label", "handler", "kwargs"), _TOOL_ROUTES)
    async def test_missing_key_returns_401(
        self, label, handler, kwargs, load_fixture, non_dev_auth
    ):
        load_fixture("tools_public.yaml")
        response = await handler(_request(**kwargs))
        assert response.status_code == 401, label

    @pytest.mark.parametrize(("label", "handler", "kwargs"), _TOOL_ROUTES)
    async def test_invalid_key_returns_401(self, label, handler, kwargs, load_fixture):
        load_fixture("tools_public.yaml")
        response = await handler(
            _request({"Authorization": "Bearer garbage"}, **kwargs)
        )
        assert response.status_code == 401, label

    async def test_unauthenticated_post_does_not_run_the_tool(
        self, load_fixture, non_dev_auth
    ):
        load_fixture("tools_public.yaml")
        events = []

        async def hook(event):
            events.append(event)

        on_tool_call(hook)
        try:
            response = await tool_execute(_request(**_TOOL_ROUTES[2][2]))
        finally:
            _call_hooks.remove(hook)
        assert response.status_code == 401
        assert events == []

    async def test_authenticated_user_with_no_groups_runs_public_tool(
        self, make_caller, load_fixture, non_dev_auth
    ):
        load_fixture("tools_public.yaml")
        headers = await make_caller("plain-user")
        response = await tool_execute(_request(headers, **_TOOL_ROUTES[2][2]))
        assert response.status_code == 200


class TestDevAuthRoutes:
    """Dev auth modes always resolve a user, so keyless requests never 401."""

    @pytest.mark.parametrize(("label", "handler", "kwargs"), _TOOL_ROUTES)
    async def test_no_key_does_not_401_with_empty_users_index(
        self, label, handler, kwargs, load_fixture, users_idx
    ):
        load_fixture("tools_public.yaml")
        response = await handler(_request(**kwargs))
        assert response.status_code != 401, label

    async def test_no_key_resolves_first_stored_user_in_group(
        self, load_fixture, users_idx
    ):
        load_fixture("tools_public.yaml")
        await create_user("first-admin", groups=["admin"])
        response = await whoami(_request())
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "first-admin"

    async def test_no_key_resolves_placeholder_when_no_users_exist(self, users_idx):
        response = await whoami(_request())
        assert response.status_code == 200
        assert json.loads(response.body)["username"] == "dev-admin"

    async def test_admin_route_open_in_dev_admin_mode(self, users_idx):
        response = await users_list(_request())
        assert response.status_code == 200

    async def test_admin_route_still_requires_admin_in_dev_public_mode(
        self, users_idx, monkeypatch
    ):
        monkeypatch.setattr(real_settings, "AUTH", "dev-public")
        response = await users_list(_request())
        assert response.status_code == 401

    async def test_invalid_key_still_returns_401_in_dev_mode(self, users_idx):
        response = await tools(_request({"Authorization": "Bearer garbage"}))
        assert response.status_code == 401
