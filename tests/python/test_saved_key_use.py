"""Where a model connection takes its key: a set variable first, then the saved key.

Offline: hosted services are reached through a transport passed in, and declared
servers through loopback imitation servers that record the headers they receive.
"""

import asyncio
import json
import os
import subprocess
import sys

import httpx
import pytest
from loopback_models import ModelServer, model_list, reply

from gearfifth.config import load_config
from gearfifth.credentials import save_key, take_notices
from gearfifth.model_setup import Server, list_configured_models, list_models
from gearfifth.presentation import show_status
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider
from gearfifth.runtime import open_runtime

KEY = "mk2-Hb47Tc2N-Wy6Ld3Qs"
HALVES = ("Hb47Tc2N", "Wy6Ld3Qs")


def chat_request():
    return {
        "model": "m",
        "system": "be brief",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "tools": [],
    }


@pytest.fixture
def places(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    workspace.mkdir()
    take_notices()
    return home, workspace


def configured(home, workspace, text="", **overrides):
    if text:
        (home / ".gearfifth/config.toml").write_text(text)
    config = load_config(workspace, overrides, home=home)
    config["home"] = str(home)
    return config


async def sent_headers(provider) -> dict:
    """The headers of one request, answered with 401 so that no reply format matters."""
    seen = []

    def respond(request):
        seen.append(dict(request.headers))
        return httpx.Response(401, json={"error": {"message": "fixture refusal"}})

    provider.transport = httpx.MockTransport(respond)
    with pytest.raises(GearFifthError) as caught:
        _ = [item async for item in provider.stream(chat_request())]
    assert caught.value.code == "provider_auth"
    return seen[-1]


@pytest.mark.parametrize(
    "environment,expected",
    [
        ({"OPENROUTER_API_KEY": "made-up-from-variable"}, "made-up-from-variable"),
        ({"OPENROUTER_API_KEY": "  \t "}, KEY),
        ({"OPENROUTER_API_KEY": ""}, KEY),
        ({}, KEY),
    ],
)
async def test_a_set_variable_comes_first_and_the_saved_key_otherwise(
    places, environment, expected
):
    home, workspace = places
    save_key("openrouter", KEY, home)
    config = configured(home, workspace, provider="openrouter", model="some/model")
    provider = create_provider(config, env=environment.get)
    headers = await sent_headers(provider)
    assert headers["authorization"] == f"Bearer {expected}"
    assert provider.options.key_service == (None if expected != KEY else "openrouter")
    assert KEY not in os.environ.values() and KEY not in repr(config)


async def test_without_either_the_message_names_both_ways(places):
    home, workspace = places
    config = configured(home, workspace, provider="openrouter", model="some/model")
    with pytest.raises(GearFifthError) as caught:
        create_provider(config, env={}.get)
    assert caught.value.message == (
        'provider "openrouter" reads its API key from the environment variable '
        "OPENROUTER_API_KEY, which is not set, and no key is saved for openrouter; set the "
        "variable, or save the key with: gearfifth connect openrouter"
    )


@pytest.mark.parametrize(
    "text,overrides",
    [
        ("", {"provider": "openrouter", "api_key_env": "MY_ROUTER_KEY"}),
        ('[providers.openrouter]\napi_key_env = "MY_ROUTER_KEY"\n', {"model": "openrouter/m"}),
        ('api_key_env = "MY_ROUTER_KEY"\n', {"provider": "anthropic"}),
    ],
)
async def test_a_named_variable_is_the_only_source(places, text, overrides):
    home, workspace = places
    save_key("openrouter", KEY, home)
    save_key("anthropic", KEY, home)
    config = configured(home, workspace, text, **{"model": "m", **overrides})
    with pytest.raises(GearFifthError) as caught:
        create_provider(config, env={}.get)
    # A variable named on purpose is the only source: the message says to set it, and
    # neither offers a saved key nor sends the person to gearfifth connect.
    assert caught.value.message.endswith(
        "MY_ROUTER_KEY, which is not set; set it to the provider's key"
    )
    assert "saved" not in caught.value.message and "connect" not in caught.value.message
    provider = create_provider(config, env={"MY_ROUTER_KEY": "made-up-named"}.get)
    headers = await sent_headers(provider)
    assert KEY not in str(headers) and "made-up-named" in str(headers)


async def test_a_hosted_services_saved_key_goes_only_to_its_own_address(places):
    home, workspace = places
    save_key("openrouter", KEY, home)
    save_key("anthropic", KEY, home)
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(401, {"error": {"message": "who"}})}
    ) as server:
        config = configured(
            home, workspace, provider="openrouter", model="m", endpoint=server.url + "/v1"
        )
        provider = create_provider(config, env={}.get)
        with pytest.raises(GearFifthError):
            _ = [item async for item in provider.stream(chat_request())]
        assert "authorization" not in server.requests[-1].headers
        declared = configured(
            home,
            workspace,
            f'[providers.openrouter]\nendpoint = "{server.url}/v1"\n',
            model="openrouter/m",
        )
        provider = create_provider(declared, env={}.get)
        with pytest.raises(GearFifthError):
            _ = [item async for item in provider.stream(chat_request())]
        assert "authorization" not in server.requests[-1].headers
    elsewhere = configured(
        home, workspace, "", provider="anthropic", model="m", endpoint="https://gateway.example"
    )
    with pytest.raises(GearFifthError) as caught:
        create_provider(elsewhere, env={}.get)
    assert "ANTHROPIC_API_KEY, which is not set" in caught.value.message
    assert "saved" not in caught.value.message


