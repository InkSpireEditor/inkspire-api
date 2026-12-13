# -*- coding: utf-8 -*-
"""Summarising what a generation's prompt budget last trimmed off a file (api#18).

`trim_to_tail` (`prompt.py`) silently drops whatever does not fit the prompt budget, so a
long chapter generates against its last `INKSPIRE_LLM_PROMPT_BUDGET` characters with no
trace of who was established on its first page. This module computes, in the background
on save, one or two sentences summarising exactly the paragraphs a trim would drop, stores
them in the file's own `ink:context_summary` section (`context_summary.py` has the format
and the trigger metric), and `prompt.py`'s `assemble` renders them back into the prompt --
but only when *that* request's own trim actually cut the prefix
(`PromptContext.summary`'s own docstring has why).

Distinct from two things that might sound similar: `prompt.py`'s `synopsis` field (api#17)
is independent of the trim boundary and renders whatever the budget did; api#15's
retrieval recalls *external* lore the prose evokes without naming. This is neither -- it
is keyed specifically on what one trim just removed from this file's own prose.

Reads `INKSPIRE_LLM_SMALL_MODEL`, the same setting `titles.py`'s proposed-title route
reads -- one knob for every short, non-generation call this server makes, not one per
feature. Unset, nothing here runs at all (`documents.py`'s `_write` never schedules the
background task).

Triggered from `documents.py`'s `_write`, on every save, through `update()` below -- a
`BackgroundTasks.add_task`, so the save itself returns before a summary call starts and a
writer never waits on one. Best-effort: a save landing while a previous summary call for
the same file is still in flight is skipped, not queued, so the summary may sit one save
behind until the next one catches up -- accepted, the same way `repository.reconcile`
elsewhere in this codebase accepts "good enough" over "exactly right."

`update`'s own decision sequence and model call -- is anything dropped, is a new call due,
ask, clean -- is `resummarise`, below, shared with `inkspire ink maintenance`
(`cli.py`, api#27): that command cannot call `update` itself, since `update` resolves a
file by id through a `Scanner`, which skips a story directory with no `story.yaml`, while
the command walks paths `rglob` finds regardless; and `update` is silent by construction,
every no-op and failure a bare `return`, which a command report needs to tell apart.
`resummarise` reads and writes nothing -- a `body` and a stored section's text in,
an `Outcome` out -- so `update` is the only thing here that touches a scanner, and the
command the only thing that touches a path.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Collection

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool

from . import prompt as prompt_lib
from .context_summary import ContextSummary, dropped, is_due, parse_section, render_section
from .deps import CurrentUser, SettingsDep
from .files import NotesDep, ScannerDep
from .fs import StorageError
from .llm import LLMError, LLMService, RefusedProvider, ServiceDep, UnknownModel
from .notes import NotesScanner
from .storage import Scanner

logger = logging.getLogger(__name__)

stories_router = APIRouter(prefix="/stories", tags=["stories"])
notes_router = APIRouter(prefix="/notes", tags=["notes"])

NO_SMALL_MODEL = "No small model is configured."
EMPTY_FILE = "There is nothing to summarise in an empty file."
NOTHING_USABLE = "The model answered nothing usable."
CHANGED = "The file changed while it was being summarised."

SUMMARY_TEMPLATE = "summary.j2"
FILE_SUMMARY_TEMPLATE = "file_summary.j2"

#: Longest a stored summary may be. One or two sentences, not a second copy of the
#: region it describes.
MAX_SUMMARY_CHARS = 1000

#: The character-per-token assumption `docs/prompt.md` already names and accepts for
#: the writer's own budget; used the same way here to turn a token-denominated
#: `INKSPIRE_LLM_SUMMARY_NUM_CTX` into a character budget for `assemble_summary`.
CHARS_PER_TOKEN = 4

#: Tokens reserved out of the summary model's own window for `summary.j2`'s fixed
#: instructions plus margin -- the dropped region's own budget is what remains.
RESERVED_TOKENS = 768

#: The summary call's own answer cap, passed as `complete`'s `max_output_tokens` --
#: `num_predict` on an Ollama provider, `max_tokens` on a chat-completions one.
#: `clean_summary`'s `MAX_SUMMARY_CHARS` is a second, character-denominated brake on
#: the same answer; this one bounds what the provider itself is asked to produce.
SUMMARY_OUTPUT_TOKENS = 400

#: What `resummarise` decided, named so a caller's report does not have to infer it back
#: from which field of `Outcome` is set.
#:
#: UNTRIMMED: nothing is dropped at this budget, so there is nothing to summarise.
#: CURRENT: something is dropped, but `is_due` says the stored summary still covers it
#:          closely enough -- never reached with `respect_trigger=False`.
#: UNUSABLE: the model answered, but `clean_summary` found nothing worth storing.
#: WRITTEN: `outcome.section` holds a fresh section's text, ready to write.
UNTRIMMED, CURRENT, UNUSABLE, WRITTEN = "untrimmed", "current", "unusable", "written"


@dataclasses.dataclass(frozen=True)
class FileOutcome:
    """What one call to `summarise_file` decided. `summary` is the text to write into
    the header, present only for `WRITTEN`."""

    state: str
    summary: str | None = None


@dataclasses.dataclass(frozen=True)
class FileSummaryContext:
    """What `file_summary.j2` can render: the file's prose, and the synopsis of the
    story or folder it is in."""

    body: str
    synopsis: str = ""


@dataclasses.dataclass(frozen=True)
class Outcome:
    """What one call to `resummarise` decided.

    `section` is the rendered `ink:context_summary` text to write, present only for
    `WRITTEN`. `dropped_chars` is reported regardless of `state` -- even `UNTRIMMED`'s
    `0` is informative, and the other three states are exactly what a caller would
    otherwise have to recompute via `dropped()` just to report.
    """

    state: str
    dropped_chars: int
    section: str | None = None


@dataclasses.dataclass(frozen=True)
class SummaryContext:
    """What `summary.j2` can render: the dropped region's own text."""

    dropped: str


