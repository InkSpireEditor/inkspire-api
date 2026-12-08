# The lorebook: a novel's lore as an RDF graph

`lorebook` is a command-line tool that ships in this repository beside the API: one dependency
set, one `poetry install`, one virtualenv. It reads a story's lorebook from the story repository.
The API imports it as a library to answer the read-only routes below. Generation does not call it
yet.

```
core ontology (Turtle)  +  extension.yaml  ->  Vocabulary
                                  |
YAML entity files  ->  RDF graph (rdflib)  ->  lorebook.ttl (canon)
                                  |                     |
                    generated-SHACL validation   SPARQL + Jinja2
                          (referential           -> Markdown export
                           integrity)               (11-section files)
```

The graph is the canonical source; the Markdown sheets and the HTML viewer are generated from it
and are never edited by hand. Relations (`mentorOf`, `memberOf`, …) are edges that can be queried;
prose is stored beside them as literals, so an export loses nothing.

The vocabulary is declarative and layered. `lorebook/core.ttl` defines the universal terms in the
`core:` namespace, and each lorebook's `extension.yaml` declares only its own classes and fields in
its own namespace. Adding a class or a field is a YAML edit, not a Python one, and the SHACL shapes
are generated from the `rdfs:range` declarations, so authoring and validation cannot disagree.

## The root

The directory holding one lorebook per subdirectory is resolved in this order, first hit wins:
`--root`, then `LOREBOOK_ROOT` in the environment, then `LOREBOOK_ROOT` in `.env` or `.env.local`.
No path is hardcoded: with none of the three set, every command fails. It is the story repository's
`stories/` directory, so it differs per machine and belongs in `.env.local`:

```bash
echo "LOREBOOK_ROOT=~/Documents/novel-data/stories" >> .env.local
```

Two shapes are accepted under the root: a standalone `<root>/<name>/lorebook.yaml`, or a story's
`<root>/<name>/lorebook/lorebook.yaml`. The directory holding the manifest is the lorebook
directory: `data/`, `build/` and `export/` sit beside it.

## Commands

```bash
poetry install -E oxigraph        # optional on-disk triplestore; the CLI does not need it

poetry run lorebook build     -l <name>   # data/*.yaml -> <lorebook>/build/lorebook.ttl
poetry run lorebook validate  -l <name>   # generated-SHACL check; exits 1 on failure
poetry run lorebook export    -l <name>   # graph -> <lorebook>/export/<id>.md
poetry run lorebook view      -l <name>   # graph -> build/lorebook-view.html, and opens it
poetry run lorebook all       -l <name>   # build, validate, export
```

`--lorebook/-l` is chosen automatically only when exactly one lorebook exists. `build/` and
`export/` are generated and ignored by git where they are.

`lorebook query` runs SPARQL with the prefixes already bound. `core:` and `schema:` are shared, so
a query written against them works for any lorebook; `lore:`/`ex:`, whose labels each manifest
configures, belong to one extension.

```bash
poetry run lorebook query "SELECT ?name WHERE { ?c a core:Character ; schema:name ?name }"
poetry run lorebook query --all "SELECT ?name WHERE { ?c a core:Character ; schema:name ?name }"
poetry run lorebook query --json "SELECT ?c ?b WHERE { ?c lore:hasBloodline ?b }"
```

`--all` merges every lorebook's built graph and fails unless all of them are built. `--json` prints
SPARQL 1.1 Query Results JSON instead of TSV rows.

## The modules

| Path | Role |
|---|---|
| `lorebook/core.ttl` | the shared core ontology |
| `lorebook/layout.py` | root resolution and lorebook discovery |
| `lorebook/ontology.py` | the `Vocabulary`: core, extension and manifest, assembled at runtime |
| `lorebook/authoring.py` | YAML → RDF triples |
| `lorebook/store.py` | load and save the graph as Turtle |
| `lorebook/validation.py` | pySHACL, over shapes generated from the vocabulary |
| `lorebook/export.py` | SPARQL + Jinja2 → Markdown |
| `lorebook/querying.py` | prefix union, prologue, the `--all` merge, JSON results |
| `lorebook/view.py` | graph → a self-contained interactive HTML page |
| `lorebook/vendor/` | the pinned force-graph build the page inlines |

`scripts/filter_lorebook.py` is not part of this pipeline: it strips a `.lorebook` export from
another tool down to text and display names.

## Served by the API

`GET /api/stories/dir/{id}/lore/graph` and `/lore/entity/{local}` ([`routes.md`](routes.md)).
`GET /api/stories/dir/{id}` carries a `lorebook` boolean, true when `lorebook/lorebook.yaml` is
there, so a client knows whether to offer the view.

The graph answers `{nodes, links}`. A node carries its most specific class as `type`, which is what
a legend colours and filters by, along with `types`, `attrs` and `degree`. It carries no prose: the
sections are too long for a tooltip, which is why an entity can be asked for on its own. That route
answers what the Markdown sheet is rendered from: scalars, nicknames, relations resolved to labels,
and the prose sections in template order.

**Nothing is written.** The graph is built in memory from `lorebook/data/*.yaml` on each cache miss,
so `build/lorebook.ttl` is not read and no `build/` or `export/` appears because someone opened the
view. What the browser shows follows the authored YAML, not whatever `lorebook build` last wrote.
SHACL does not run here: `lorebook validate` is the authoring check.

Each build is held per story against the modification times of the files it was built from, so a
character edited in a text editor shows on the next request and an unchanged lorebook is not
rebuilt. A story with no `lorebook/lorebook.yaml` answers 404; one whose lorebook cannot be read,
such as an entity typed with a class the vocabulary does not declare, answers 422 with the reason.