async def test_the_single_provider_names_use_their_services_saved_key(places):
    home, workspace = places
    save_key("anthropic", KEY, home)
    save_key("openai", "made-up-openai-key", home)
    anthropic = create_provider(configured(home, workspace, model="claude-m"), env={}.get)
    assert (await sent_headers(anthropic))["x-api-key"] == KEY
    for provider in ("openai", "openai-responses"):
        adapter = create_provider(
            configured(home, workspace, provider=provider, model="m"), env={}.get
        )
        assert (await sent_headers(adapter))["authorization"] == "Bearer made-up-openai-key"


async def test_a_declared_server_uses_the_key_saved_under_its_name(places):
    home, workspace = places
    save_key("gw", KEY, home)
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(401, {"error": {"message": "nope"}})}
    ) as server:
        config = configured(
            home, workspace, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        provider = create_provider(config, env={}.get)
        with pytest.raises(GearFifthError):
            _ = [item async for item in provider.stream(chat_request())]
        assert server.requests[-1].headers["authorization"] == f"Bearer {KEY}"
        # A credential header the user named stays the only credential.
        config = configured(
            home,
            workspace,
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
            '[providers.gw.headers_env]\nAuthorization = "GATEWAY_TOKEN"\n',
        )
        provider = create_provider(config, env={"GATEWAY_TOKEN": "Bearer made-up-gw"}.get)
        with pytest.raises(GearFifthError):
            _ = [item async for item in provider.stream(chat_request())]
        assert server.requests[-1].headers["authorization"] == "Bearer made-up-gw"


def refusal(status, text):
    return {("POST", "/v1/chat/completions"): reply(status, {"error": {"message": text}})}


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_saved_key_says_so_and_how_to_replace_it(places, status):
    home, workspace = places
    save_key("gw", KEY, home)
    async with ModelServer(refusal(status, f"invalid key {KEY}")) as server:
        endpoint = server.url + "/v1"
        config = configured(
            home, workspace, f'model = "gw/m"\n[providers.gw]\nendpoint = "{endpoint}"\n'
        )
        provider = create_provider(config, env={}.get)
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in provider.stream(chat_request())]
    permissions = " or its permissions" if status == 403 else ""
    assert caught.value.message == (
        f"the provider at {endpoint} did not accept the saved key for gw{permissions}; "
        f"run gearfifth connect gw to replace it (HTTP {status}): invalid key <redacted>"
    )


async def test_a_refused_variable_keeps_its_wording(places):
    home, workspace = places
    save_key("gw", KEY, home)
    async with ModelServer(refusal(401, "invalid key made-up-variable-key")) as server:
        endpoint = server.url + "/v1"
        config = configured(
            home,
            workspace,
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{endpoint}"\napi_key_env = "GW_KEY"\n',
        )
        provider = create_provider(config, env={"GW_KEY": "made-up-variable-key"}.get)
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in provider.stream(chat_request())]
    assert server.requests[-1].headers["authorization"] == "Bearer made-up-variable-key"
    assert caught.value.message == (
        f"the provider at {endpoint} rejected the key in GW_KEY (HTTP 401): invalid key <redacted>"
    )