def summary_budget(summary_num_ctx: int) -> int:
    """How many characters of a dropped region one summary call can read whole, given
    a small model whose own context window is `summary_num_ctx` tokens.

    `RESERVED_TOKENS` is held back for `summary.j2`'s fixed instructions and the
    answer itself; what remains converts to characters at `CHARS_PER_TOKEN`, floored
    at `0` for a window so small that nothing is left (`settings.py`'s own `ge=1024`
    keeps this from biting in practice, but a caller should not have to trust that).
    """
    return max((summary_num_ctx - RESERVED_TOKENS) * CHARS_PER_TOKEN, 0)


def assemble_summary(text: str, *, budget: int) -> SummaryContext:
    """`text` within `budget` characters, cut at a paragraph boundary.

    `budget` is normally `summary_budget(summary_num_ctx)` -- large enough that a
    realistic chapter's whole dropped region fits, so this is the overflow guard
    rather than the normal path. Where it still does not fit, the head is kept, not
    the tail `prompt_lib.trim_to_tail` keeps for a continuation's own prefix -- the
    same reasoning `titles.py`'s `assemble_title` already uses: what opens a dropped
    region is what establishes the names and facts worth keeping. A region larger
    than `summary_num_ctx` can still lose its middle this way; api#28 is where that
    residual case lives.
    """
    return SummaryContext(dropped=prompt_lib.trim_to_head(text, budget))


def render_summary(context: SummaryContext) -> str:
    """Wraps `context` in the summary instructions sent to the model."""
    return prompt_lib.JINJA.get_template(SUMMARY_TEMPLATE).render(ctx=context)


def assemble_file_summary(body: str, synopsis: str, *, budget: int) -> FileSummaryContext:
    """`body` within what `budget` characters leave once `synopsis` has its share, cut
    at a paragraph boundary with the head kept, as `assemble_summary` keeps it."""
    return FileSummaryContext(
        body=prompt_lib.trim_to_head(body, max(budget - len(synopsis), 0)), synopsis=synopsis
    )


def render_file_summary(context: FileSummaryContext) -> str:
    """Wraps `context` in the instructions for a header summary."""
    return prompt_lib.JINJA.get_template(FILE_SUMMARY_TEMPLATE).render(ctx=context)


def clean_summary(raw: str) -> str:
    """`raw`, a small model's answer, made fit to store.

    Collapses blank lines -- a model asked for "one or two sentences" sometimes
    answers with a paragraph break in the middle of them anyway -- and caps the
    result at `MAX_SUMMARY_CHARS`. `""` for nothing usable, which the caller treats
    as "write nothing": there is no request waiting on this to answer anything.
    """
    collapsed = " ".join(raw.split())
    return collapsed[:MAX_SUMMARY_CHARS]


