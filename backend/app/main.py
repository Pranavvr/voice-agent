import asyncio
import json
import logging
import os
import re
from collections import deque
from contextlib import asynccontextmanager, suppress

import websockets
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app import auth, crud, tools
from app.config import REFUSAL_INSTRUCTIONS, SYSTEM_PROMPT, TOOLS_CONFIG
from app.database import AsyncSessionLocal, Base, engine
from app.guard import is_in_scope
from app.rag import ingest as rag_ingest
from app.rag import store as rag_store

load_dotenv(dotenv_path="../.env")  # Load the .env from the root folder

logger = logging.getLogger(__name__)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
WS_URL = "wss://api.openai.com/v1/realtime?model=gpt-realtime"

# Turns held in memory per connection to give the scope classifier context.
CONTEXT_WINDOW = 8

# Letters (any script), spaces, and name punctuation; see create_session.
_NAME_CHARS = re.compile(r"[^\w\s'.-]|[\d_]")


# --- FASTAPI LIFECYCLE ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Build the regulation corpus in the background. Doing it inline would hold
    # startup for a minute or two while ~1,600 chunks are embedded, which is
    # long enough for the ECS health check to kill the task. /health reports
    # corpus readiness separately, and f1_knowledge says so if asked early.
    ingestion = asyncio.create_task(rag_ingest.ingest_in_background())

    yield

    ingestion.cancel()
    await asyncio.gather(ingestion, return_exceptions=True)
    await engine.dispose()


app = FastAPI(title="F1 Voice Agent Backend", lifespan=lifespan)

# Deployed, the ALB serves the frontend and /api on one origin, so CORS only
# matters locally, where Vite (:5173) or Compose nginx (:80) calls :8000.
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://localhost"
    ).split(","),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.get("/health")
async def health_check():
    """Liveness. Always ok once serving; corpus state is reported separately so
    a slow ingestion does not fail the ECS health check."""
    return {
        "status": "ok",
        "regulations_loaded": rag_ingest.is_ready(),
        "regulation_chunks": rag_store.count(),
    }


@app.get("/api/config")
async def public_config():
    """What the browser needs to know before starting a session."""
    return {
        "passcode_required": bool(auth.DEMO_PASSCODE),
        "max_session_seconds": auth.MAX_SESSION_SECONDS,
    }


class SessionRequest(BaseModel):
    name: str = ""
    passcode: str = ""
    # A previous token; a valid one keeps the visitor's user id and history.
    token: str | None = None


@app.post("/api/session")
async def create_session(body: SessionRequest):
    if not auth.passcode_ok(body.passcode):
        raise HTTPException(status_code=401, detail="Wrong passcode")

    # The name is interpolated into the session instructions, so it is reduced
    # to something that reads as a name and cannot carry a prompt.
    name = " ".join(_NAME_CHARS.sub("", body.name).split())[:40] or "Guest"
    previous = auth.verify_token(body.token)
    user_id = previous["uid"] if previous else auth.new_user_id()
    return {"token": auth.issue_token(user_id, name), "name": name}


# --- THE WEBSOCKET RELAY ---
_active_sessions = 0


# The only events a browser may send upstream. Forwarding everything let any
# client send its own response.create or session.update -- answering without
# the gate, or rewriting the instructions -- so the domain lock only bound
# clients that chose to cooperate.
CLIENT_EVENTS = frozenset({"input_audio_buffer.append"})


def _client_event_allowed(data: str) -> bool:
    try:
        etype = json.loads(data).get("type")
    except (ValueError, AttributeError):
        etype = None
    if etype in CLIENT_EVENTS:
        return True
    logger.warning("Dropped client event %r", etype)
    return False


async def _reject(client_ws: WebSocket, code: int, message: str):
    """Tell the browser why before closing; close codes alone are opaque."""
    with suppress(Exception):
        await client_ws.send_text(
            json.dumps({"type": "relay.error", "code": code, "message": message})
        )
        await client_ws.close(code=code)


@app.websocket("/ws/chat")
async def websocket_relay(client_ws: WebSocket):
    global _active_sessions
    await client_ws.accept()

    # Identity comes only from a token this server signed. The old user_id
    # query param let anyone read anyone's history.
    claims = auth.verify_token(client_ws.query_params.get("token"))
    if claims is None:
        await _reject(client_ws, 4401, "Session expired or invalid. Start a new one.")
        return
    # No await between the check and the increment, so this cannot race.
    if _active_sessions >= auth.MAX_CONCURRENT_SESSIONS:
        await _reject(client_ws, 4429, "The demo is at capacity. Try again shortly.")
        return

    _active_sessions += 1
    try:
        await _relay(client_ws, claims["uid"], claims["name"])
    finally:
        _active_sessions -= 1
        with suppress(Exception):
            await client_ws.close()