@pytest.mark.parametrize("before", [480, 490, 495, 499])
async def test_a_saved_key_cut_by_the_shortened_reply_is_still_hidden(places, before):
    home, workspace = places
    save_key("gw", KEY, home)
    async with ModelServer(refusal(401, "x" * before + KEY + " and more text")) as server:
        config = configured(
            home, workspace, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        provider = create_provider(config, env={}.get)
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in provider.stream(chat_request())]
    message = caught.value.message
    assert message.endswith("<redacted>…") or message.endswith("<redacted> and more text")
    assert not any(KEY[:length] in message for length in range(4, len(KEY) + 1))


async def test_a_network_failure_that_quotes_the_saved_key_is_hidden(places):
    home, workspace = places
    save_key("openrouter", KEY, home)
    provider = create_provider(configured(home, workspace, provider="openrouter", model="m"))

    def respond(request):
        raise httpx.ConnectError(f"refused while sending {request.headers['authorization']}")

    provider.transport = httpx.MockTransport(respond)
    provider.retry = type(provider.retry)(max_attempts=1)
    with pytest.raises(GearFifthError) as caught:
        _ = [item async for item in provider.stream(chat_request())]
    assert caught.value.code == "provider_network"
    assert not any(half in caught.value.message for half in HALVES)
    assert "<redacted>" in caught.value.message


