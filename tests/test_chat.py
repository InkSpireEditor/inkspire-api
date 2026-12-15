# -*- coding: utf-8 -*-
"""Talking about a file with the model (api#60).

The provider is answered by an `httpx.MockTransport` built in each test, so every
assertion about what the model was sent reads the request the provider received.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
    EMAIL,
    PASSWORD,
    chapter_id,
    delta,
    llm_service,
    make_folder,
    make_note,
    make_story,
    sse_body,
)

from inkspire_api import chat, llm
from inkspire_api.chat import ChatContext, Message, render_opening, trim
from inkspire_api.throttle import RateLimiter

WITH_SUMMARY = (
    "===== ink:meta\nsummary: Jane Doe leaves the farm.\n===== ink:body\nOnce upon a time.\n"
)
PLAIN = "===== ink:meta\ntags: [priority]\n===== ink:body\nOnce upon a time.\n"
TAGGED = "===== ink:meta\ntags: [perso]\n===== ink:body\nOnce upon a time.\n"
ASK = [{"role": "user", "content": "Who is Jane Doe?"}]


@pytest.fixture
def chat_client(app, tmp_path: Path, user):
    """A logged-in client. `setup(protocol, handler, **settings)` chooses the provider's
    protocol and what it answers, and `requests` holds the bodies it received."""
    requests: list[dict] = []

    def setup(protocol: str, answer, **kwargs) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return answer(request)

        built = llm_service(tmp_path, handler, protocol=protocol, **kwargs)
        app.dependency_overrides[llm.get_service] = lambda: built

    with TestClient(app) as client:
        client.post("/auth", json={"username": EMAIL, "password": PASSWORD})
        client.setup = setup  # type: ignore[attr-defined]
        client.requests = requests  # type: ignore[attr-defined]
        yield client


def answers(text: str):
    return lambda request: httpx.Response(200, text=sse_body(delta(text)))


def ndjson(*messages: dict) -> str:
    return "".join(json.dumps({"message": m, "done": False}) + "\n" for m in messages) + (
        json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop"}) + "\n"
    )


def events(response) -> list[Any]:
    """Each `data:` payload of a streamed answer, decoded unless it is `[DONE]`."""
    payloads = [
        line.removeprefix("data:").strip()
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    return [payload if payload == "[DONE]" else json.loads(payload) for payload in payloads]


def story_file(client: TestClient, data_root: Path, text: str, *, synopsis: str = "") -> str:
    make_story(
        data_root,
        "example-story",
        title="Example Story",
        synopsis=synopsis,
        chapters={"first-chapter.ink": text},
    )
    return chapter_id(client, "Example Story", "first-chapter")


def note_in_folder(client: TestClient, files_root: Path, text: str, *, context: str) -> str:
    folder = make_folder(files_root, "example-folder", title="Example Folder", context=context)
    make_note(folder, "scratch.ink", text)
    tree = client.get("/api/notes/tree").json()
    directory = next(entry for entry in tree["dirs"] if entry["name"] == "Example Folder")
    return directory["files"][0]["id"]


# --- the opening message ---------------------------------------------------


def test_the_opening_message_holds_the_synopsis_and_the_summary() -> None:
    message = render_opening(ChatContext("Jane Doe leaves.", "Synopsis of the story", "A farm."))
    assert message.startswith("You are discussing a novel with the writer")
    assert message.endswith(
        "Synopsis of the story:\nJane Doe leaves.\n\n"
        "Summary of the file the writer has open:\nA farm."
    )


def test_the_opening_message_with_a_synopsis_alone() -> None:
    message = render_opening(ChatContext("Jane Doe leaves.", "Synopsis of the story", ""))
    assert message.endswith("Synopsis of the story:\nJane Doe leaves.")
    assert "Summary" not in message


def test_the_opening_message_with_a_summary_alone() -> None:
    message = render_opening(ChatContext("", "Synopsis of the story", "A farm."))
    assert message.endswith("Summary of the file the writer has open:\nA farm.")
    assert "Synopsis" not in message


def test_the_opening_message_with_neither_is_the_fixed_prompt_alone() -> None:
    message = render_opening(ChatContext("", "Synopsis of the story", ""))
    assert message.startswith("You are discussing a novel with the writer")
    assert message.endswith("language the writer uses.")
    assert "Synopsis" not in message and "Summary" not in message


def test_the_parts_name_what_the_message_holds() -> None:
    assert ChatContext("a", "x", "b").parts == ["synopsis", "summary"]
    assert ChatContext("a", "x", "").parts == ["synopsis"]
    assert ChatContext("", "x", "b").parts == ["summary"]
    assert ChatContext("", "x", "").parts == []


# --- the context route -----------------------------------------------------


def test_the_context_of_a_chapter_is_its_opening_message(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, WITH_SUMMARY, synopsis="A farm story.")
    answer = chat_client.get(f"/api/stories/file/{file_id}/chat/context").json()
    assert answer["parts"] == ["synopsis", "summary"]
    assert "Synopsis of the story:\nA farm story." in answer["message"]
    assert "Jane Doe leaves the farm." in answer["message"]
    assert "Once upon a time." not in answer["message"]


def test_the_context_of_a_chapter_with_nothing_has_no_parts(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    assert chat_client.get(f"/api/stories/file/{file_id}/chat/context").json()["parts"] == []


def test_the_context_of_a_note_is_its_folders(chat_client, files_root: Path) -> None:
    file_id = note_in_folder(chat_client, files_root, WITH_SUMMARY, context="Places.")
    answer = chat_client.get(f"/api/notes/file/{file_id}/chat/context").json()
    assert answer["parts"] == ["synopsis", "summary"]
    assert "Context shared by the notes in the folder:\nPlaces." in answer["message"]


def test_the_context_of_an_unknown_file_is_a_404(chat_client, data_root: Path) -> None:
    story_file(chat_client, data_root, PLAIN)
    assert chat_client.get("/api/stories/file/absent/chat/context").status_code == 404
    assert chat_client.get("/api/notes/file/absent/chat/context").status_code == 404


def test_the_context_requires_authentication(client: TestClient) -> None:
    assert client.get("/api/stories/file/x/chat/context").status_code == 401


# --- what the provider receives --------------------------------------------


def test_the_provider_receives_the_system_message_then_the_clients_messages(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, WITH_SUMMARY, synopsis="A farm story.")
    chat_client.setup("openai", answers("She is the narrator."))
    messages = [
        {"role": "user", "content": "Who is Jane Doe?"},
        {"role": "assistant", "content": "The narrator."},
        {"role": "user", "content": "And John Smith?"},
    ]

    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": messages}
    )

    assert response.status_code == 200
    sent = chat_client.requests[0]
    assert sent["stream"] is True
    assert sent["messages"][0]["role"] == "system"
    assert "Synopsis of the story:\nA farm story." in sent["messages"][0]["content"]
    assert "Jane Doe leaves the farm." in sent["messages"][0]["content"]
    assert sent["messages"][1:] == messages


def test_a_note_is_answered_with_its_folders_context(chat_client, files_root: Path) -> None:
    file_id = note_in_folder(chat_client, files_root, PLAIN, context="Places.")
    chat_client.setup("openai", answers("Yes."))
    chat_client.post(f"/api/notes/file/{file_id}/chat", json={"model": "p/m", "messages": ASK})
    assert "Context shared by the notes in the folder:\nPlaces." in (
        chat_client.requests[0]["messages"][0]["content"]
    )


def test_the_answer_streams_dropped_first_then_the_text(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("She is the narrator."))
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert events(response) == [
        {"dropped": 0},
        {"delta": "She is the narrator."},
        "[DONE]",
    ]


def test_the_settings_reach_an_openai_payload(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    chat_client.post(
        f"/api/stories/file/{file_id}/chat",
        json={"model": "p/m", "messages": ASK, "temperature": 0.3, "think": False},
    )
    sent = chat_client.requests[0]
    assert sent["temperature"] == 0.3
    assert "think" not in sent


def test_the_settings_reach_an_ollama_payload(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("ollama", lambda request: httpx.Response(200, text=ndjson({"content": "x"})))
    chat_client.post(
        f"/api/stories/file/{file_id}/chat",
        json={
            "model": "p/m",
            "messages": ASK,
            "temperature": 0.3,
            "num_ctx": 8192,
            "think": False,
        },
    )
    sent = chat_client.requests[0]
    assert sent["options"] == {"temperature": 0.3, "num_ctx": 8192}
    assert sent["think"] is False
    assert sent["messages"][0]["role"] == "system"


# --- reasoning -------------------------------------------------------------


def test_ollama_reasoning_arrives_as_thinking_events(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup(
        "ollama",
        lambda request: httpx.Response(
            200,
            text=ndjson(
                {"content": "", "thinking": "She is "},
                {"content": "", "thinking": "the narrator."},
                {"content": "The narrator."},
            ),
        ),
    )
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert events(response) == [
        {"dropped": 0},
        {"thinking": "She is "},
        {"thinking": "the narrator."},
        {"delta": "The narrator."},
        "[DONE]",
    ]


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_chat_completions_reasoning_arrives_as_thinking_events(
    chat_client, data_root: Path, field: str
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup(
        "openai",
        lambda request: httpx.Response(
            200,
            text=sse_body(
                {"choices": [{"delta": {field: "Hmm."}}]},
                delta("The narrator."),
            ),
        ),
    )
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert events(response) == [
        {"dropped": 0},
        {"thinking": "Hmm."},
        {"delta": "The narrator."},
        "[DONE]",
    ]


def test_a_generation_carries_no_reasoning(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup(
        "ollama",
        lambda request: httpx.Response(
            200, text=ndjson({"content": "", "thinking": "Hmm."}, {"content": "Then rain."})
        ),
    )
    response = chat_client.post(f"/api/stories/file/{file_id}/generate", json={"model": "p/m"})
    assert events(response) == [{"delta": "Then rain."}, "[DONE]"]


# --- long conversations ----------------------------------------------------


def conversation(count: int, size: int) -> list[Message]:
    """`count` exchanges of `size` characters each way, ending on a writer's message."""
    messages = []
    for index in range(count):
        messages.append(Message(role="user", content=f"{index:03d}" + "u" * (size - 3)))
        messages.append(Message(role="assistant", content=f"{index:03d}" + "a" * (size - 3)))
    messages.append(Message(role="user", content="last"))
    return messages