async def _relay(client_ws: WebSocket, user_id: str, user_name: str):
    print("Client connected")

    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}

    current_assistant_transcript = ""
    tool_rounds = 0  # Tool rounds in the current user turn; see MAX_TOOL_ROUNDS.
    recent_turns: deque[tuple[str, str]] = deque(maxlen=CONTEXT_WINDOW)

    print(f"Connection request: {user_name} ({user_id})")

    # Ensure the user exists in the DB so we don't hit Foreign Key errors
    try:
        async with AsyncSessionLocal() as db:
            await crud.get_or_create_user(db, user_id, name=user_name)
            print(f"User {user_id} ({user_name}) verified in DB")
    except Exception as e:
        print(f"User verification failed: {e}")

    try:
        async with websockets.connect(
            WS_URL, additional_headers=headers, ping_interval=None
        ) as openai_ws:
            print("OpenAI connection established")
            instructions = (
                f"{SYSTEM_PROMPT}\nIn this session, you are talking to {user_name}."
            )

            await openai_ws.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "realtime",
                            "instructions": instructions,
                            "output_modalities": ["audio"],
                            "audio": {
                                "input": {
                                    "format": {"type": "audio/pcm", "rate": 24000},
                                    "turn_detection": {
                                        "type": "server_vad",
                                        # The relay decides whether each turn gets
                                        # answered at all -- see handle_user_turn.
                                        # Left at the default, OpenAI would reply
                                        # before any scope policy could run.
                                        "create_response": False,
                                        # interrupt_response stays at its default
                                        # (true): OpenAI cancels the in-flight
                                        # response when the user starts speaking.
                                        # The client separately drops audio it has
                                        # already queued -- see clearScheduledAudio.
                                    },
                                    "transcription": {"model": "whisper-1"},
                                },
                                "output": {
                                    "format": {"type": "audio/pcm", "rate": 24000},
                                    "voice": "alloy",
                                },
                            },
                            "tools": TOOLS_CONFIG,
                            "tool_choice": "auto",
                        },
                    }
                )
            )

            # Opening greeting. Explicit response.create, so it is unaffected by
            # create_response=False above.
            await openai_ws.send(json.dumps({"type": "response.create"}))

            async def handle_user_turn(user_text: str):
                """Persist the turn, then decide whether the model may answer."""
                nonlocal tool_rounds
                if not user_text:
                    return  # Noise or silence; stay quiet rather than replying.

                try:
                    async with AsyncSessionLocal() as db:
                        await crud.save_chat_message(db, user_id, "user", user_text)
                except Exception as db_err:
                    print(f"User DB Save Error: {db_err}")

                # Context excludes the current utterance; it is passed separately.
                context = list(recent_turns)
                recent_turns.append(("user", user_text))
                tool_rounds = 0

                if await is_in_scope(user_text, context):
                    await openai_ws.send(json.dumps({"type": "response.create"}))
                else:
                    logger.info("Out-of-scope utterance refused for %s", user_id)
                    await openai_ws.send(
                        json.dumps(
                            {
                                "type": "response.create",
                                "response": {"instructions": REFUSAL_INSTRUCTIONS},
                            }
                        )
                    )

            async def upstream_loop():
                try:
                    while True:
                        data = await client_ws.receive_text()
                        if _client_event_allowed(data):
                            await openai_ws.send(data)
                except Exception as e:
                    print(f"Upstream closed: {e}")

            async def downstream_loop():
                nonlocal current_assistant_transcript, tool_rounds
                try:
                    while True:
                        message = await openai_ws.recv()
                        event = json.loads(message)
                        etype = event.get("type", "")

                        # Surface OpenAI error events; they are otherwise silent
                        if etype == "error":
                            print(f"OpenAI ERROR event: {json.dumps(event)}")

                        # 1. Log AI Transcript Deltas
                        elif etype == "response.output_audio_transcript.delta":
                            current_assistant_transcript += event.get("delta", "")

                        # 2. Gate and persist the user's turn
                        elif (
                            etype
                            == "conversation.item.input_audio_transcription.completed"
                        ):
                            await handle_user_turn(event.get("transcript", "").strip())

                        elif (
                            etype == "conversation.item.input_audio_transcription.failed"
                        ):
                            # No transcript means nothing to classify. Answer
                            # ungated rather than leaving the user in silence.
                            logger.warning("Input transcription failed; answering ungated")
                            tool_rounds = 0
                            await openai_ws.send(json.dumps({"type": "response.create"}))

                        # 3. Save AI message and run any tool calls
                        elif etype == "response.done":
                            if current_assistant_transcript:
                                recent_turns.append(
                                    ("assistant", current_assistant_transcript)
                                )
                                try:
                                    async with AsyncSessionLocal() as db:
                                        await crud.save_chat_message(
                                            db,
                                            user_id,
                                            "assistant",
                                            current_assistant_transcript,
                                        )
                                except Exception as db_err:
                                    print(f"Assistant DB Save Error: {db_err}")
                                current_assistant_transcript = ""

                            events = await tools.handle_function_calls(
                                event.get("response", {}).get("output", []),
                                user_id=user_id,
                                rounds_used=tool_rounds,
                            )
                            if events:
                                tool_rounds += 1
                            for tool_event in events:
                                await openai_ws.send(json.dumps(tool_event))

                        # Forward to frontend
                        try:
                            await client_ws.send_text(message)
                        except Exception:
                            break
                except Exception as e:
                    print(f"Downstream closed: {e}")

            # Either side ending ends the session. With gather(), a browser that
            # disconnected left downstream_loop blocked on openai_ws.recv(), and
            # the billed Realtime session stayed open until OpenAI timed it out.
            # The finally also covers this handler being cancelled (server
            # shutdown), which asyncio.wait does not propagate to its tasks.
            loops = [
                asyncio.create_task(upstream_loop()),
                asyncio.create_task(downstream_loop()),
            ]
            try:
                done, _ = await asyncio.wait(
                    loops,
                    timeout=auth.MAX_SESSION_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # Neither side ended: the session hit its time cap.
                    logger.info("Session time limit reached for %s", user_id)
                    with suppress(Exception):
                        await client_ws.send_text(
                            json.dumps(
                                {"type": "relay.session_ended", "reason": "time_limit"}
                            )
                        )
            finally:
                for loop in loops:
                    loop.cancel()
                await asyncio.gather(*loops, return_exceptions=True)

    except Exception as e:
        print(f"Relay Error: {e}")
