# The timeline: a story's events, per character

`timeline` is a command-line tool that ships in this repository beside the API. It reads a YAML
timeline and renders it as Typst source. The API imports it as a library to answer one read-only
route.

## Command

`-i` takes any path, so the input can be a story's `timeline.yaml` in the story repository.

```bash
poetry run timeline -i <input.yaml>                 # rendered source to stdout
poetry run timeline -i <input.yaml> -o <output.typ> # or to a file
poetry run timeline -i <input.yaml> -t <template>   # another template
```

`-t` takes the name of a template shipped in `timeline/templates/` (`typst.j2` is the default) or a
path to one on disk. Templates resolve through `importlib.resources`, so the command works from any
directory. `examples/timeline.yaml` is a made-up timeline that uses every field the renderer reads.

## Dates

An event's `date` is always a full date, written any of three ways: `2019-10-03` (which YAML reads
as a date), `"2019-10-03"` and `2019-3-5` (both strings) all become the same `datetime`, because
events are sorted against each other and comparing a date to a datetime raises. A bare `2019` is a
number and `2019-10` is text, so neither is accepted. How much of the date is shown is set per event
by `dateStyle`, a `strftime` format: `"%Y-%m"` for the month, `"%Y"` for the year. Quote it: `%`
cannot start a plain YAML scalar.

## As a library

```python
from timeline import Timeline

Timeline.fromYAML("timeline.yaml").render()  # -> str
Timeline.fromDict(parsed_mapping).render()   # same, when the data is already parsed
```

`render()` lays the timeline out if the caller has not, returns the generated source and writes
nothing. `process()` is idempotent, so calling it first is optional.

## Served by the API

`GET /api/stories/dir/{id}/timeline` ([`routes.md`](routes.md)). `GET /api/stories/dir/{id}`
carries a `timeline` boolean, true when `timeline.yaml` is there.

The route answers what `process()` computed: an `x1/y1/x2/y2` box per event, each character's
events as keys in date order, and the arcs. A client draws those coordinates and lays nothing out
itself, which is also what the Typst render does, so the two draw the same layout. An event's `date`
is already formatted through its own `dateStyle`, so it is a display string; the order of the
`events` array is the order in time.

Nothing is written. The layout is built in memory from `timeline.yaml` and held per story against
the file's modification time. A story with no `timeline.yaml` answers 404; one whose timeline cannot
be read, such as one missing a `positions` entry for a combination of characters or with a date
written as a bare year, answers 422 with the reason.
