"""MCP server over both backends, on real temporary Chroma with deterministic embeddings."""
import asyncio
import json
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from app import create_app
from mcp_server import LocalBackend, RemoteBackend, backend_from_env, build_server


class FlaskTransport:
    """Routes RemoteBackend HTTP calls into a Flask test client."""
    def __init__(self, client, status=None):
        self.client, self.status, self.calls = client, status, []

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.calls.append((method, url, timeout))
        path = url.split("://", 1)[1].split("/", 1)[1]
        response = self.client.open("/" + path, method=method, json=json, headers=headers)
        return Response(self.status or response.status_code, response.get_json())


class Response:
    def __init__(self, status_code, payload):
        self.status_code, self.payload = status_code, payload

    def json(self):
        return self.payload


@pytest.fixture
def remote_client(service):
    application = create_app(service, {"key-a": "alice", "key-b": "bob"})
    application.config["TESTING"] = True
    return application.test_client()


@pytest.fixture(params=["local", "remote"])
def backends(request, service, remote_client):
    """Two backends for different owners sharing one store."""
    if request.param == "local":
        return LocalBackend("alice", service), LocalBackend("bob", service)
    make = lambda key: RemoteBackend("http://127.0.0.1:5000", key, FlaskTransport(remote_client))
    return make("key-a"), make("key-b")


