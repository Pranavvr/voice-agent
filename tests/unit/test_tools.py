"""Tests for tool dispatch and the domain-locked search tool."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app import tools
from app.config import F1_DOMAINS, TOOLS_CONFIG


def _fake_tavily(results=None, *, exc=None):
    client = MagicMock()
    if exc is not None:
        client.search = AsyncMock(side_effect=exc)
    else:
        client.search = AsyncMock(return_value={"results": results or []})
    return client


# --- dispatch -------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_tool_returns_a_message_instead_of_raising():
    """The old if/elif chain left `result` unbound here and killed the relay."""
    result = await tools.dispatch("definitely_not_a_tool", {}, user_id="u1")
    assert "Unknown tool" in result


@pytest.mark.asyncio
async def test_hallucinated_arguments_are_dropped(monkeypatch):
    client = _fake_tavily([{"title": "T", "content": "C"}])
    monkeypatch.setattr(tools, "_get_tavily", lambda: client)

    await tools.dispatch(
        "f1_search",
        {"query": "monza results", "nonsense": 123},
        user_id="u1",
    )

    assert "nonsense" not in client.search.call_args.kwargs
    assert client.search.call_args.args[0] == "monza results"


@pytest.mark.asyncio
async def test_missing_user_id_is_filled_from_the_session(monkeypatch):
    captured = {}

    async def _fake_history(user_id: str) -> str:
        captured["user_id"] = user_id
        return "history"

    monkeypatch.setitem(tools.TOOL_REGISTRY, "get_user_history", _fake_history)

    await tools.dispatch("get_user_history", {}, user_id="session_user")
    assert captured["user_id"] == "session_user"


@pytest.mark.asyncio
async def test_model_supplied_user_id_is_ignored(monkeypatch):
    """Otherwise "check alice's history" reads another user's conversations."""
    captured = {}

    async def _fake_history(user_id: str) -> str:
        captured["user_id"] = user_id
        return "history"

    monkeypatch.setitem(tools.TOOL_REGISTRY, "get_user_history", _fake_history)

    await tools.dispatch("get_user_history", {"user_id": "alice"}, user_id="session_user")
    assert captured["user_id"] == "session_user"


def test_tool_schemas_do_not_expose_session_params():
    """The model should not be offered a parameter it is not allowed to set."""
    for tool in TOOLS_CONFIG:
        exposed = set(tool["parameters"]["properties"]) | set(
            tool["parameters"].get("required", [])
        )
        assert not exposed & tools.SESSION_PARAMS, tool["name"]


@pytest.mark.asyncio
async def test_tool_failure_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(tools, "_get_tavily", lambda: _fake_tavily(exc=RuntimeError("boom")))

    result = await tools.dispatch("f1_search", {"query": "monza"}, user_id="u1")
    assert "unavailable" in result.lower()


# --- handle_function_calls ------------------------------------------------


def _call(call_id, name="f1_search", arguments='{"query": "monza"}'):
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}


@pytest.fixture
def fake_dispatch(monkeypatch):
    dispatch = AsyncMock(return_value="result")
    monkeypatch.setattr(tools, "dispatch", dispatch)
    return dispatch


@pytest.mark.asyncio
async def test_response_without_calls_produces_no_events(fake_dispatch):
    events = await tools.handle_function_calls(
        [{"type": "message"}], user_id="u1", rounds_used=0
    )
    assert events == []
    fake_dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_several_calls_get_one_follow_up_response(fake_dispatch):
    """One response.create per call would make the model start several replies."""
    events = await tools.handle_function_calls(
        [_call("c1"), _call("c2")], user_id="u1", rounds_used=0
    )

    outputs = [e["item"]["call_id"] for e in events if e["type"] == "conversation.item.create"]
    assert outputs == ["c1", "c2"]
    assert [e["type"] for e in events].count("response.create") == 1
    assert events[-1] == {"type": "response.create"}