async def resummarise(
    body: str,
    stored_section: str | None,
    *,
    service: LLMService,
    model: str,
    prompt_budget: int,
    summary_num_ctx: int,
    tags: Collection[str],
    respect_trigger: bool = True,
) -> Outcome:
    """Decides whether `body` needs a fresh `ink:context_summary` at `prompt_budget`
    characters and, where it does, asks for and cleans one.

    `prompt_budget` and `summary_num_ctx` answer two different questions that used to
    be one parameter: `prompt_budget` is the *writer's* budget, which is what decides
    what a generation's own trim would drop (`dropped`, below) -- unrelated to the
    summary model. `summary_num_ctx` is the *small* model's own context window, which
    `summary_budget` turns into how much of that dropped region one call can read
    (api#28 -- the same number, reused as this call's own `num_ctx`, so the budget and
    the window can never disagree).

    `respect_trigger` is `is_due`'s own gate: `True` for `update`, which must not spend
    a call every single save; `False` for `inkspire ink maintenance`, which exists
    specifically to resummarise everything a size-based trigger cannot tell is stale --
    docs/prompt.md's own "hidden manual trigger" entry.

    `tags` are the file's own: a `model` whose provider refuses one of them is not
    called, and `RefusedProvider` is raised instead.

    Reads and writes nothing; a caller with a scanner (`update`) or a path
    (`cli.maintain_one`) does that with the `Outcome` this returns. Raises
    `LLMError`/`UnknownModel`/`RefusedProvider` rather than swallowing them, unlike `update` itself --
    a caller running by hand wants to see a provider failure, not have it logged where
    nothing is watching.
    """
    dropped_text = dropped(body, prompt_budget)
    dropped_chars = len(dropped_text)
    if dropped_chars == 0:
        # Nothing is being trimmed any more. Leaving a stale section in place is
        # harmless -- prompt.assemble never renders a summary once nothing was
        # trimmed -- and resummarising would spend a model call on an answer nobody
        # reads.
        return Outcome(UNTRIMMED, dropped_chars)

    stored = parse_section(stored_section) if stored_section else None
    cleaned = await _ask_if_due(
        dropped_chars,
        stored.dropped_chars if stored is not None else 0,
        lambda budget: render_summary(assemble_summary(dropped_text, budget=budget)),
        service=service,
        model=model,
        summary_num_ctx=summary_num_ctx,
        tags=tags,
        respect_trigger=respect_trigger,
    )
    if cleaned is None:
        return Outcome(CURRENT, dropped_chars)
    if not cleaned:
        return Outcome(UNUSABLE, dropped_chars)

    section = render_section(ContextSummary(text=cleaned, dropped_chars=dropped_chars))
    return Outcome(WRITTEN, dropped_chars, section)


async def _ask_if_due(
    chars: int,
    stored_chars: int,
    render: Callable[[int], str],
    *,
    service: LLMService,
    model: str,
    summary_num_ctx: int,
    tags: Collection[str],
    respect_trigger: bool,
) -> str | None:
    """The part both summaries share: the trigger, the model call and the cleanup.

    `chars` is the length of what is summarised and `stored_chars` the length the stored
    summary was made from. `render` answers the prompt for a character budget. Answers
    `None` when no call is due, `""` when the model answered nothing usable.
    """
    if respect_trigger and not is_due(chars, stored_chars):
        return None
    raw = await service.complete(
        model,
        render(summary_budget(summary_num_ctx)),
        tags=tags,
        options=service.defaults.overlay(think=False, num_ctx=summary_num_ctx),
        max_output_tokens=SUMMARY_OUTPUT_TOKENS,
    )
    return clean_summary(raw)


async def summarise_file(
    body: str,
    synopsis: str,
    stored_chars: int,
    *,
    service: LLMService,
    model: str,
    summary_num_ctx: int,
    tags: Collection[str],
    respect_trigger: bool = True,
) -> FileOutcome:
    """Decides whether `body` needs a fresh header `summary:` (api#65) and, where it
    does, asks for and cleans one.

    `stored_chars` is the header's `summary_chars:`. The trigger is `is_due` applied to
    the whole body's length, so the first summary is made at `MIN_TRIGGER_CHARS`.
    `respect_trigger=False` summarises any body that is not empty.

    Reads and writes nothing, and raises as `resummarise` does.
    """
    if not body.strip():
        return FileOutcome(UNTRIMMED)
    cleaned = await _ask_if_due(
        len(body),
        stored_chars,
        lambda budget: render_file_summary(assemble_file_summary(body, synopsis, budget=budget)),
        service=service,
        model=model,
        summary_num_ctx=summary_num_ctx,
        tags=tags,
        respect_trigger=respect_trigger,
    )
    if cleaned is None:
        return FileOutcome(CURRENT)
    if not cleaned:
        return FileOutcome(UNUSABLE)
    return FileOutcome(WRITTEN, cleaned)


