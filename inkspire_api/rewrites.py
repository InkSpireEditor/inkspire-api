# -*- coding: utf-8 -*-
"""The rewrites of a `.ink` file that both roots make: its header, and what a summary
writes into it in the background.

Each reads the file, changes it and writes it back under one lock, the one a save also
takes, so none of them can overwrite a save that lands in between.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from . import ink
from .entries import File
from .fs import HeldScan, NotFound, write_atomically


class Rewrites:
    """What `Scanner` and `NotesScanner` share for rewriting one file.

    A scanner sets `_write_lock` and `_held`, and answers `_entry`, `_text`, `path` and
    `invalidate`.
    """

    _write_lock: threading.Lock
    _held: HeldScan

    def _entry(self, file_id: str) -> File:
        """The file with that id, or `NotFound`."""
        raise NotImplementedError

    def _text(self, relpath: PurePosixPath) -> str:
        """A file's text as it is on disk, header and all."""
        raise NotImplementedError

    def path(self, relpath: PurePosixPath) -> Path:
        """The absolute path of something under this root."""
        raise NotImplementedError

    def invalidate(self) -> None:
        """Drops the held scan, after a change this process made."""
        raise NotImplementedError

    def _write_header(self, relpath: PurePosixPath, fields: dict[str, str | list[str]]) -> None:
        """Applies `fields` to a file's header, leaving its prose as it is."""
        with self._write_lock:
            text = ink.with_header(ink.parse(self._text(relpath)), relpath.stem, fields)
            if text is not None:
                write_atomically(self.path(relpath), text)

    def write_context_summary(self, file_id: str, expected_body: str, section: str) -> bool:
        """Writes a summary of what a generation's prompt budget last trimmed (api#18),
        answering whether it actually did.

        Deliberately **not** written atomically with the body the way provenance is
        (§7.1): a stale summary is just a worse summary, not corruption of a correctness
        record, so it may be written on its own, in the background, after the save that
        triggered it has already returned. `expected_body` is what the summary was
        computed against; a mismatch -- the writer saved again while the model was
        still answering -- answers `False` and writes nothing, since this summary
        describes text that has already moved and the next save's own task catches up.
        """
        return self._write_if_unchanged(
            file_id,
            expected_body,
            lambda document, _stem: ink.render_with(
                document, document.body, ink.SECTION_CONTEXT_SUMMARY, section
            ),
        )

    def write_file_summary(
        self, file_id: str, expected_body: str, summary: str, chars: int
    ) -> bool:
        """Writes a generated `summary:` into a file's header (api#65), with the body's
        length as `summary_chars:`, answering whether it did. It writes nothing when the
        body is no longer `expected_body`.

        The held scan is dropped, since it carries each file's summary.
        """
        fields = {"summary": summary, "summary_chars": chars}
        written = self._write_if_unchanged(
            file_id,
            expected_body,
            lambda document, stem: ink.with_header(document, stem, fields),
        )
        if written:
            self.invalidate()
        return written

    def _write_if_unchanged(
        self,
        file_id: str,
        expected_body: str,
        render: Callable[[ink.Document, str], str | None],
    ) -> bool:
        """Rewrites a file as `render` answers, unless its body is no longer
        `expected_body`. A `render` answering `None` has nothing to change."""
        with self._write_lock:
            file = self._entry(file_id)
            path = self.path(file.relpath)
            if not path.is_file():
                raise NotFound(f'"{file.relpath}" is no longer on disk.')

            document = ink.parse(self._text(file.relpath))
            if document.body != expected_body:
                return False
            text = render(document, file.relpath.stem)
            if text is not None:
                write_atomically(path, text)
                self._held.restamp()
            return True