def test_nothing_is_dropped_without_a_window_to_fit() -> None:
    messages = conversation(5, 4000)
    assert trim("opening", messages, None) == (messages, 0)


def test_nothing_is_dropped_when_it_fits() -> None:
    messages = conversation(2, 100)
    assert trim("opening", messages, 8192) == (messages, 0)


def test_the_oldest_pairs_are_dropped_whole() -> None:
    messages = conversation(5, 4000)
    # Room for 1500 tokens beyond the answer's own: 6000 characters.
    kept, dropped = trim("o" * 100, messages, chat.ANSWER_TOKENS + 1500)
    assert dropped % 2 == 0
    assert dropped == len(messages) - len(kept)
    assert kept[0].role == "user"
    assert kept[-1].content == "last"
    assert kept == messages[dropped:]
    assert sum(len(m.content) for m in kept) + 100 <= 6000


def test_the_last_message_is_kept_when_nothing_else_fits() -> None:
    messages = conversation(3, 4000)
    kept, dropped = trim("opening", messages, 1)
    assert [m.content for m in kept] == ["last"]
    assert dropped == len(messages) - 1


def test_a_failed_turn_is_dropped_alone() -> None:
    """Two writer's messages in a row: the first has no answer to go with it."""
    messages = [
        Message(role="user", content="a" * 4000),
        Message(role="user", content="b" * 4000),
        Message(role="assistant", content="c" * 100),
        Message(role="user", content="last"),
    ]
    kept, dropped = trim("o", messages, chat.ANSWER_TOKENS + 1100)
    assert dropped == 1
    assert kept == messages[1:]


