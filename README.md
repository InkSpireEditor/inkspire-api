<p align="center">
  <img src="assets/logo.png" alt="InkSpire Logo" width="200"/>
</p>

# InkSpire API

## ⚠️ WARNING: Under Heavy Development ⚠️

**This project is currently under active and heavy development. It is NOT ready for general use and may contain bugs, incomplete features, or breaking changes. Use at your own risk.**

![Pytest](https://github.com/InkSpireEditor/inkspire-api/actions/workflows/test.yaml/badge.svg)
![Pylint](https://github.com/InkSpireEditor/inkspire-api/actions/workflows/lint.yaml/badge.svg)

The backend for InkSpire, a web editor for writing novels. It serves the
[InkSpire frontend](https://github.com/InkSpireEditor/inkspire-frontend): the stories on disk,
the text a writer saves, and the text a language model generates.

---

## ✨ What it does

- **Serves the stories from a git working tree.** The filesystem decides what exists, so a
  chapter added by `git pull` or by a text editor appears, and one deleted that way stops being
  served. Notes, which are not part of a novel, are kept in a second directory outside the
  repository. See [`docs/filesystem.md`](docs/filesystem.md).
- **Generates text with a language model**, from any of several providers, streamed as it is
  written: continuing past the end of a chapter, filling in at a caret, or rewriting a selected
  passage. A small model can also propose a chapter's title, a completion at the caret and a commit
  message. See [`docs/prompt.md`](docs/prompt.md).
- **Records who wrote each character.** A chapter keeps, beside its prose, which stretches a model
  wrote and which of those the writer has since corrected, and recovers that record from git when
  the file is edited outside the editor. See [`docs/provenance.md`](docs/provenance.md).
- **Commits, pushes and pulls the story repository**, and answers the words committed per day.
- **Authenticates with JWTs in cookies**, rotating a refresh token, with accounts made from the
  shell rather than by registration.
- **Ships two more commands**, `lorebook` and `timeline`, which read a story's knowledge graph and
  its events from the same repository. The API serves both read-only. See
  [`docs/lorebook.md`](docs/lorebook.md) and [`docs/timeline.md`](docs/timeline.md).

---

## 🧠 Built with

- [FastAPI](https://fastapi.tiangolo.com/) on [Python](https://www.python.org/) 3.12 or later
- [SQLAlchemy](https://www.sqlalchemy.org/) and [Alembic](https://alembic.sqlalchemy.org/), over SQLite
- [GitPython](https://gitpython.readthedocs.io/) for the story repository
- [rdflib](https://rdflib.readthedocs.io/) and [pySHACL](https://github.com/RDFLib/pySHACL) for the lorebook graph
- [Typer](https://typer.tiangolo.com/) for the `inkspire`, `lorebook` and `timeline` commands
- [Poetry](https://python-poetry.org/) for dependencies

---

## 🚀 Getting started

```bash
poetry install

# A signing secret is required and has no default.
echo "INKSPIRE_JWT_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))')" >> .env.local
# The story repository, a git working tree of its own.
echo "INKSPIRE_DATA_ROOT=~/Documents/novel-data" >> .env.local

poetry run alembic upgrade head      # creates the database, var/data_dev.db by default
poetry run inkspire user create you@example.com
poetry run inkspire run              # http://127.0.0.1:8000
poetry run inkspire run --reload --host 0.0.0.0 --port 8001
```

`.env` holds the committed defaults and `.env.local`, which is not committed, overrides them; an
environment variable overrides both. `run` serves one process: the scan of the stories, the model
cache and the rate limiters are held in memory, so several processes would multiply the rate limits.
It refuses to start without a signing secret.

To run the API and the frontend as one container image, see
[`docs/deployment.md`](docs/deployment.md).

### Accounts

There is no registration. Accounts are made and reset from the shell:

```bash
poetry run inkspire user list                                   # the accounts and their open sessions
poetry run inkspire user create jane@example.com                # prints a generated password
poetry run inkspire user create jane@example.com -p '...' -r ROLE_ADMIN
poetry run inkspire user reset-password jane@example.com        # also revokes refresh tokens
poetry run inkspire user reset-password jane@example.com --keep-sessions
```

### Providers

Providers are configured in `config/providers.yaml`, which is not committed because it holds API
keys:

```yaml
local-ollama:
  url: http://127.0.0.1:11434
  key: null
  protocol: ollama

hosted:
  url: https://api.example.com/v1
  key: sk-...
  refused_tags: [perso]
```

The provider's name is the prefix of each of its models: `local-ollama/llama3`. `protocol` is
`openai` by default, for any chat-completions endpoint; use `ollama` for an Ollama instance, whose
chat-completions layer ignores `think`. A file tagged with one of a provider's `refused_tags` is
never sent to it. The generation settings (`INKSPIRE_LLM_*`) are in `.env`, each with a comment.

### Commands

```bash
poetry run inkspire ink check                     # report malformed .ink files
poetry run inkspire ink maintenance -n            # report stale provenance and summaries
poetry run inkspire ink maintenance               # repair them (writes, and may call a model)

poetry run inkspire llm models
poetry run inkspire llm generate -m local-ollama/llama3 < chapter.ink
poetry run inkspire llm generate chapter.ink --cursor 500 --dry-run   # the prompt, not sent
```

`ink check` is described in [`docs/ink_format.md`](docs/ink_format.md), `ink maintenance` in
[`docs/provenance.md`](docs/provenance.md), and `llm generate` in
[`docs/prompt.md`](docs/prompt.md). Each command's `--help` lists its options.

---

## 📖 Docs

One document per subject, under `docs/`:

| | |
|---|---|
| [`filesystem.md`](docs/filesystem.md) | what is on disk: the two roots, the manifests, the ids |
| [`entries.md`](docs/entries.md) | the classes a scan builds: `File`, `Folder` and what each root adds |
| [`ink_format.md`](docs/ink_format.md) | the `.ink` file: its sections, its grammar, and `ink check` |
| [`provenance.md`](docs/provenance.md) | who wrote each character, how that survives a hand edit, and `ink maintenance` |
| [`routes.md`](docs/routes.md) | every route: what it takes, what it answers, how it fails |
| [`prompt.md`](docs/prompt.md) | the prompts: generation, title, completion and commit message |
| [`lorebook.md`](docs/lorebook.md) | the `lorebook` command and the lorebook routes |
| [`timeline.md`](docs/timeline.md) | the `timeline` command and the timeline route |
| [`deployment.md`](docs/deployment.md) | the container image: what is in it, what to mount, what to set |

---

## 🧪 Quality and testing

This project uses **AI-assisted development** for rapid implementation, with human
oversight and validation.

```bash
poetry run pytest                                    # all three suites
poetry run pytest tests/lorebook                     # one of them
poetry run pytest -k "symlink"                       # by name
poetry run pytest --cov inkspire_api --cov lorebook --cov timeline

poetry run pylint --rcfile=.github/workflows/pylintrc inkspire_api lorebook timeline
poetry run ty check
```

`tests/` holds the API's tests, and `tests/lorebook/` and `tests/timeline/` the other two packages'.
Each test builds its own database, story repository and lorebook under a temporary directory, and no
model provider is contacted. Pytest and Pylint run on every push to `main` and on every pull request.

---

## 📜 License

This project is released under the [PolyForm Noncommercial License 1.0.0](LICENSE). Any
noncommercial purpose is permitted, which the licence spells out as including personal
study, hobby projects and use by charities, schools, public research organisations and
government bodies. It grants no licence for commercial use. The `LICENSE` file is the
terms; this paragraph is not.

It is provided *as is*, without warranty.

---

## 💬 Acknowledgments

InkSpire is based on code developed by:

- [Evann Abrial](https://www.linkedin.com/in/evann-abrial-26b446297/)
- [Lola Chalmin](https://www.linkedin.com/in/lola-chalmin-112ab9290/)
- [Roxane Rossetto](https://www.linkedin.com/in/roxane-rossetto-3b9158211/)

---

*© 2025-2027 InkSpire. Built with care, code, and a bit of inkSpiration.*
