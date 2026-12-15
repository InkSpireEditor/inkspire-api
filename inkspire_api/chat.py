# -*- coding: utf-8 -*-
"""Talking about a file with the model (api#60).

`POST /api/<space>/file/{id}/chat` streams the model's answer to the writer's
messages. The first message the model reads is one the server writes: a fixed prompt
about discussing a novel, then the synopsis of the story or the context of the notes
folder, then the file's header summary, each only when there is one
(`templates/chat.j2`). The client never sends it, and the file's body is not part of
it. `GET .../file/{id}/chat/context` answers it, so a client can show what the model
was given.

Nothing is written, and nothing is held: the conversation is the client's, sent whole
with every request. When it is longer than the model's window, the oldest messages are
left out (`trim`) and the first event says how many.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from . import prompt as prompt_lib
from .deps import CurrentUser
from .files import NotesDep, ScannerDep
from .llm import (
    DONE,
    Event,
    MAX_MODEL_LENGTH,
    GenerationOptions,
    LLMError,
    LLMService,
    RefusedProvider,
    ServiceDep,
    UnknownModel,
    sse,
)

CHAT_TEMPLATE = "chat.j2"

#: The longest conversation one request may carry.
MAX_MESSAGES = 200

#: The longest single message, in characters.
MAX_MESSAGE_LENGTH = 20_000

#: Characters in a token, as the estimate for the trim reads it.
CHARS_PER_TOKEN = prompt_lib.CHARS_PER_TOKEN

#: Tokens left free in the window for the model's answer, reasoning included.
ANSWER_TOKENS = 1024

#: What a notes folder's context is called in the opening message, and a story's synopsis.
STORY_LABEL = "Synopsis of the story"
FOLDER_LABEL = "Context shared by the notes in the folder"


@dataclass(frozen=True)
class ChatContext:
    """What `chat.j2` renders."""

    synopsis: str
    synopsis_label: str
    summary: str

    @property
    def parts(self) -> list[str]:
        """The names of the optional parts the opening message holds."""
        return [
            name
            for name, text in (("synopsis", self.synopsis), ("summary", self.summary))
            if text
        ]


def render_opening(context: ChatContext) -> str:
    """The opening `system` message for `context`."""
    return prompt_lib.JINJA.get_template(CHAT_TEMPLATE).render(ctx=context)


class Message(BaseModel):
    """One message of the conversation: the writer's or the model's."""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)


class ChatRequest(BaseModel):
    """A conversation, oldest message first, and this request's own settings.

    `temperature`, `num_ctx` and `think` override the server's own default for this
    request alone, as in `GenerateRequest`. The first message and the last are the
    writer's.
    """

    model: str = Field(max_length=MAX_MODEL_LENGTH)
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    think: bool | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    num_ctx: int | None = Field(default=None, gt=0)

    @field_validator("messages")
    @classmethod
    def _user_first_and_last(cls, messages: list[Message]) -> list[Message]:
        if messages[0].role != "user" or messages[-1].role != "user":
            raise ValueError("The first and the last message must be the writer's.")
        return messages

    def options(self, defaults: GenerationOptions) -> GenerationOptions:
        """`defaults` overlaid with whichever of this request's fields are not `None`."""
        return defaults.overlay(
            temperature=self.temperature, num_ctx=self.num_ctx, think=self.think
        )


def trim(
    opening: str, messages: list[Message], num_ctx: int | None
) -> tuple[list[Message], int]:
    """`messages` without the oldest ones, until the opening message and what is left
    fit in `num_ctx` tokens less `ANSWER_TOKENS`, and how many were left out.

    A user message goes with its answer. The last message is never left out, so a
    request that cannot fit even alone is sent as it is. With no `num_ctx` the
    model's own window is not known and nothing is left out.
    """
    if num_ctx is None:
        return messages, 0
    room = max(num_ctx - ANSWER_TOKENS, 0) * CHARS_PER_TOKEN
    kept = list(messages)
    cost = len(opening) + sum(len(message.content) for message in kept)
    dropped = 0
    while cost > room and len(kept) > 1:
        # The first message is the writer's, and its answer, if there is one, follows.
        # The last message is the writer's too, so it is never what is popped here.
        while len(kept) > 1:
            cost -= len(kept.pop(0).content)
            dropped += 1
            if kept[0].role == "user":
                break
    return kept, dropped