async def update(
    scanner: Scanner | NotesScanner,
    file_id: str,
    *,
    service: LLMService,
    model: str,
    prompt_budget: int,
    summary_num_ctx: int,
    tags: Collection[str],
) -> None:
    """The background task: summarises what a trim of `file_id`'s body at
    `prompt_budget` characters would drop, if a new summary is due, and writes the
    result.

    Scheduled from `documents.py`'s `_write` after every save, and only when `model`
    (`INKSPIRE_LLM_SMALL_MODEL`) is configured. Every failure -- the file
    disappearing under it, the provider being unreachable, the model answering
    nothing usable -- is logged and swallowed rather than raised: this runs after the
    save that triggered it has already answered 200, and nothing here may surface on
    it.
    """
    try:
        document = scanner.read_document(file_id)
    except StorageError:
        logger.exception("could not read %s for a context summary", file_id)
        return

    try:
        outcome = await resummarise(
            document.body,
            document.context_summary,
            service=service,
            model=model,
            prompt_budget=prompt_budget,
            summary_num_ctx=summary_num_ctx,
            tags=tags,
        )
    except (LLMError, UnknownModel, RefusedProvider):
        logger.exception("the context-summary call failed for %s", file_id)
        return

    if outcome.section is None:
        return

    try:
        scanner.write_context_summary(file_id, document.body, outcome.section)
    except StorageError:
        logger.exception("could not write the context summary for %s", file_id)


async def update_file_summary(
    scanner: Scanner | NotesScanner,
    file_id: str,
    *,
    service: LLMService,
    model: str,
    summary_num_ctx: int,
    tags: Collection[str],
) -> None:
    """The background task's second pass (api#65): writes a new header `summary:` where
    one is due. Every failure is logged and swallowed, as `update`'s are."""
    try:
        document = scanner.read_document(file_id)
        synopsis = scanner.synopsis_of(file_id)
    except StorageError:
        logger.exception("could not read %s for a summary", file_id)
        return

    try:
        outcome = await summarise_file(
            document.body,
            synopsis,
            document.summary_chars,
            service=service,
            model=model,
            summary_num_ctx=summary_num_ctx,
            tags=tags,
        )
    except (LLMError, UnknownModel, RefusedProvider):
        logger.exception("the summary call failed for %s", file_id)
        return

    if outcome.summary is None:
        return

    try:
        scanner.write_file_summary(file_id, document.body, outcome.summary, len(document.body))
    except StorageError:
        logger.exception("could not write the summary for %s", file_id)


async def _summarise_now(
    scanner: Scanner | NotesScanner,
    file_id: str,
    *,
    request: Request,
    user: CurrentUser,
    service: ServiceDep,
    settings: SettingsDep,
) -> dict:
    """Shared body of both routes: a new header `summary:` whatever the trigger says,
    written and answered."""
    model = settings.llm_small_model
    if model is None:
        raise HTTPException(status.HTTP_409_CONFLICT, NO_SMALL_MODEL)

    document = scanner.read_document(file_id)
    if not document.body.strip():
        raise HTTPException(status.HTTP_409_CONFLICT, EMPTY_FILE)
    entry = scanner.file(file_id) if isinstance(scanner, Scanner) else scanner.note(file_id)
    try:
        service.check_allowed(model, entry.tags)
    except UnknownModel as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    except RefusedProvider as error:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
    if not request.app.state.summary_limiter.consume(user.email):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    try:
        outcome = await summarise_file(
            document.body,
            scanner.synopsis_of(file_id),
            document.summary_chars,
            service=service,
            model=model,
            summary_num_ctx=settings.llm_summary_num_ctx,
            tags=entry.tags,
            respect_trigger=False,
        )
    except UnknownModel as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    except LLMError as error:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(error)) from error

    if outcome.summary is None:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, NOTHING_USABLE)
    written = await run_in_threadpool(
        scanner.write_file_summary, file_id, document.body, outcome.summary, len(document.body)
    )
    if not written:
        raise HTTPException(status.HTTP_409_CONFLICT, CHANGED)
    return {"summary": outcome.summary}


@stories_router.post("/file/{file_id}/summary")
async def summarise_story_file(
    file_id: str,
    *,
    request: Request,
    user: CurrentUser,
    scanner: ScannerDep,
    service: ServiceDep,
    settings: SettingsDep,
) -> dict:
    """Rewrites a chapter's or a one-shot's header summary from its whole text."""
    return await _summarise_now(
        scanner, file_id, request=request, user=user, service=service, settings=settings
    )


@notes_router.post("/file/{file_id}/summary")
async def summarise_note(
    file_id: str,
    *,
    request: Request,
    user: CurrentUser,
    notes: NotesDep,
    service: ServiceDep,
    settings: SettingsDep,
) -> dict:
    """The same, for a note."""
    return await _summarise_now(
        notes, file_id, request=request, user=user, service=service, settings=settings
    )
