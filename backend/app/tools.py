"""
Tool implementations and dispatch.

Tools are registered in TOOL_REGISTRY and dispatched by name. The registry
replaces an if/elif chain that had no fallback branch, so an unrecognised tool
name used to leave `result` unbound and kill the relay's downstream loop.
"""

import inspect
import json
import logging
import os

from tavily import AsyncTavilyClient

from app import crud
from app.config import F1_DOMAINS
from app.database import AsyncSessionLocal
from app.rag import ingest as rag_ingest
from app.rag import store as rag_store

logger = logging.getLogger(__name__)

# Parameters the relay supplies from the session. The model never chooses them:
# a model-supplied user_id would let anyone read anyone's history just by
# asking for it, so any value the model sends is discarded.
SESSION_PARAMS = frozenset({"user_id"})

# Tool rounds allowed per user turn. Every round costs a model response and
# adds latency; past the cap the model must answer with what it already has.
MAX_TOOL_ROUNDS = int(os.getenv("MAX_TOOL_ROUNDS", "3"))

TOOL_LIMIT_MESSAGE = (
    "Tool limit reached for this turn. Answer now using what you already have, "
    "and say so if that is not enough."
)

_tavily: AsyncTavilyClient | None = None


def _get_tavily() -> AsyncTavilyClient:
    global _tavily
    if _tavily is None:
        _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
    return _tavily


async def get_user_history(user_id: str) -> str:
    """Recent conversation history, used to personalise answers."""
    async with AsyncSessionLocal() as db:
        history = await crud.get_recent_history(db, user_id)

    if not history:
        return "No previous history for this user. Treat them as a new listener."

    formatted = "\n".join(f"{m.role}: {m.content}" for m in history)
    return f"Recent history for {user_id}:\n{formatted}"


async def f1_search(query: str, recent: bool = False) -> str:
    """Search trusted F1 sources.

    `include_domains` is the tool-level half of the domain lock: even if an
    off-topic query reaches this function, there is nothing off-topic to find.
    """
    response = await _get_tavily().search(
        query,
        max_results=3,
        include_domains=F1_DOMAINS,
        topic="news" if recent else "general",
    )

    results = response.get("results", [])
    if not results:
        return (
            f"No results on trusted F1 sources for: {query}. "
            "Say you could not find it rather than guessing."
        )

    return "\n\n".join(f"{r['title']}\n{r['content']}" for r in results)


async def f1_knowledge(question: str) -> str:
    """Retrieve passages from the FIA regulations.

    Returns each passage with its citation, because in a corpus that was
    reissued five times in seven months an uncited rule is not much better than
    a guess -- the useful thing RAG adds here is not that the model "knows" the
    rule but that it can say which issue it is reading.
    """
    if not rag_ingest.is_ready():
        return (
            "The regulations are still loading. Tell the user you cannot check "
            "the rulebook yet and offer to search the web instead."
        )

    passages = await rag_store.search(question)
    if not passages:
        return (
            f"Nothing in the regulations matched: {question}. Say you could not "
            "find it in the rulebook rather than guessing."
        )

    formatted = "\n\n".join(
        f"[{p['metadata'].get('citation', 'FIA regulations')}]\n{p['text']}"
        for p in passages
    )
    return (
        "Regulation passages follow. Quote the substance in plain speech and "
        "name the document and article you used.\n\n" + formatted
    )


TOOL_REGISTRY = {
    "get_user_history": get_user_history,
    "f1_search": f1_search,
    "f1_knowledge": f1_knowledge,
}


async def dispatch(name: str, args: dict, *, user_id: str) -> str:
    """Run a tool by name and always return a string for the model.

    Never raises: a tool failure is reported back to the model as text so the
    conversation can continue, rather than breaking the relay.
    """
    handler = TOOL_REGISTRY.get(name)
    if handler is None:
        logger.warning("Model called unknown tool: %r", name)
        return f"Unknown tool: {name}. Tell the user you cannot do that."

    # Drop hallucinated arguments and any session parameter the model tried to
    # set, then supply the session's own values.
    params = inspect.signature(handler).parameters
    call_args = {
        k: v for k, v in (args or {}).items() if k in params and k not in SESSION_PARAMS
    }
    if "user_id" in params:
        call_args["user_id"] = user_id

    try:
        return await handler(**call_args)
    except TypeError as exc:
        logger.warning("Bad arguments for %s: %s", name, exc)
        return f"Could not run {name}: invalid arguments."
    except Exception:
        logger.exception("Tool %s failed", name)
        return f"{name} is unavailable right now. Tell the user you could not look that up."


async def handle_function_calls(
    output: list[dict], *, user_id: str, rounds_used: int
) -> list[dict]:
    """Answer the function calls in a finished response.

    Returns the events to send back to OpenAI: one `function_call_output` per
    call, then a single `response.create` so the model speaks once however many
    tools it called. Returns nothing if the response made no calls.

    Once `rounds_used` reaches MAX_TOOL_ROUNDS the calls are not run; the model
    is told why and the follow-up response is created with tools disabled.
    """
    calls = [item for item in output if item.get("type") == "function_call"]
    if not calls:
        return []

    over_limit = rounds_used >= MAX_TOOL_ROUNDS
    if over_limit:
        logger.warning("Tool round limit (%d) reached for %s", MAX_TOOL_ROUNDS, user_id)

    events = []
    for item in calls:
        if over_limit:
            result = TOOL_LIMIT_MESSAGE
        else:
            try:
                args = json.loads(item.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            logger.info("Tool called: %s", item.get("name"))
            result = await dispatch(item.get("name", ""), args, user_id=user_id)

        events.append(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": item["call_id"],
                    "output": result,
                },
            }
        )

    follow_up: dict = {"type": "response.create"}
    if over_limit:
        follow_up["response"] = {"tool_choice": "none"}
    events.append(follow_up)
    return events