async def test_model_lists_use_the_saved_key_and_say_when_it_is_refused(places):
    home, workspace = places
    save_key("gw", KEY, home)
    async with ModelServer({("GET", "/v1/models"): model_list(["m1"])}) as server:
        config = configured(
            home, workspace, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        rows = await list_configured_models(config, {})
        assert [row["model"] for row in rows] == ["m1"]
        assert server.requests[-1].headers["authorization"] == f"Bearer {KEY}"
    async with ModelServer({("GET", "/v1/models"): reply(401, {"error": KEY})}) as server:
        config = configured(
            home, workspace, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        (row,) = await list_configured_models(config, {})
        assert row["error"] == (
            f"{server.url}/v1 refused the model list (HTTP 401); it did not accept the saved "
            "key for gw; run gearfifth connect gw to replace it"
        )


async def test_a_listing_sends_a_named_credential_header_instead_of_the_saved_key(places):
    home, workspace = places
    save_key("openrouter", KEY, home)
    seen = []

    def respond(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    config = configured(
        home,
        workspace,
        'model = "openrouter/m"\n[providers.openrouter]\n'
        '[providers.openrouter.headers_env]\nAuthorization = "ROUTER_TOKEN"\n',
    )
    environ = {"ROUTER_TOKEN": "Bearer made-up-header"}
    await list_configured_models(config, environ, transport=httpx.MockTransport(respond))
    plain = configured(home, workspace, 'model = "openrouter/m"\n[providers.openrouter]\n')
    await list_configured_models(plain, {}, transport=httpx.MockTransport(respond))
    assert seen == ["Bearer made-up-header", f"Bearer {KEY}"]


async def test_a_hosted_listing_takes_the_variable_first_then_the_saved_key(places):
    home, _ = places
    save_key("groq", KEY, home)
    seen = []

    def respond(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    server = Server("groq", "Groq", "https://api.groq.com/openai/v1", False, "GROQ_API_KEY")
    transport = httpx.MockTransport(respond)
    await list_models(server, {}, transport=transport, home=home)
    await list_models(server, {"GROQ_API_KEY": "made-up-var"}, transport=transport, home=home)
    elsewhere = Server("groq", "Groq", "https://proxy.example/v1", False, None)
    await list_models(elsewhere, {}, transport=transport, home=home)
    assert seen == [f"Bearer {KEY}", "Bearer made-up-var", None]


class Notes:
    def __init__(self):
        self.lines = []

    def note(self, text="", *, role=None):
        self.lines.append(text)


async def test_a_session_names_the_saved_key_in_its_status_and_says_what_it_tightened(places):
    home, workspace = places
    path = save_key("gw", KEY, home)
    path.chmod(0o644)
    async with ModelServer({}) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        config = load_config(workspace, home=home)
        runtime = await open_runtime(config, workspace, home=home)
        try:
            notes = Notes()
            show_status(notes, runtime.config, runtime.session.id, None)
            assert f"provider: gw at 127.0.0.1:{server.port} · saved key for gw" in notes.lines
            assert any(str(path) in warning for warning in runtime.status()["warnings"])
            assert KEY not in repr(runtime.config) and KEY not in repr(runtime.status())
        finally:
            await runtime.close()
    assert (path.stat().st_mode & 0o777) == 0o600


def damage_the_key_file(home, tmp_path, damage):
    """A key file that cannot be used: invalid JSON, or behind a linked state folder."""
    state = home / ".gearfifth"
    if damage == "invalid":
        (state / "credentials.json").write_text('{"openrouter": "made-up",}\n')
        (state / "credentials.json").chmod(0o600)
        return "is not a valid file of saved keys"
    real = tmp_path / "dotfiles"
    state.rename(real)
    state.symlink_to(real)
    (real / "credentials.json").write_text(json.dumps({"local": KEY}))
    (real / "credentials.json").chmod(0o600)
    return "is a symbolic link, so Gear Fifth keeps no saved keys in it"


LOCAL = 'model = "local/m"\n[providers.local]\nendpoint = "http://127.0.0.1:9/v1"\n'


@pytest.mark.parametrize("damage", ["invalid", "linked"])
async def test_a_key_file_that_cannot_be_used_stops_only_a_connection_that_needs_a_key(
    places, tmp_path, damage
):
    home, workspace = places
    reason = damage_the_key_file(home, tmp_path, damage)
    local = configured(home, workspace, LOCAL)
    for config in (local, configured(home, workspace, provider="ollama", model="m")):
        provider = create_provider(config, env={}.get)
        assert provider.options.key_service is None
        (notice,) = take_notices(home)
        assert notice.startswith("Gear Fifth did not use saved API keys: ") and reason in notice
    listing = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"data": [{"id": "m1"}]})
    )
    rows = await list_configured_models(local, {}, transport=listing)
    assert [row["model"] for row in rows] == ["m1"] and len(take_notices(home)) == 1
    hosted = configured(home, workspace, provider="openrouter", model="m")
    with pytest.raises(GearFifthError) as caught:
        create_provider(hosted, env={}.get)
    assert caught.value.message.startswith(
        'provider "openrouter" reads its API key from the environment variable '
        "OPENROUTER_API_KEY, which is not set, and the saved keys could not be read: "
    )
    assert reason in caught.value.message and KEY not in caught.value.message
    groq = Server("groq", "Groq", "https://api.groq.com/openai/v1", False, "GROQ_API_KEY")
    with pytest.raises(GearFifthError, match=reason):
        await list_models(groq, {}, transport=listing, home=home)
    provider = create_provider(hosted, env={"OPENROUTER_API_KEY": "made-up-variable"}.get)
    assert (await sent_headers(provider))["authorization"] == "Bearer made-up-variable"


async def test_a_linked_state_folder_without_saved_keys_starts_as_before(places, tmp_path):
    home, workspace = places
    real = tmp_path / "dotfiles"
    (home / ".gearfifth").rename(real)
    (home / ".gearfifth").symlink_to(real)
    provider = create_provider(configured(home, workspace, LOCAL), env={}.get)
    assert provider.options.key_service is None and take_notices(home) == []


async def test_access_changed_outside_a_session_is_said_by_the_next_session(places):
    home, workspace = places
    path = save_key("gw", KEY, home)
    path.chmod(0o644)
    path.parent.chmod(0o755)
    async with ModelServer({}) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        listed = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "gearfifth", "connect", "--list"],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "dumb"},
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert listed.returncode == 0, listed.stderr
        assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
        said = []
        for _ in range(2):
            runtime = await open_runtime(load_config(workspace, home=home), workspace, home=home)
            try:
                said.append([text for text in runtime.warnings if "made it private" in text])
            finally:
                await runtime.close()
    # The command that found the wider access says so itself, once; no later session repeats it.
    shown = [
        line for line in (listed.stdout + listed.stderr).splitlines() if "made it private" in line
    ]
    assert len(shown) == 2 and said == [[], []]
    assert any(f"{path}," in text and "chmod 600" in text for text in shown)
    assert any(f"{path.parent}," in text and "chmod 700" in text for text in shown)