@pytest.mark.asyncio
async def test_malformed_arguments_are_dispatched_as_empty(fake_dispatch):
    await tools.handle_function_calls([_call("c1", arguments="{not json")], user_id="u1", rounds_used=0)
    fake_dispatch.assert_awaited_once_with("f1_search", {}, user_id="u1")


@pytest.mark.asyncio
async def test_calls_past_the_round_limit_are_not_run(fake_dispatch):
    events = await tools.handle_function_calls(
        [_call("c1")], user_id="u1", rounds_used=tools.MAX_TOOL_ROUNDS
    )

    fake_dispatch.assert_not_called()
    # The call still needs an output, or the conversation is left dangling.
    assert events[0]["item"]["output"] == tools.TOOL_LIMIT_MESSAGE
    assert events[-1] == {"type": "response.create", "response": {"tool_choice": "none"}}


# --- f1_search ------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_is_restricted_to_f1_domains(monkeypatch):
    """Tool-level half of the domain lock: nothing off-topic is reachable."""
    client = _fake_tavily([{"title": "T", "content": "C"}])
    monkeypatch.setattr(tools, "_get_tavily", lambda: client)

    await tools.f1_search("mango milkshake recipe")

    assert client.search.call_args.kwargs["include_domains"] == F1_DOMAINS


@pytest.mark.asyncio
async def test_recent_flag_selects_the_news_topic(monkeypatch):
    client = _fake_tavily([{"title": "T", "content": "C"}])
    monkeypatch.setattr(tools, "_get_tavily", lambda: client)

    await tools.f1_search("fp2 results", recent=True)
    assert client.search.call_args.kwargs["topic"] == "news"

    await tools.f1_search("1988 season", recent=False)
    assert client.search.call_args.kwargs["topic"] == "general"


@pytest.mark.asyncio
async def test_empty_results_tell_the_model_not_to_guess(monkeypatch):
    monkeypatch.setattr(tools, "_get_tavily", lambda: _fake_tavily([]))

    result = await tools.f1_search("something with no coverage")
    assert "No results" in result
    assert "guessing" in result


# --- f1_knowledge ---------------------------------------------------------


def _ready(monkeypatch, ready=True):
    monkeypatch.setattr(tools.rag_ingest, "is_ready", lambda: ready)


@pytest.mark.asyncio
async def test_knowledge_says_so_while_the_corpus_is_loading(monkeypatch):
    """Ingestion runs in the background at startup, so early questions can
    arrive before the regulations exist."""
    _ready(monkeypatch, False)

    result = await tools.f1_knowledge("what is the minimum car weight?")
    assert "still loading" in result.lower()


@pytest.mark.asyncio
async def test_knowledge_returns_passages_with_citations(monkeypatch):
    _ready(monkeypatch)

    async def _search(question, *args, **kwargs):
        return [
            {
                "text": "The minimum mass of the car is 768kg.",
                "metadata": {
                    "citation": "2026 F1 Technical Regulations, Issue 8, Article 4.1"
                },
            }
        ]

    monkeypatch.setattr(tools.rag_store, "search", _search)

    result = await tools.f1_knowledge("minimum car weight")
    assert "768kg" in result
    assert "Article 4.1" in result
    assert "Issue 8" in result


@pytest.mark.asyncio
async def test_knowledge_without_matches_tells_the_model_not_to_guess(monkeypatch):
    _ready(monkeypatch)

    async def _search(question, *args, **kwargs):
        return []

    monkeypatch.setattr(tools.rag_store, "search", _search)

    result = await tools.f1_knowledge("the offside rule")
    assert "rather than guessing" in result


@pytest.mark.asyncio
async def test_knowledge_is_reachable_through_dispatch(monkeypatch):
    _ready(monkeypatch)

    async def _search(question, *args, **kwargs):
        return [{"text": "Passage text.", "metadata": {"citation": "Doc, Article 1.1"}}]

    monkeypatch.setattr(tools.rag_store, "search", _search)

    result = await tools.dispatch(
        "f1_knowledge", {"question": "what does article 1.1 say"}, user_id="u1"
    )
    assert "Passage text." in result
