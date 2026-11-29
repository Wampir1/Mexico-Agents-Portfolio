# Mexico Agents

Mexico Agents turns recent Mexican economic news into a source-linked editorial briefing. It reads RSS feeds and their original articles, groups eligible reports into events, and drafts a selected story in Mexican Spanish and English.

This portfolio edition keeps the working React interface, FastAPI endpoints, PostgreSQL job state, source parser, and background worker. The local demo supplies synthetic sources and model responses so reviewers can run the same workflow without external accounts.

## Run the local demo

Requirements are Python 3.10 or later and Docker with Compose v2. Run these commands from the repository root.

```sh
python -m demo.init_local
docker compose --profile demo up -d --build --wait
```

Open [the local workspace](http://127.0.0.1:8035/mexico_agents/) and sign in as `editor` with the password you chose. Press **Запустить поиск материалов** to start the search, then **Выбрать и создать статью** on the synthetic result. The workspace displays both drafts and supports formatted copying.

The interface is in Russian. Demo publisher URLs use the reserved `.example` domain. The synthetic source and paired articles can be read in [the demo worker](demo/mexico_worker.py). The demo serves only on the local machine.

```sh
docker compose --profile demo down
```

Compose stores the demo database in a local named volume, and setup writes generated credentials under the ignored `.local/secrets` directory.

## How the pipeline works

1. **Ingest.** The live worker checks 15 public RSS feeds concurrently and reads the original article from its publisher. It enforces a single eight-hour UTC window, rejects insufficient originals, deduplicates candidates, and records source and skip reasons.
2. **Select.** A structured model response proposes up to three distinct events. Python verifies that each result cites a collected original and accounts for the remaining candidates. The source and search audit are kept in PostgreSQL.
3. **Draft.** Choosing an event queues a writing job against its saved original. One structured request returns the Spanish article and corresponding English version. Results carry the original URL and are sanitized before preview and copy.
4. **Recover.** Workers claim jobs in PostgreSQL using renewable leases. If a worker loses its lease or a job is cancelled, stale work cannot publish a result.

The source and job lifecycle are readable in [sources.py](backend/sources.py), [selection.py](backend/selection.py), and [worker.py](backend/worker.py). The repository includes the separate blog, news, translation, and free-form drafting workflows.

## Tests

```sh
docker compose --profile demo build api
docker run --rm --network none mexico-agents-portfolio:local python -m unittest discover -s tests
```

The suite covers source validation, time windows, duplicate events, structured responses, formatting, authorization, and job state transitions. Tests use synthetic data and mock the model transport.

## Optional live mode

For the live workflows, create `.local/secrets/openai_api_key` containing an OpenAI key with access to the model configured in [openai_responses.py](backend/openai_responses.py). Use an isolated local Compose project to keep live and synthetic drafts separate.

```sh
docker compose --profile demo down
docker compose -p mexico_agents_live -f compose.yaml -f compose.live.yaml up -d --build --wait
```

User-triggered live jobs fetch publisher feeds or call the configured OpenAI API. Use the Compose commands above without enabling the demo profile. Stop live mode with the same Compose project and file options followed by `down`. The optional News-to-Formats export bridge requires a separately configured Formats instance and is disabled in the supplied Compose files.
