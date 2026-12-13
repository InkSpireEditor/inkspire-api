# Provenance: who wrote each character

Every character of a chapter carries one of three states — written by hand, written by a model,
or written by a model and then corrected by hand. This document describes how that is stored,
how it reaches a client, and what happens when a file is edited outside the editor.
`ink_format.md` in this same folder describes the file it lives in; `prompt.md` describes what
is asked of a model and why marking a character's provenance stays the editor's job rather than
moving to wherever a generation is assembled.

## Three kinds, one of them never stored

| Kind | Meaning |
|---|---|
| `user` | the writer typed it. **The default, and never stored** — absence means this |
| `gen` | a model wrote it |
| `fix` | a model wrote it and the writer has since corrected it |

Storing only the exceptions is what keeps the record small: a hand-written chapter's
provenance section is one empty entry per paragraph.

## Keyed by paragraph, not by position

The `ink:provenance` section is one entry per paragraph, keyed by a **hash of that paragraph's
own text**, whose value is the runs that are not `user`, as `[start, end, kind]` with offsets
**relative to the paragraph** and `end` exclusive.

```
"47f57caaa4fb330e": [[18, 45, "gen"], [45, 54, "fix"], [54, 75, "gen"]]
"7c2e9a15b3d04f88": []
```

Keying by content rather than by index means inserting, deleting or reordering paragraphs
leaves every other paragraph's record intact. Two identical paragraphs share one entry, which
is accepted: they cannot be told apart, so they cannot hold different runs.

The key is **quoted on the way out and resolved by nothing on the way back**. Every way YAML
resolves a bare scalar is wrong for a hash:

| Written bare | YAML makes it | Consequence |
|---|---|---|
| `1234567890123456` | the integer 1234567890123456 | matches no paragraph. **Roughly one hash in 1845 is all digits** |
| `0012345670123456` | **octal** — the integer 718046013230 | reads back as a *different* hash, so one hash written both ways becomes two entries |
| `yes` | the boolean `True` | unreachable from a hash, but the same mistake |

`render_section` quotes every key, which closes it for any file this writes. The section is
read with a loader that resolves nothing — every scalar comes back as written, and the offsets
are converted explicitly — which is what makes a file edited by hand, or written by a build
before this rule existed, read correctly anyway.

A section that cannot be read at all answers `None`, the same as a file with no section: the
prose is untouched and every paragraph renders plain. An **empty** section is a different
thing, and says the editor has been here and this prose is all the writer's.

## Two rules the frontend has to match byte for byte

Both sides compute the key, so both must agree on what a paragraph is and what it hashes to.

**The paragraph split.** A run of **two or more line endings** separates paragraphs, where a
line ending is `\n` or `\r\n`. Not two or more `\n`: under CRLF a blank line is `\r\n\r\n`,
whose newlines are not adjacent, so counting consecutive `\n` would never separate anything in
a file written on Windows. A single line ending inside a paragraph is a line break and keeps
the paragraph whole, and so does a blank line holding a space.

**Separators are kept, and there is one more of them than there are paragraphs** — one before
the first and one after the last, either possibly empty — so the body rebuilds byte for byte.
That `n+1` shape is what carries a body's leading blank lines *and* its closing newline
without either landing inside a paragraph's text. **The closing newline must stay out**:
`render` adds one where a section follows the body, and the last paragraph's hash would
otherwise move on the first save.

**The hash.** `blake2b` of the paragraph's text, UTF-8, first 16 hex characters. The same
primitive `derive_id` uses for file ids, and the same length, but its own constant: the two
agree today and answer different questions.

`tests/data/paragraphs.json` is that agreement written down — 15 cases covering the empty
body, a closing newline, long runs of blank lines, CRLF, a mixed separator, leading and
trailing blank lines, a line break inside a paragraph, `---` as prose, non-ASCII text, and two
identical paragraphs. **It is a specification, not a recording**: its expectations were written
by hand and each checked to rebuild its body, and its hashes came from `hashlib` directly
rather than through the module.

The frontend holds a byte-identical copy, because it cannot read a path inside this repository
and neither public repository's CI can clone the private one that holds both. The umbrella
repository's `scripts/check_vectors.py` fails if the two ever differ.

## Stale provenance, and recovering it

A paragraph edited outside the editor no longer hashes to its stored key, and those offsets now
describe prose that is gone.

**Recomputing the hash is not the fix.** It would record the new text while keeping offsets
measured against the old, turning something detectable into a silent wrong answer. In the
example below `gen` would begin five characters early, inside a word the writer typed.

So the paragraph's own earlier text is found in the file's history, diffed forward, and the
runs replayed over the result: characters that survived keep their kind, inserted ones become
`user`, deleted ones contribute nothing.

