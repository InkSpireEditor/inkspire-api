# -*- coding: utf-8 -*-
"""The header `summary:` a small model writes from a whole file (api#65): the function,
the save that triggers it, and the route that forces it."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
    EMAIL,
    PASSWORD,
    answer_body,
    chapter_id,
    llm_service,
    make_note,
    make_story,
)

from inkspire_api import ink, llm, summaries
from inkspire_api.settings import get_settings
from inkspire_api.throttle import RateLimiter

PROMPTS = json.loads(
    (Path(__file__).parent / "data" / "prompts.json").read_text(encoding="utf-8")
)["file_summary"]

#: Over `MIN_TRIGGER_CHARS` and under the default prompt budget, so a save asks for a
#: header summary and for no context summary.
BODY = "Jane Doe walks to the mill. " * 100
ANSWER = "Jane Doe walks to the mill."


@pytest.mark.parametrize("case", sorted(PROMPTS))
def test_the_file_summary_prompt_is_rendered_exactly_as_recorded(case: str) -> None:
    recorded = PROMPTS[case]
    context = summaries.assemble_file_summary(recorded["body"], recorded["synopsis"], budget=10_000)
    assert summaries.render_file_summary(context) == recorded["prompt"]


def test_the_synopsis_takes_its_share_of_the_budget() -> None:
    context = summaries.assemble_file_summary("One.\n\nTwo.", "x" * 6, budget=11)
    assert context.body == "One."


@pytest.fixture
def client_and_requests(app, settings, tmp_path: Path, user):
    """A logged-in client with a small model configured, and every request its provider
    received."""
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, text=answer_body(ANSWER))

    built = llm_service(tmp_path, handler, refused_tags=["perso"])
    app.dependency_overrides[llm.get_service] = lambda: built
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(
        update={"llm_small_model": "p/model"}
    )
    with TestClient(app) as client:
        client.post("/auth", json={"username": EMAIL, "password": PASSWORD})
        yield client, requests


def chapter(client: TestClient, data_root: Path, text: str) -> tuple[str, Path]:
    story = make_story(
        data_root, "example-story", title="Example Story", chapters={"first-chapter.ink": text}
    )
    story_document = story / "story.yaml"
    story_document.write_text(
        story_document.read_text(encoding="utf-8") + "synopsis: A mill by a river.\n",
        encoding="utf-8",
    )
    identifier = chapter_id(client, "Example Story", "first-chapter")
    return identifier, story / "chapters" / "first-chapter.ink"


def header(path: Path) -> dict:
    return ink.parse(path.read_text(encoding="utf-8")).metadata


def save(client: TestClient, identifier: str, body: str) -> None:
    response = client.put(f"/api/stories/file/{identifier}/document", json={"body": body})
    assert response.status_code == 200


def test_a_save_past_the_trigger_writes_the_summary_from_the_synopsis_and_the_body(
    client_and_requests, data_root: Path
) -> None:
    client, requests = client_and_requests
    identifier, path = chapter(client, data_root, "Once.")

    save(client, identifier, BODY)

    assert header(path) == {"summary": ANSWER, "summary_chars": len(BODY)}
    assert len(requests) == 1
    sent = requests[0]["messages"][0]["content"]
    assert "A mill by a river." in sent
    assert BODY.strip() in sent
    listed = client.get(f"/api/stories/dir/{story_of(client)}").json()
    assert listed["files"][0]["summary"] == ANSWER


def story_of(client: TestClient) -> str:
    return client.get("/api/stories/tree").json()["dirs"][0]["id"]


def test_a_save_below_the_trigger_calls_no_model(client_and_requests, data_root: Path) -> None:
    client, requests = client_and_requests
    identifier, path = chapter(client, data_root, "Once.")

    save(client, identifier, "Short.")

    assert not requests
    assert header(path) == {}


def test_a_save_replaces_a_summary_written_by_hand(client_and_requests, data_root: Path) -> None:
    client, _requests = client_and_requests
    identifier, path = chapter(
        client, data_root, "===== ink:meta\nsummary: By hand.\n===== ink:body\nOnce.\n"
    )

    save(client, identifier, BODY)

    assert header(path)["summary"] == ANSWER


def test_the_route_summarises_a_short_file_and_replaces_a_summary(
    client_and_requests, data_root: Path
) -> None:
    client, _requests = client_and_requests
    identifier, path = chapter(
        client, data_root, "===== ink:meta\nsummary: By hand.\n===== ink:body\nOnce.\n"
    )

    response = client.post(f"/api/stories/file/{identifier}/summary")

    assert response.json() == {"summary": ANSWER}
    assert header(path)["summary"] == ANSWER
    assert header(path)["summary_chars"] == len(ink.parse(path.read_text("utf-8")).body)


def test_the_route_summarises_a_note(client_and_requests, files_root: Path) -> None:
    client, requests = client_and_requests
    make_note(files_root, "scratch.ink", "Once.")
    identifier = client.get("/api/notes/tree").json()["files"][0]["id"]

    response = client.post(f"/api/notes/file/{identifier}/summary")

    assert response.json() == {"summary": ANSWER}
    assert "Synopsis" not in requests[0]["messages"][0]["content"]


def test_a_refused_tag_is_a_403_and_sends_nothing(client_and_requests, data_root: Path) -> None:
    client, requests = client_and_requests
    identifier, path = chapter(
        client, data_root, "===== ink:meta\ntags: [perso]\n===== ink:body\nOnce.\n"
    )

    response = client.post(f"/api/stories/file/{identifier}/summary")

    assert response.status_code == 403
    assert not requests
    assert "summary" not in header(path)


@pytest.mark.parametrize("body, status", [("", 409), ("Once.", 429)])
def test_the_route_refuses(
    client_and_requests, app, data_root: Path, body: str, status: int
) -> None:
    client, requests = client_and_requests
    identifier, _path = chapter(client, data_root, body)
    app.state.summary_limiter = RateLimiter(limit=1, interval=60)
    app.state.summary_limiter.consume(EMAIL)

    assert client.post(f"/api/stories/file/{identifier}/summary").status_code == status
    assert not requests


def test_the_route_without_a_small_model_is_a_409(logged_in: TestClient, data_root: Path) -> None:
    identifier, _path = chapter(logged_in, data_root, "Once.")

    assert logged_in.post(f"/api/stories/file/{identifier}/summary").status_code == 409


def test_a_body_changed_during_the_call_leaves_the_header_as_it_was(
    app, settings, data_root: Path, tmp_path: Path, user
) -> None:
    path = data_root / "stories" / "example-story" / "chapters" / "first-chapter.ink"

    def handler(_request: httpx.Request) -> httpx.Response:
        path.write_text("Someone else wrote this.", encoding="utf-8")
        return httpx.Response(200, text=answer_body(ANSWER))

    built = llm_service(tmp_path, handler)
    app.dependency_overrides[llm.get_service] = lambda: built
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(
        update={"llm_small_model": "p/model"}
    )
    with TestClient(app) as client:
        client.post("/auth", json={"username": EMAIL, "password": PASSWORD})
        identifier, _path = chapter(client, data_root, "Once.")

        response = client.post(f"/api/stories/file/{identifier}/summary")

    assert response.status_code == 409
    assert header(path) == {}