def call(server, name, arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error
    return json.loads(result.content[0].text)


def test_round_trip_remember_recall_correct_forget(backends):
    alice, _ = backends
    server = build_server(alice)
    stored = call(server, "remember", {"text": "I prefer Python", "consent": True, "memory_type": "preference"})
    mid = stored["memory_id"]
    assert stored["status"] == "stored"
    recalled = call(server, "recall", {"query": "Python"})["memories"]
    assert recalled[0]["id"] == mid and recalled[0]["type"] == "preference"
    assert call(server, "correct_memory", {"memory_id": mid, "text": "I prefer Rust", "consent": True})["status"] == "corrected"
    listed = call(server, "list_memories", {})["memories"]
    assert [(m["id"], m["text"], m["version"]) for m in listed] == [(mid, "I prefer Rust", 2)]
    assert call(server, "forget", {"memory_id": mid})["status"] == "deleted"
    assert call(server, "list_memories", {})["memories"] == []


def test_duplicate_is_idempotent(backends):
    alice, _ = backends
    first = alice.remember("I prefer tea", True)
    assert alice.remember("I prefer tea", True) == {"status": "duplicate", "memory_id": first["memory_id"]}


@pytest.mark.parametrize("consent", [False, None, "yes", 1])
def test_consent_required(backends, consent):
    alice, _ = backends
    with pytest.raises(ValueError, match="consent"):
        alice.remember("I prefer tea", consent)
    mid = alice.remember("I prefer tea", True)["memory_id"]
    with pytest.raises(ValueError, match="consent"):
        alice.correct(mid, "I prefer coffee", consent)
    assert [m["text"] for m in alice.list()] == ["I prefer tea"]


@pytest.mark.parametrize("text", ["Call me on +91 98765 43210", "My password is hunter2"])
def test_sensitive_text_refused(backends, text):
    alice, _ = backends
    with pytest.raises(ValueError, match="sensitive"):
        alice.remember(text, True)
    assert alice.list() == []


def test_owner_isolation(backends):
    alice, bob = backends
    mid = alice.remember("I prefer coffee", True)["memory_id"]
    assert bob.list() == [] and bob.recall("coffee") == []
    for operation in (lambda: bob.correct(mid, "I prefer tea", True), lambda: bob.forget(mid)):
        with pytest.raises(LookupError):
            operation()
    assert [m["text"] for m in alice.list()] == ["I prefer coffee"]


def test_unknown_id_and_path_traversal_not_found(backends):
    alice, _ = backends
    alice.remember("I prefer coffee", True)
    for mid in ["missing", "../memories", "x/../../memories"]:
        with pytest.raises(LookupError):
            alice.forget(mid)
    assert len(alice.list()) == 1


def test_tool_errors_are_safe_messages(service):
    server = build_server(LocalBackend("alice", service))
    for name, arguments, message in [
        ("remember", {"text": "I prefer tea", "consent": False}, "consent=true is required"),
        ("forget", {"memory_id": "missing"}, "Memory not found"),
        ("recall", {"query": "tea", "top_k": 50}, "top_k must be 1-20"),
    ]:
        with pytest.raises(ToolError, match=message):
            asyncio.run(server.call_tool(name, arguments))


def test_unexpected_failure_hides_detail():
    class Broken:
        def list(self):
            raise RuntimeError("database at C:/secret/path holds 'I prefer coffee'")
    with pytest.raises(ToolError) as error:
        asyncio.run(build_server(Broken()).call_tool("list_memories", {}))
    assert "secret" not in str(error.value) and "coffee" not in str(error.value)
    assert "Service unavailable" in str(error.value)


def test_remote_bad_key_and_server_errors(remote_client):
    bad = RemoteBackend("http://127.0.0.1:5000", "wrong", FlaskTransport(remote_client))
    with pytest.raises(Exception, match="rejected the API key"):
        bad.list()
    failing = RemoteBackend("https://example.test", "key-a", FlaskTransport(remote_client, status=503))
    with pytest.raises(Exception, match="^Service unavailable$"):
        failing.list()
    limited = RemoteBackend("https://example.test", "key-a", FlaskTransport(remote_client, status=429))
    with pytest.raises(Exception, match="rate limit"):
        limited.list()


def test_remote_unreachable_hides_detail():
    class Down:
        def request(self, *args, **kwargs):
            raise ConnectionError("dns failure for secret-host")
    with pytest.raises(Exception) as error:
        RemoteBackend("https://example.test", "key", Down()).list()
    assert "secret" not in str(error.value) and "unreachable" in str(error.value)


def test_remote_timeout_covers_cold_start(remote_client):
    transport = FlaskTransport(remote_client)
    RemoteBackend("http://localhost:5000", "key-a", transport).list()
    assert transport.calls == [("GET", "http://localhost:5000/memories", 30)]


@pytest.mark.parametrize("url", ["http://example.com", "ftp://example.com", "", "example.com"])
def test_remote_requires_https_except_loopback(url):
    with pytest.raises(ValueError, match="https"):
        RemoteBackend(url, "key")


@pytest.mark.parametrize("env, message", [
    ({}, "RECALLGUARD_MCP_USER"),
    ({"RECALLGUARD_MCP_BACKEND": "local", "RECALLGUARD_MCP_USER": "  "}, "RECALLGUARD_MCP_USER"),
    ({"RECALLGUARD_MCP_BACKEND": "remote", "RECALLGUARD_REMOTE_URL": "https://x.test"}, "RECALLGUARD_API_KEY"),
    ({"RECALLGUARD_MCP_BACKEND": "cloud"}, "local' or 'remote"),
])
def test_backend_config_fails_closed(env, message):
    with pytest.raises(ValueError, match=message):
        backend_from_env(env)


def test_backend_from_env_selects_backend():
    assert isinstance(backend_from_env({"RECALLGUARD_MCP_USER": "alice"}), LocalBackend)
    remote = backend_from_env({"RECALLGUARD_MCP_BACKEND": "remote",
                               "RECALLGUARD_REMOTE_URL": "https://x.test/", "RECALLGUARD_API_KEY": "k"})
    assert isinstance(remote, RemoteBackend) and remote.base_url == "https://x.test"


def test_server_exposes_exactly_five_tools(service):
    tools = {t.name: t for t in asyncio.run(build_server(LocalBackend("alice", service)).list_tools())}
    assert set(tools) == {"remember", "recall", "list_memories", "correct_memory", "forget"}
    assert set(tools["remember"].input_schema["required"]) == {"text", "consent"}
    assert set(tools["correct_memory"].input_schema["required"]) == {"memory_id", "text", "consent"}
    assert tools["recall"].annotations.read_only_hint is True
    assert tools["forget"].annotations.destructive_hint is True