def _opening_for(synopsis: str, label: str, summary: str) -> ChatContext:
    return ChatContext(synopsis=synopsis, synopsis_label=label, summary=summary)


async def _stream_chat(
    context: ChatContext,
    body: ChatRequest,
    request: Request,
    user: CurrentUser,
    service: LLMService,
    *,
    tags: Collection[str],
) -> StreamingResponse:
    """Shared by both spaces: rate-limits, starts the stream, and turns a failure
    before the first event into an ordinary status code, as `llm._stream_generation`
    does.

    Each event is `{"dropped": n}` first, the number of messages left out of the
    request, then `{"thinking": "..."}` for the model's reasoning and `{"delta":
    "..."}` for its answer, `{"error": "..."}` if the provider fails once events have
    been sent, and `[DONE]`.
    """
    if not request.app.state.llm_limiter.consume(user.email):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    options = body.options(service.defaults)
    opening = render_opening(context)
    kept, dropped = trim(opening, body.messages, options.num_ctx)
    messages = [{"role": "system", "content": opening}] + [
        {"role": message.role, "content": message.content} for message in kept
    ]

    events = service.chat(body.model, messages, tags=tags, options=options)
    try:
        first = await anext(events, None)
    except UnknownModel as error:
        await events.aclose()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    except RefusedProvider as error:
        await events.aclose()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
    except LLMError as error:
        await events.aclose()
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(error)) from error

    async def stream() -> AsyncIterator[str]:
        yield sse({"dropped": dropped})
        try:
            if first is not None:
                for line in encode(first):
                    yield line
                async for event in events:
                    for line in encode(event):
                        yield line
        except LLMError as error:
            yield sse({"error": str(error)})
        finally:
            await events.aclose()
        yield DONE

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def encode(event: Event) -> list[str]:
    """`event` as server-sent events: its reasoning, then its text, for a chunk that
    carries both."""
    lines = []
    if event.thinking:
        lines.append(sse({"thinking": event.thinking}))
    if event.content:
        lines.append(sse({"delta": event.content}))
    return lines


stories_router = APIRouter(prefix="/stories", tags=["stories"])
notes_router = APIRouter(prefix="/notes", tags=["notes"])


def _answer(context: ChatContext) -> dict[str, object]:
    return {"message": render_opening(context), "parts": context.parts}


@stories_router.get("/file/{file_id}/chat/context")
async def story_context(file_id: str, scanner: ScannerDep) -> dict[str, object]:
    """The opening message a chat about this chapter or one-shot starts from, and which
    of its optional parts it holds."""
    file = scanner.file(file_id)
    return _answer(_opening_for(scanner.synopsis_of(file_id), STORY_LABEL, file.summary))


@notes_router.get("/file/{file_id}/chat/context")
async def note_context(file_id: str, notes: NotesDep) -> dict[str, object]:
    """The same, for a note."""
    note = notes.note(file_id)
    return _answer(_opening_for(notes.synopsis_of(file_id), FOLDER_LABEL, note.summary))


@stories_router.post("/file/{file_id}/chat")
async def chat_story(
    file_id: str,
    body: ChatRequest,
    *,
    request: Request,
    user: CurrentUser,
    scanner: ScannerDep,
    service: ServiceDep,
) -> StreamingResponse:
    """Streams the model's answer to a conversation about a chapter or a one-shot."""
    file = scanner.file(file_id)
    context = _opening_for(scanner.synopsis_of(file_id), STORY_LABEL, file.summary)
    return await _stream_chat(context, body, request, user, service, tags=file.tags)


@notes_router.post("/file/{file_id}/chat")
async def chat_note(
    file_id: str,
    body: ChatRequest,
    *,
    request: Request,
    user: CurrentUser,
    notes: NotesDep,
    service: ServiceDep,
) -> StreamingResponse:
    """The same, for a note."""
    note = notes.note(file_id)
    context = _opening_for(notes.synopsis_of(file_id), FOLDER_LABEL, note.summary)
    return await _stream_chat(context, body, request, user, service, tags=note.tags)