```mermaid
flowchart TD
    A["hash the body's paragraphs"] --> B{"every hash<br/>already stored?"}
    B -->|yes| OK["answer as it is — no git call at all"]
    B -->|no| C["walk the file's history, newest first"]
    C --> D{"a revision whose<br/>paragraph hashes match<br/>the stale keys?"}
    D -->|no, or past the ceiling| R["reset that paragraph to no runs<br/>neighbours keep theirs"]
    D -->|yes| E["pair each stale key to a current<br/>paragraph by similarity"]
    E --> F["expand the stored runs to one kind<br/>per character of the old text"]
    F --> G["diff old to current, replay,<br/>collapse back to runs"]
    G --> H["answer under the new hash"]
```

Worked example. Stored against `47f57caaa4fb330e`:

```
"The door creaked. The streets glistened like wet glass under the lamplight."   (75 chars)
  user [0,18)   "The door creaked. "        <- default, not stored
  gen  [18,45)  "The streets glistened like "
  fix  [45,54)  "wet glass"
  gen  [54,75)  " under the lamplight."
```

A hand edit inserts `" open"` at offset 16, giving 80 characters hashing to `39f4ef4afdf22890`.
The diff yields `equal [0,16)`, `insert 5`, `equal [16,75)→[21,80)`, so:

```
  gen  [23,50)  "The streets glistened like "
  fix  [50,59)  "wet glass"
  gen  [59,80)  " under the lamplight."
```

Every boundary moved by exactly +5, both kinds survived, and `" open"` is correctly attributed
to the writer.

### Four things that make the recovery safe

**Which paragraph a stale key became is decided by similarity.** Git gives the key's old text,
but paragraphs may have been inserted, deleted or reordered since, so position proves nothing.
Pairing is greedy in the body's own order, each old text usable once, with a floor below which
the paragraph resets instead. `reconcile` is correct for any pair it is handed, so the risk is
not a bad diff but a *wrong pairing*, which would write a confident account of something that
never happened.

**The diff must not treat common characters as junk.** Python's `SequenceMatcher` defaults to
refusing any element filling more than 1% of a sequence of 200 or more as an anchor. In prose
that is the space and half the alphabet, and a paragraph over 200 characters is ordinary — so
the default produces a diff unrelated to the edit on real chapters while passing on every short
fixture. `autojunk=False` is not optional.

**The walk is bounded by revisions, not by a clock.** A local git read does not hang, so what
has to be limited is the work: a chapter with thousands of commits and one paragraph stale
since the first of them would otherwise make thousands of blob reads inside a single request.
`MAX_RECOVERY_REVISIONS` is the ceiling for a request; `ink maintenance` passes none.

**Notes can only ever reset.** `INKSPIRE_FILES_ROOT` is not a repository, so those files have
no history and no recovery path. The format, the routes and the editor behave identically
across both roots; this one step cannot.

**It never asks a model.** Prompting for "which passages read as machine-written" would
fabricate a record. Provenance is an account of what happened, and one that cannot be
reconstructed is dropped.

## Recovering on read

`GET /file/{id}/document` reconciles before answering, so the writer normally never sees a
drift at all. Four rules make that safe:

1. **Hash first, git only on a miss.** A file whose paragraphs all match costs one hash per
   paragraph and no git call. That is the overwhelmingly common case, so opening a chapter does
   not get slower.
2. **A `GET` writes nothing.** Recovering on read must not modify the story repository —
   opening a chapter would otherwise dirty the working tree and show up in the git panel. The
   reconciled metadata is returned and the file stays stale on disk until the next ordinary
   save persists it.
3. **No lock.** `repository.py`'s git lock (commit, push, pull, stage, unstage, reset) serialises writes; a read-only history
   walk must not take it, or opening a chapter would fail while a push is running.
4. **A failed recovery resets, and says so.** The response's `reconciled` field names what
   happened per paragraph — `revision`, `recovered`, `reset`, `dropped` — so an interface can
   surface it. Nothing displays it today.

## `inkspire ink maintenance`