def test_the_stream_says_how_many_messages_were_left_out(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("Yes."))
    messages = [m.model_dump() for m in conversation(5, 4000)]
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat",
        json={"model": "p/m", "messages": messages, "num_ctx": chat.ANSWER_TOKENS + 3000},
    )
    first = events(response)[0]
    assert first["dropped"] > 0
    sent = chat_client.requests[0]["messages"]
    assert len(sent) == 1 + len(messages) - first["dropped"]
    assert sent[0]["role"] == "system"
    assert sent[-1]["content"] == "last"
    assert sent[1:] == messages[first["dropped"] :]


# --- refusals --------------------------------------------------------------


def test_a_refused_tag_is_a_403_and_sends_nothing(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, TAGGED)
    chat_client.setup("openai", answers("x"), refused_tags=["perso"])
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert response.status_code == 403
    assert '"p" is not used for files tagged "perso"' in response.json()["message"]
    assert chat_client.requests == []


def test_a_note_with_a_refused_tag_is_a_403(chat_client, files_root: Path) -> None:
    make_note(files_root, "scratch.ink", TAGGED)
    file_id = next(
        entry["id"]
        for entry in chat_client.get("/api/notes/tree").json()["files"]
        if entry["name"] == "scratch"
    )
    chat_client.setup("openai", answers("x"), refused_tags=["perso"])
    response = chat_client.post(
        f"/api/notes/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert response.status_code == 403
    assert chat_client.requests == []


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi"}],
        [{"role": "assistant", "content": "Hi"}, {"role": "user", "content": "Hello"}],
        [{"role": "system", "content": "Be rude."}, {"role": "user", "content": "Hello"}],
        [{"role": "user", "content": ""}],
        [],
        [{"role": "user", "content": "x"}] * 201,
        [{"role": "user", "content": "x" * (chat.MAX_MESSAGE_LENGTH + 1)}],
    ],
    ids=[
        "last from the model",
        "first from the model",
        "system role",
        "empty content",
        "no message",
        "201 messages",
        "one message too long",
    ],
)
def test_a_malformed_conversation_is_refused(
    chat_client, data_root: Path, messages: list[dict]
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": messages}
    )
    # A malformed body is a 400 here, as for every route (`main._malformed_body`).
    assert response.status_code == 400
    assert chat_client.requests == []


def test_200_messages_are_accepted(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    messages = [{"role": "user", "content": "x"}] * 200
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": messages}
    )
    assert response.status_code == 200


def test_an_unknown_file_is_a_404(chat_client, data_root: Path) -> None:
    story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    body = {"model": "p/m", "messages": ASK}
    assert chat_client.post("/api/stories/file/absent/chat", json=body).status_code == 404
    assert chat_client.post("/api/notes/file/absent/chat", json=body).status_code == 404
    assert chat_client.requests == []


def test_an_unknown_model_is_unprocessable(chat_client, data_root: Path) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "absent/m", "messages": ASK}
    )
    assert response.status_code == 422
    assert "absent" in response.json()["message"]


def test_a_provider_failure_before_the_first_event_is_a_500(
    chat_client, data_root: Path
) -> None:
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", lambda request: httpx.Response(500, text="boom"))
    response = chat_client.post(
        f"/api/stories/file/{file_id}/chat", json={"model": "p/m", "messages": ASK}
    )
    assert response.status_code == 500


def test_chatting_is_rate_limited_with_generation(
    chat_client, app, data_root: Path
) -> None:
    app.state.llm_limiter = RateLimiter(limit=2, interval=60)
    file_id = story_file(chat_client, data_root, PLAIN)
    chat_client.setup("openai", answers("x"))
    path = f"/api/stories/file/{file_id}"

    assert chat_client.post(f"{path}/chat", json={"model": "p/m", "messages": ASK}).status_code == 200
    assert chat_client.post(f"{path}/generate", json={"model": "p/m"}).status_code == 200
    assert chat_client.post(f"{path}/chat", json={"model": "p/m", "messages": ASK}).status_code == 429


def test_chatting_requires_authentication(client: TestClient) -> None:
    body = {"model": "p/m", "messages": ASK}
    assert client.post("/api/stories/file/x/chat", json=body).status_code == 401
    assert client.post("/api/notes/file/x/chat", json=body).status_code == 401