The command is what persists a recovery without the writer saving. It is one of two passes
(`--provenance`, below; `--summaries` is api#18's own context summary, `docs/prompt.md`'s "A
third prompt" section) a single command runs — naming neither runs both — because both are
the same shape: a `.ink` file carries a section derived from its body, and something has to
regenerate it when the thing it was derived from has moved on. A third pass,
`--file-summaries` (api#65), rewrites every file's header `summary:` and runs only when named,
since it replaces summaries written by hand. `ink reclassify` was this
command's name while there was only the one pass; api#27 broadened it and the name followed.

```
$ inkspire ink maintenance --provenance
stories/example-story/chapters/02.ink
  para 1  080e…6029  ok
  para 2  39f4…2890  STALE  -> recoverable from 07e9299, was 47f5…330e (3 runs)
  para 3  7f39…2f97  ok
1 file checked, 1 stale, 1 recoverable, 0 would reset, 0 resummarised. 1 file written.
```

**It writes by default.** `INKSPIRE_DATA_ROOT` is a git working tree, so a bad rewrite here is
recoverable with `git checkout` before it is ever committed; a note's provenance can only ever
reset regardless of who runs this, so there is nothing a good write would have kept that a bad
one destroys. `--dry-run`/`-n` reports and writes nothing instead, and — for the summary pass
— calls no model either, so the cost of a run is knowable before it is spent. A dry run exits
non-zero if it found anything stale, so it can gate a commit exactly as it always has; a
summary merely being due never affects the exit code, since under the bypass below that is
true of nearly every long chapter, which would make the gate fail on everything.

A row shows the paragraph's **current** hash and names the stale key it was recovered from.
Both are needed: the current hash is how a reader finds the paragraph, and the stale key is
what was in the file. A clean file prints nothing at all, so running this over a whole
repository is quiet unless there is news.

Unlike the route the provenance pass walks the whole history rather than stopping at a
ceiling — it is run by hand, after a miss, and is worth however long that takes. A file
with **no section at all**, one never saved in the editor or made by copying text, has no stored
hash to be stale, so no history is walked: a section is written recording every paragraph as
written by hand (an empty run list each), or as `gen` with `--generated`. The report is one line
for the file, `no provenance section  -> N paragraphs recorded as user`, and a dry run lists it
without failing on it. A file with no paragraph is left alone. A section that cannot be parsed
is reported and left alone: there is no recovery to apply to one nobody can read, and rewriting
it from nothing would discard whatever it was meant to say.

### `--generated`: text a model wrote into the file (api#43)

A model that edits a `.ink` file directly, such as an agent reviewing the prose, leaves its
words recorded as the writer's own, because an edit outside the editor inserts `user`
characters. `inkspire ink maintenance --provenance --generated` records them as `gen`
instead, in the two places the pass chose `user` before:

- the characters an edit inserted into a paragraph that is paired with its earlier text
  (`provenance.reconcile(..., inserted="gen")`). An unchanged stretch of fewer than
  `MIN_KEPT` (8) characters between two changed stretches also takes `gen`, unless the old
  text marked it `gen` or `fix` already: the diff is by character, so `r` of "groaned"
  would otherwise match the `r` of "creaked" and stay `user` in the middle of new text;
- a paragraph with no earlier text to pair with (new, or rewritten past
  `MIN_PAIRING_SIMILARITY`) is one `gen` run over its whole length, where it would reset to
  plain prose.

```
$ inkspire ink maintenance --provenance --generated -n
stories/example-story/chapters/02.ink
  para 2  39f4…2890  STALE  -> recoverable from 07e9299, was 47f5…330e (4 runs, 53 characters generated)
  para 4  7f39…2f97  STALE  -> all generated (16 characters)
```

What it needs:

- **Commit the chapter before the model edits it.** The earlier text is found in git by its
  hash. A paragraph that was saved but not committed has none, so the whole paragraph is
  recorded as `gen`, including words the writer typed. The dry run shows that as
  `-> all generated`.
- **No hand edits between that commit and the run.** Whatever differs from the committed text
  is recorded as `gen`, whoever typed it.
- **The model edits the body only.** The `ink:meta`, `ink:provenance` and
  `ink:context_summary` sections are left as they are.
- **The chapter is not open in the editor** while it is edited from outside, since an
  autosave writes the editor's own copy over the file.
- **A file with no `ink:provenance` section** is recorded as `gen` throughout, since no stored
  hash and no earlier text can say which words were the writer's. Use it for a file a model
  wrote whole.

The flag is refused without `--provenance`. A run without it is unchanged.

**The summary pass bypasses `context_summary.is_due` on purpose.** A manual run resummarises
every file with anything trimmed at all, metric ignored — the forced recompute for a rewrite
inside the dropped region that does not change its size, which the proportional metric cannot
see by construction (`docs/prompt.md`'s own "Not yet built" list used to name this as the
missing piece). `--model`/`-m` defaults to `INKSPIRE_LLM_SMALL_MODEL`, the same model the
background call uses; asking for `--summaries` with neither configured is an error, while a
bare run (both passes, the default) only warns and falls back to provenance alone. A file
needing both a recovered hash and a fresh summary is written once, with both.

`resummarise` (`summaries.py`) is the decision sequence shared between this command and the
background call `documents.py` schedules on every save (api#18): is anything dropped, is a new
call due — skipped here, by the `respect_trigger=False` this command alone passes — ask,
clean. Only the model call and the cleanup are shared; this command reads and writes a `Path`
directly rather than through a `Scanner`, since `Scanner`'s own scan skips a story directory
with no `story.yaml` while this command's own file walk does not.
